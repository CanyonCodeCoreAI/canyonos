// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { z } from 'zod';
import type { RedisClient } from 'bun';

import type { StoredWorkflow } from '@api/db/schema';
import { AppError, badRequest, gatewayTimeout, internalError } from '@core/errors';

import { registry_repo } from '../registry/registry.repo';
import { with_redis } from '../registry/registry.source';
import { FINISHING_KEY } from '../runtime/runtime.contract';
import { replica_output } from '../telemetry/telemetry.repo';
import {
  applied,
  applying,
  env_digest,
  fingerprints,
  record_change,
} from './workflow-groups.apply';
import { core_answer } from './workflow-groups.core';
import {
  graph_unavailable,
  no_redis,
  unknown_workflow,
  unknown_workflow_group,
} from './workflow-groups.errors';
import { workflow_ids } from './workflow-groups.kubernetes';
import { with_group_lock } from './workflow-groups.lock';
import { workflow_groups_repo } from './workflow-groups.repo';
import { target } from './workflow-groups.target';
import { WorkflowGraphSchema } from './workflow-groups.types';
import type { OpenedWorkflowGroups } from '../auth/auth.plugin';
import type { WorkflowGroupRegistration } from '../registry/registry.types';
import type { CoreReply } from './workflow-groups.core';
import type { ApplyFailure } from './workflow-groups.target';
import type {
  Finishing,
  Generation,
  Health,
  RedisPasswordRotation,
  RegisteredWorkflows,
  ReplicaLogs,
  Uploaded,
  Workflow,
  WorkflowGraph,
  WorkflowGroupBodyInput,
  WorkflowGroups,
  WorkflowGroupStatus,
  Workflows,
} from './workflow-groups.types';

// What /v1/workflow-groups does, the same on every target: the rows, the apply loop and the
// answers are here, and the target (workflow-groups.target.ts) does what touches the deploy.

const EXPLAINED_FAILURE_EXIT_CODE = 1;

const PutWorkflowAnswerSchema = z.object({
  digests: z.record(z.string()),
  warnings: z.array(z.string()),
  test_query: z.string().nullable(),
  // A core older than the graph sends none, and one this API can't read is dropped: either way
  // the upload stands, without a graph.
  graph: WorkflowGraphSchema.nullable().catch(null),
});
const PutWorkflowRefusalSchema = z.object({
  error: z.string(),
  code: z.enum(['bad_archive', 'workflow_invalid']),
  findings: z.array(z.string()).default([]),
  warnings: z.array(z.string()).default([]),
});

function workflow_view(workflow_id: string, workflow: StoredWorkflow): Workflow {
  return {
    workflow_id,
    name: workflow.name,
    fingerprints: fingerprints(workflow.digests),
    test_query: workflow.test_query,
  };
}

/** The workflow groups `opened` holds: with `every`, a deploy with no upload here too. */
export async function list_workflow_groups(opened: OpenedWorkflowGroups): Promise<WorkflowGroups> {
  const [running, rows] = await Promise.all([
    opened === 'every' ? target.workflow_group_ids() : [],
    workflow_groups_repo.list(opened === 'every' ? undefined : opened.ids),
  ]);
  const names = new Map<string, string>(rows.map(({ id, name }) => [id, name]));
  for (const workflow_group_id of running) {
    if (!names.has(workflow_group_id)) names.set(workflow_group_id, '');
  }
  return {
    workflow_groups: [...names.entries()]
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([workflow_group_id, name]) => ({ workflow_group_id, name })),
  };
}

/** How a PUT changes the workflow group's API key: a hash sets it, null removes it (the body's
 * ""), undefined keeps the one it has (the body left it out or sent null). */
function api_key_hash_change(body: WorkflowGroupBodyInput): string | null | undefined {
  return body.api_key_hash == null ? undefined : body.api_key_hash || null;
}

/** Writes workflow_group.yaml and its .env where the workflow group runs, removes the uploaded
 * workflows `workflows` leaves out, and keeps the rest for the apply loop. */
export async function put_workflow_group(
  workflow_group_id: string,
  body: WorkflowGroupBodyInput
): Promise<Uploaded> {
  const api_key_hash = api_key_hash_change(body);
  const generation = await with_group_lock(workflow_group_id, async () => {
    const { removed_workflows } = await target.put_group_files(
      workflow_group_id,
      body,
      api_key_hash
    );
    return workflow_groups_repo.save_settings(workflow_group_id, {
      name: body.name,
      config: body.config,
      env_digest: env_digest(body.env),
      api_key_hash,
      removed_workflows,
    });
  });
  if (generation === null) throw unknown_workflow_group(workflow_group_id);
  record_change(workflow_group_id);
  return { generation, warnings: [] };
}

/** Stops the deploy, then forgets the upload, all but the API key, which the workflows it ran
 * keep their history behind: 504 when it did not stop in time, 500 when it stopped with an
 * error, and the row stays. A deploy this API holds no upload for is stopped
 * all the same. */
export async function delete_workflow_group(workflow_group_id: string): Promise<Generation> {
  const row = await workflow_groups_repo.find(workflow_group_id);
  if (!row) {
    const failure = await with_group_lock(workflow_group_id, () =>
      target.stop_unlisted(workflow_group_id)
    );
    if (failure) throw stop_refusal(failure);
    return { generation: 0 };
  }
  const generation = await workflow_groups_repo.clear_upload(workflow_group_id);
  if (generation === null) throw unknown_workflow_group(workflow_group_id);
  record_change(workflow_group_id);
  const last_apply = await applied(workflow_group_id, generation);
  if (last_apply && !last_apply.ok) {
    throw stop_refusal({ error: last_apply.error ?? 'The stop failed', code: last_apply.code });
  }
  await workflow_groups_repo.stop(workflow_group_id);
  return { generation };
}

function stop_refusal({
  error,
  code,
}: {
  error: string;
  code: ApplyFailure['code'] | null;
}): AppError {
  if (code === 'stop_timeout') return gatewayTimeout('workflow_groups.stop_timeout', error);
  return internalError('workflow_groups.stop_failed', error);
}

/** Checks the uploaded gzip tar of the workflow as `canyonos validate` does, then unpacks it
 * where the workflow group runs, under the name the uploaded workflow_group.yaml gives its
 * workflow_id, removing what its last upload had and this one lacks; on a 400 (bad archive,
 * unsafe path or validation errors) the old files stay. */
export async function put_workflow(
  workflow_group_id: string,
  workflow_id: string,
  body: ReadableStream<Uint8Array> | null
): Promise<Uploaded> {
  const row = await workflow_groups_repo.find(workflow_group_id);
  if (!row) throw unknown_workflow_group(workflow_group_id);
  const name = Object.entries(workflow_ids(row.config)).find(([, id]) => id === workflow_id)?.[0];
  if (!name) throw unknown_workflow(workflow_id);
  const archive = await target.receive_archive(body ?? new Blob([]).stream());
  const { generation, warnings } = await with_group_lock(workflow_group_id, async () => {
    // A workflow whose folder was renamed keeps its workflow_id: its old folder goes.
    const previous = row.workflows[workflow_id];
    if (previous && previous.name !== name) {
      await target.remove_workflows(workflow_group_id, [previous.name]);
    }
    const reply = await target.put_workflow(workflow_group_id, name, archive);
    throw_upload_refusal(reply);
    const answer = core_answer(reply, PutWorkflowAnswerSchema);
    const generation = await workflow_groups_repo.save_workflow(workflow_group_id, workflow_id, {
      name,
      digests: answer.digests,
      test_query: answer.test_query,
      graph: answer.graph,
    });
    return { generation, warnings: answer.warnings };
  });
  if (generation === null) throw unknown_workflow_group(workflow_group_id);
  record_change(workflow_group_id);
  return { generation, warnings };
}

function throw_upload_refusal(reply: CoreReply): void {
  if (reply.exit_code !== EXPLAINED_FAILURE_EXIT_CODE) return;
  const refusal = PutWorkflowRefusalSchema.safeParse(reply.answer);
  if (!refusal.success) return;
  const { error, code, findings, warnings } = refusal.data;
  throw badRequest(`workflow_groups.${code}`, error, {
    retryable: false,
    extra: code === 'workflow_invalid' ? { findings, warnings } : undefined,
  });
}

/** Removes what the workflow's last upload put where the workflow group runs. */
export async function delete_workflow(
  workflow_group_id: string,
  workflow_id: string
): Promise<Generation> {
  const row = await workflow_groups_repo.find(workflow_group_id);
  if (!row) throw unknown_workflow_group(workflow_group_id);
  const workflow = (await target.uploaded_workflows(workflow_group_id, row))[workflow_id];
  if (!workflow) throw unknown_workflow(workflow_id);
  const generation = await with_group_lock(workflow_group_id, async () => {
    await target.remove_workflows(workflow_group_id, [workflow.name]);
    return workflow_groups_repo.remove_workflow(workflow_group_id, workflow_id);
  });
  if (generation === null) throw unknown_workflow_group(workflow_group_id);
  record_change(workflow_group_id);
  return { generation };
}

export async function list_workflows(workflow_group_id: string): Promise<Workflows> {
  const row = await workflow_groups_repo.find(workflow_group_id);
  const workflows = await target.uploaded_workflows(workflow_group_id, row);
  return {
    workflows: Object.keys(workflows)
      .sort()
      .map((workflow_id) => workflow_view(workflow_id, workflows[workflow_id]!)),
  };
}

/** Which agents each agent of the workflow can call, as read from its code when it was last
 * uploaded; 404 when it has none. */
export async function get_workflow_graph(
  workflow_group_id: string,
  workflow_id: string
): Promise<WorkflowGraph> {
  const row = await workflow_groups_repo.find(workflow_group_id);
  const workflow = (await target.uploaded_workflows(workflow_group_id, row))[workflow_id];
  if (!workflow) throw unknown_workflow(workflow_id);
  if (!workflow.graph) throw graph_unavailable(workflow_id);
  return workflow.graph;
}

/** The workflow group's name and workflow_group.yaml as last uploaded, how far the apply loop
 * got, the deploy's phase, progress and verdict, and while it runs, its endpoint, agents and
 * machine errors; a part that could not be read is left null and named under `errors`. */
export async function get_status(workflow_group_id: string): Promise<WorkflowGroupStatus> {
  const row = await workflow_groups_repo.find(workflow_group_id);
  const deploy = await target.report(workflow_group_id, row);
  return {
    version: deploy.version,
    name: row?.name ?? '',
    config: row?.config ?? null,
    running: deploy.running,
    phase: deploy.phase,
    message: deploy.message,
    steps: deploy.steps,
    slowest_step: deploy.slowest_step,
    idle_seconds: deploy.idle_seconds,
    error: deploy.error,
    error_code: deploy.error_code,
    root_cause: deploy.root_cause,
    endpoint: deploy.endpoint,
    agents: deploy.agents,
    machine_errors: deploy.machine_errors,
    redis_password_rotation: deploy.redis_password_rotation,
    generation: row?.generation ?? 0,
    applied_generation: row?.applied_generation ?? 0,
    applying: applying(workflow_group_id),
    last_apply: row?.last_apply ?? null,
    errors: deploy.errors,
  };
}

/** The deploy's log, the last `tail` lines of it, as text; with `follow`, it keeps streaming new
 * lines until the deploy stops. Empty before a first start. */
export async function controller_log(
  workflow_group_id: string,
  tail: string,
  follow: boolean,
  signal: AbortSignal
): Promise<Response> {
  const row = await workflow_groups_repo.find(workflow_group_id);
  return target.controller_log(workflow_group_id, row, tail, follow, signal);
}

/** Checks the running deploy's Global Controller, Redis, each agent's replica count and its
 * endpoint, each with how to fix it when it fails. */
export async function check_health(workflow_group_id: string): Promise<Health> {
  return target.health(workflow_group_id, await workflow_groups_repo.find(workflow_group_id));
}

/** Asks for a new Redis password for the running deploy; `get_status` reports how far it got. */
export async function rotate_redis_password(
  workflow_group_id: string
): Promise<RedisPasswordRotation> {
  const row = await workflow_groups_repo.find(workflow_group_id);
  return target.rotate_redis_password(workflow_group_id, row);
}

/** How long a stopped replica's stored output is shown, and of how many replicas at most. */
const STOPPED_REPLICA_HOURS = 24;
const STOPPED_REPLICAS_SHOWN = 5;

/** The answer for FINISHING_KEY's value, `since` in epoch milliseconds or null when unset. */
function finishing_of(since: string | null): Finishing {
  const ms = since === null ? NaN : Number(since);
  return Number.isFinite(ms)
    ? { finishing: true, since: new Date(ms).toISOString() }
    : { finishing: since !== null, since: null };
}

/** Runs `operation` against the workflow group's Redis, reached as a call to one of its workflows
 * reaches it, so the call routes read what this writes; null when it has no workflow, or no
 * running one in the cluster. */
async function with_calls_redis<T>(
  workflow_group_id: string,
  operation: (redis: RedisClient) => Promise<T>
): Promise<T | null> {
  const [first] = await registry_repo.workflows_of_group(workflow_group_id);
  if (!first) return null;
  try {
    return await with_redis(first.workflow_id, operation);
  } catch (error) {
    if (error instanceof AppError && error.code === 'registry.workflow_not_running') return null;
    throw error;
  }
}

/** Whether the workflow group finishes its open requests and takes no new ones; 409
 * `not_running` while this API reaches no Redis of it. */
export async function get_finishing(workflow_group_id: string): Promise<Finishing> {
  const read = await with_calls_redis(workflow_group_id, async (redis) => ({
    value: await redis.get(FINISHING_KEY),
  }));
  if (read === null) throw no_redis(workflow_group_id);
  return finishing_of(read.value);
}

/** Starts (`finishing`) or ends finishing: while it lasts, the workflow group refuses new calls
 * (409 `requests.finishing`) and webhook events (503 `webhooks.finishing`), and still serves its
 * open requests' status, questions, answers and logs. Starting again keeps the first time. */
export async function set_finishing(
  workflow_group_id: string,
  finishing: boolean
): Promise<Finishing> {
  const written = await with_calls_redis(workflow_group_id, async (redis) => {
    if (!finishing) {
      await redis.del(FINISHING_KEY);
      return { value: null };
    }
    await redis.send('SET', [FINISHING_KEY, String(Date.now()), 'NX']);
    return { value: await redis.get(FINISHING_KEY) };
  });
  if (written === null) throw no_redis(workflow_group_id);
  return finishing_of(written.value);
}

/** The last `tail` lines of each running replica of the agent whose ID is `agent_id`, or of the
 * one replica whose ID it is, and the stored last lines of its replicas that stopped. An agent of
 * a toy bundle shows its bundle's replicas. */
export async function agent_logs(
  workflow_group_id: string,
  agent_id: string,
  tail: string
): Promise<ReplicaLogs> {
  const row = await workflow_groups_repo.find(workflow_group_id);
  const { agents } = await target.report(workflow_group_id, row);
  const name = agents?.find((listed) => listed.agent_id === agent_id)?.name ?? agent_id;
  const { logs, name: stored_name = name } = await target.agent_logs(
    workflow_group_id,
    row,
    name,
    tail
  );
  const stopped = await replica_output(workflow_group_id, stored_name, Object.keys(logs), {
    tail,
    replicas: STOPPED_REPLICAS_SHOWN,
    since_ms: STOPPED_REPLICA_HOURS * 3_600_000,
  });
  return { logs, stopped: Object.fromEntries(stopped) };
}

/** Registers the workflow group's workflows, which this API then reads, and returns them.
 * A workflow of another workflow group moves in only when the caller opens that one too
 * (`opened`): 409 `registry.workflow_taken` otherwise. */
export async function register_workflows(
  workflow_group_id: string,
  registration: WorkflowGroupRegistration | undefined,
  opened: OpenedWorkflowGroups
): Promise<RegisteredWorkflows> {
  const row = await workflow_groups_repo.find(workflow_group_id);
  return target.register_workflows(workflow_group_id, row, registration, opened);
}
