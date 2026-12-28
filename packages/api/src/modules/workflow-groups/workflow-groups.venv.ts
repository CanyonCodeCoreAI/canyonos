// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { closeSync, openSync } from 'node:fs';
import { rm } from 'node:fs/promises';
import { join } from 'node:path';

import { z } from 'zod';
import type { BunFile } from 'bun';

import type { DeployedFingerprints, StoredWorkflow } from '@api/db/schema';
import { config } from '@core/env';
import { conflict, notFound, serviceUnavailable, unprocessable } from '@core/errors';
import { LOG_DOMAINS, logger } from '@core/logger';

import { register_workflow_group } from '../registry/registry.service';
import {
  EXEC_TIMEOUT_MS,
  JOB_TIMEOUT_MS,
  not_running,
  parse_progress_file,
  read_progress,
  RUNNER,
  STOP_TIMEOUT_SECONDS,
} from './workflow-groups.controller';
import { core_answer, core_error, parse_answer } from './workflow-groups.core';
import { unknown_workflow_group } from './workflow-groups.errors';
import { receive_archive, write_group_files } from './workflow-groups.kubernetes';
import { workflow_groups_repo } from './workflow-groups.repo';
import { read_runtime_status } from './workflow-groups.runtime';
import { group_dir, write_whole } from './workflow-groups.sidecar';
import { DEPLOY_PHASES, HealthCheckSchema, TargetReplicaLogsSchema } from './workflow-groups.types';
import type { ProgressFile, StopFailure } from './workflow-groups.controller';
import type { CoreReply } from './workflow-groups.core';
import type { WorkflowGroupRow } from './workflow-groups.repo';
import type { RuntimeStatus } from './workflow-groups.runtime';
import type {
  ApplyFailure,
  ApplyPass,
  DeployChange,
  DeployReport,
  WorkflowGroupTarget,
} from './workflow-groups.target';

// The venv target: the Docker target with each Global Controller run as a process.

const venv_logger = logger.child({ domain: LOG_DOMAINS.WORKFLOW_GROUPS });

const CORE_CLI = [config.workflowGroups.corePython!, '-m', 'canyonos_core.cli'];
// `run-deploy` without the rest of the CLI, whose imports would stay in memory while it runs.
const RUN_DEPLOY = [config.workflowGroups.corePython!, '-m', 'canyonos_core.deploy_runner'];
// In each group folder: what the CLI and this target keep of its Global Controller.
const STATE_DIR = '.canyonos';
const CONTROLLER_ENV = 'controller-env.json';
const CONTROLLER_RECORD = 'controller.json';
const CONTROLLER_LOG = 'controller.log';
const PROGRESS_FILE = 'progress.json';
const PROCESS_POLL_MS = 1_000;
const EXPLAINED_FAILURE_EXIT_CODE = 1;
const UNKNOWN_AGENT_EXIT_CODE = 3;
// Past the 180 s an SSH read of one replica's log takes at most.
const AGENT_LOGS_TIMEOUT_MS = 190_000;
const RUNTIME_STATUS_CACHE_MS = 2_000;
const RELOAD_TIMEOUT_SECONDS = 60;
// A reload of new code builds its venvs first.
const BUILDING_RELOAD_TIMEOUT_SECONDS = 30 * 60;
const RELOAD_POLL_MS = 500;

const RemovedSchema = z.object({ removed: z.array(z.string()) });
const HealthAnswerSchema = z.object({ checks: z.array(HealthCheckSchema) });

/** A workflow group's Global Controller, as the files in its group folder's `.canyonos` say. */
type VenvController = {
  /** The first 12 hex of controller-env.json's SHA-256: a new env is a new Global Controller. */
  id: string;
  workflow_group_id: string;
  pid: number | null;
  running: boolean;
  started_at_ms: number | null;
  /** The progress file's, once its run finished. */
  exit_code: number | null;
  env: Record<string, string | undefined>;
};

/** Sends `signal` to the process `pid`, or to the process group `-pid`, or with 0 checks it
 * runs; false when it is gone. */
function send_signal(pid: number, signal: NodeJS.Signals | 0): boolean {
  try {
    process.kill(pid, signal);
    return true;
  } catch {
    return false;
  }
}

async function read_progress_file({
  workflow_group_id,
}: Pick<VenvController, 'workflow_group_id'>): Promise<ProgressFile | string | null> {
  const file = Bun.file(join(group_dir(workflow_group_id), STATE_DIR, PROGRESS_FILE));
  return (await file.exists()) ? parse_progress_file(await file.text()) : null;
}

/** The workflow group's Global Controller; null before the CLI wrote its env. */
async function find_controller(workflow_group_id: string): Promise<VenvController | null> {
  const dir = join(group_dir(workflow_group_id), STATE_DIR);
  const env_file = Bun.file(join(dir, CONTROLLER_ENV));
  if (!(await env_file.exists())) return null;
  const env_text = await env_file.text();
  const record = Bun.file(join(dir, CONTROLLER_RECORD));
  const { pid, started_at_ms }: Pick<VenvController, 'pid' | 'started_at_ms'> =
    (await record.exists()) ? await record.json() : { pid: null, started_at_ms: null };
  const progress = await read_progress_file({ workflow_group_id });
  return {
    id: new Bun.CryptoHasher('sha256').update(env_text).digest('hex').slice(0, 12),
    workflow_group_id,
    pid,
    running: pid !== null && send_signal(-pid, 0),
    started_at_ms,
    exit_code: progress && typeof progress !== 'string' ? progress.exit_code : null,
    env: {
      PATH: Bun.env.PATH,
      HOME: Bun.env.HOME,
      ...(JSON.parse(env_text) as Record<string, string>),
      CANYONOS_TARGET: 'venv',
      CANYONOS_PROGRESS_FILE: join(dir, PROGRESS_FILE),
    },
  };
}

/** The running Global Controller of every workflow group in the workspace, by workflow group
 * id: how an API that restarted finds them. */
async function list_controllers(): Promise<Map<string, string>> {
  const controllers = new Map<string, string>();
  const records = new Bun.Glob(`*/${STATE_DIR}/${CONTROLLER_RECORD}`);
  for await (const path of records.scan({ cwd: config.kubernetes.workspaceDir })) {
    const controller = await find_controller(path.split('/')[0]!);
    if (controller?.running) controllers.set(controller.workflow_group_id, controller.id);
  }
  return controllers;
}

/** Starts `run-deploy` detached, as the leader of its own process group, its output in a new
 * controller.log, and records its pid in controller.json. */
async function start_controller(controller: VenvController): Promise<void> {
  const dir = join(group_dir(controller.workflow_group_id), STATE_DIR);
  const started_at_ms = Date.now();
  const log_fd = openSync(join(dir, CONTROLLER_LOG), 'w');
  try {
    const child = Bun.spawn(RUN_DEPLOY, {
      cwd: group_dir(controller.workflow_group_id),
      env: controller.env,
      detached: true,
      stdio: ['ignore', log_fd, log_fd],
    });
    child.unref();
    await write_whole(
      join(dir, CONTROLLER_RECORD),
      JSON.stringify({ pid: child.pid, started_at_ms })
    );
  } finally {
    closeSync(log_fd);
  }
}

/** SIGTERMs `run-deploy`, or what is left of its process group once it died, and waits up to
 * 255 s for the group to be gone, then SIGKILLs it. Returns why the stop failed, as the Docker
 * target's does. A Global Controller that had already exited, such as a failed deploy that
 * stopped itself, needed no stop. */
async function stop_controller(controller: VenvController): Promise<StopFailure | null> {
  const { pid } = controller;
  if (pid === null) return null;
  if (!send_signal(pid, 'SIGTERM') && !send_signal(-pid, 'SIGTERM')) return null;
  const deadline = Date.now() + STOP_TIMEOUT_SECONDS * 1000;
  while (send_signal(-pid, 0)) {
    if (Date.now() > deadline) {
      send_signal(-pid, 'SIGKILL');
      return {
        error: `Global Controller did not stop within ${STOP_TIMEOUT_SECONDS} seconds`,
        code: 'stop_timeout',
      };
    }
    await Bun.sleep(PROCESS_POLL_MS);
  }
  const exit_code = (await find_controller(controller.workflow_group_id))?.exit_code;
  if (exit_code) {
    return { error: `Global Controller stopped with exit code ${exit_code}`, code: 'stop_failed' };
  }
  return null;
}

/** Runs a `canyonos_core.cli` command in the group folder with the Global Controller's env,
 * which prints one JSON object on stdout; anything else is a crash, explained on stderr. */
async function run_in_controller(
  controller: VenvController,
  args: string[],
  timeout_ms = EXEC_TIMEOUT_MS
): Promise<CoreReply> {
  const child = Bun.spawn([...CORE_CLI, ...args], {
    cwd: group_dir(controller.workflow_group_id),
    env: controller.env,
    stderr: 'pipe',
    timeout: timeout_ms,
  });
  const [stdout, stderr, exit_code] = await Promise.all([
    new Response(child.stdout).text(),
    new Response(child.stderr).text(),
    child.exited,
  ]);
  return parse_answer(RUNNER, args[0]!, exit_code, stdout, stderr);
}

/** The workflow group's Global Controller; 404 when it has neither that nor a row. */
async function locate(
  workflow_group_id: string,
  row: WorkflowGroupRow | null
): Promise<VenvController | null> {
  const controller = await find_controller(workflow_group_id);
  if (!row && !controller) throw unknown_workflow_group(workflow_group_id);
  return controller;
}

async function running_controller(
  workflow_group_id: string,
  row: WorkflowGroupRow | null
): Promise<VenvController> {
  const controller = await locate(workflow_group_id, row);
  if (!controller?.running) throw not_running();
  return controller;
}

async function existing_controller(workflow_group_id: string): Promise<VenvController> {
  const controller = await find_controller(workflow_group_id);
  if (!controller) {
    throw conflict(
      'workflow_groups.controller_missing',
      `The workflow group's folder has no ${STATE_DIR}/${CONTROLLER_ENV}; run \`canyonos deploy\` to write it`
    );
  }
  return controller;
}

/** The workflows uploaded for this Global Controller; those uploaded for one with an earlier
 * env are not counted. */
function uploaded_into(
  row: WorkflowGroupRow | null,
  controller: VenvController | null
): Record<string, StoredWorkflow> {
  if (!row || (controller && row.controller_container_id !== controller.id)) return {};
  return row.workflows;
}

const runtime_statuses = new Map<
  string,
  { controller_id: string; at: number; read: Promise<RuntimeStatus> }
>();

/** The running deploy's endpoint, agents and machine errors as its Redis holds them, read at
 * most every two seconds per workflow group. */
function runtime_status(
  workflow_group_id: string,
  controller: VenvController
): Promise<RuntimeStatus> {
  const cached = runtime_statuses.get(workflow_group_id);
  if (
    cached &&
    cached.controller_id === controller.id &&
    Date.now() - cached.at < RUNTIME_STATUS_CACHE_MS
  ) {
    return cached.read;
  }
  const read = read_runtime_status(workflow_group_id);
  runtime_statuses.set(workflow_group_id, { controller_id: controller.id, at: Date.now(), read });
  return read;
}

const message_of = (error: unknown) => (error instanceof Error ? error.message : String(error));

/** Starts the Global Controller, having recorded what it runs first. */
async function start(
  row: WorkflowGroupRow,
  controller: VenvController | null,
  uploaded: DeployedFingerprints
): Promise<ApplyFailure | null> {
  if (!controller) {
    return {
      error: 'No Global Controller env to start with: run `canyonos deploy` to write it',
      code: 'start_failed',
    };
  }
  await workflow_groups_repo.save_deployed(row.id, uploaded, controller.id);
  try {
    await start_controller(controller);
  } catch (error) {
    return {
      error: `Could not start the Global Controller: ${message_of(error)}`,
      code: 'start_failed',
    };
  }
  venv_logger.info('Global Controller started', { workflow_group_id: row.id });
  return null;
}

const CheckedSchema = z.object({ ok: z.literal(true) });

const STOPPED_RELOADING: ApplyFailure = {
  error: 'The deploy stopped while reloading.',
  code: 'reload_failed',
};

// Per workflow group, its venv rebuild: running, or how it failed, until the next apply.
const rebuilds = new Map<string, 'running' | ApplyFailure>();

/** Has the running deploy reload the config in its group folder and waits for its answer in the
 * progress file. A `code` change builds the venvs first, which takes minutes: that answer is
 * waited for in the background, and `starting` holds the next change back until then. */
async function reload(
  row: WorkflowGroupRow,
  controller: VenvController,
  uploaded: DeployedFingerprints,
  change: DeployChange
): Promise<ApplyFailure | null> {
  const reply = await run_in_controller(controller, ['check']);
  const violations = core_error(reply, EXPLAINED_FAILURE_EXIT_CODE);
  if (violations !== null) return { error: violations, code: 'config_invalid' };
  core_answer(reply, CheckedSchema);
  const asked_seq = (await read_progress(controller, read_progress_file)).reload?.seq ?? 0;
  const signal = change === 'code' ? 'USR1' : 'HUP';
  if (!send_signal(controller.pid!, `SIG${signal}`)) return STOPPED_RELOADING;
  if (change !== 'code') return reload_answer(row, controller, uploaded, change, asked_seq);
  rebuilds.set(row.id, 'running');
  void reload_answer(row, controller, uploaded, change, asked_seq)
    .catch((error): ApplyFailure => ({ error: message_of(error), code: 'reload_failed' }))
    .then((failure) => {
      if (rebuilds.get(row.id) !== 'running') return;
      if (failure) rebuilds.set(row.id, failure);
      else rebuilds.delete(row.id);
      venv_logger.info('Rebuild finished', { workflow_group_id: row.id, failure });
    });
  return null;
}

/** Waits for the Global Controller's answer to the reload asked after `asked_seq`. */
async function reload_answer(
  row: WorkflowGroupRow,
  controller: VenvController,
  uploaded: DeployedFingerprints,
  change: DeployChange,
  asked_seq: number
): Promise<ApplyFailure | null> {
  const timeout = change === 'code' ? BUILDING_RELOAD_TIMEOUT_SECONDS : RELOAD_TIMEOUT_SECONDS;
  const deadline = Date.now() + timeout * 1000;
  while (Date.now() < deadline) {
    await Bun.sleep(RELOAD_POLL_MS);
    const current = (await find_controller(controller.workflow_group_id))!;
    const progress = await read_progress(current, read_progress_file);
    if (progress.reload && progress.reload.seq > asked_seq) {
      // The status read before this reload holds the old replica counts.
      runtime_statuses.delete(row.id);
      if (progress.reload.ok === false) {
        return { error: progress.reload.error ?? 'Reload failed.', code: 'reload_failed' };
      }
      await workflow_groups_repo.save_deployed(
        row.id,
        change === 'code' ? uploaded : { ...(row.deployed ?? uploaded), config: uploaded.config },
        controller.id
      );
      return null;
    }
    if (!current.running || progress.finished) return STOPPED_RELOADING;
  }
  return {
    error: `The Global Controller did not finish reloading within ${timeout} seconds.`,
    code: 'reload_timeout',
  };
}

export const venv_target: WorkflowGroupTarget = {
  resumes_apply_loops: true,

  async workflow_group_ids() {
    return [...(await list_controllers()).keys()];
  },

  async put_group_files(workflow_group_id, body, api_key_hash) {
    const controller = await existing_controller(workflow_group_id);
    const row = await workflow_groups_repo.claim(workflow_group_id, controller.id, api_key_hash);
    await write_group_files(workflow_group_id, body.config, body.env);
    const listed = body.workflows ? new Set(body.workflows) : null;
    const removed = Object.entries(row.workflows).filter(
      ([workflow_id]) => listed && !listed.has(workflow_id)
    );
    if (removed.length > 0) {
      core_answer(
        await run_in_controller(
          controller,
          ['remove-workflows', ...removed.map(([, workflow]) => workflow.name)],
          JOB_TIMEOUT_MS
        ),
        RemovedSchema
      );
    }
    return { removed_workflows: removed.map(([workflow_id]) => workflow_id) };
  },

  receive_archive,

  async put_workflow(workflow_group_id, name, archive) {
    const path = (archive as BunFile).name!;
    try {
      const controller = await existing_controller(workflow_group_id);
      await workflow_groups_repo.claim(workflow_group_id, controller.id, undefined);
      return await run_in_controller(
        controller,
        ['put-workflow', name, '--archive', path],
        JOB_TIMEOUT_MS
      );
    } finally {
      await rm(path, { force: true });
    }
  },

  async remove_workflows(workflow_group_id, names) {
    const controller = await find_controller(workflow_group_id);
    if (controller) {
      core_answer(
        await run_in_controller(controller, ['remove-workflows', ...names], JOB_TIMEOUT_MS),
        RemovedSchema
      );
    }
  },

  async uploaded_workflows(workflow_group_id, row) {
    return uploaded_into(row, await locate(workflow_group_id, row));
  },

  async stop_unlisted(workflow_group_id) {
    const controller = await locate(workflow_group_id, null);
    return controller?.running ? stop_controller(controller) : null;
  },

  async restore() {},

  async begin_apply(found): Promise<ApplyPass> {
    if (rebuilds.get(found.id) !== 'running') rebuilds.delete(found.id);
    const controller = await find_controller(found.id);
    // An upload for a Global Controller with an earlier env is not this one's.
    const row =
      controller && found.controller_container_id !== controller.id
        ? await workflow_groups_repo.claim(found.id, controller.id, undefined)
        : found;
    return {
      row,
      running: controller?.running ?? false,
      start: (uploaded) => start(row, controller, uploaded),
      stop: async () => {
        rebuilds.delete(row.id);
        return controller ? stop_controller(controller) : null;
      },
      update: async (uploaded, change) => {
        if (controller && change !== 'all') return reload(row, controller, uploaded, change);
        if (change === 'config') return null;
        // The Global Controller builds the new venvs as it starts again.
        const stopped = controller ? await stop_controller(controller) : null;
        return stopped ?? start(row, controller, uploaded);
      },
    };
  },

  async starting(workflow_group_id) {
    if (rebuilds.get(workflow_group_id) === 'running') return true;
    const controller = await find_controller(workflow_group_id);
    if (!controller?.running) return false;
    return (await read_progress(controller, read_progress_file)).phase === 'starting';
  },

  async report(workflow_group_id, row): Promise<DeployReport> {
    const controller = await locate(workflow_group_id, row);
    const progress = controller ? await read_progress(controller, read_progress_file) : null;
    const running = controller?.running ?? false;
    const rebuild = rebuilds.get(workflow_group_id);
    const failed = rebuild === 'running' ? null : rebuild;
    const phase =
      rebuild === 'running' ? 'starting' : failed ? 'failed' : (progress?.phase ?? null);
    const runtime =
      controller && running && (phase === 'up' || phase === 'failed')
        ? await runtime_status(workflow_group_id, controller)
        : null;
    return {
      version: progress?.version ?? null,
      running,
      phase: phase && (DEPLOY_PHASES as readonly string[]).includes(phase) ? phase : null,
      message:
        phase === 'up'
          ? null
          : (progress?.message ?? (rebuild === 'running' ? 'Building the new venvs...' : null)),
      steps: progress?.steps ?? [],
      slowest_step: progress?.slowest_step ?? null,
      idle_seconds: progress?.idle_seconds ?? null,
      error: failed?.error ?? progress?.error ?? null,
      error_code: failed ? 'rebuild_failed' : (progress?.error_code ?? null),
      root_cause: progress?.root_cause ?? null,
      endpoint: runtime?.endpoint ?? null,
      agents: runtime?.agents ?? null,
      machine_errors: runtime?.machine_errors ?? null,
      redis_password_rotation: null,
      errors: [
        ...(progress?.problem ? [`Could not read the deploy's progress: ${progress.problem}`] : []),
        ...(runtime?.errors ?? []),
      ],
    };
  },

  async controller_log(workflow_group_id, row, tail, follow, abort) {
    const controller = await locate(workflow_group_id, row);
    const text = (body: BodyInit | null) =>
      new Response(body, { headers: { 'content-type': 'text/plain; charset=utf-8' } });
    if (!controller || controller.pid === null) return text('');
    const { pid } = controller;
    const log = Bun.spawn(
      [
        'tail',
        '-n',
        tail === 'all' ? '+1' : tail,
        ...(follow ? ['-f'] : []),
        join(group_dir(workflow_group_id), STATE_DIR, CONTROLLER_LOG),
      ],
      { signal: abort }
    );
    // A followed log ends once the Global Controller is gone.
    const watch = setInterval(() => {
      if (!send_signal(pid, 0)) log.kill();
    }, PROCESS_POLL_MS);
    void log.exited.then(() => clearInterval(watch));
    return text(log.stdout);
  },

  async health(workflow_group_id, row) {
    const controller = await running_controller(workflow_group_id, row);
    const { checks } = core_answer(
      await run_in_controller(controller, ['health']),
      HealthAnswerSchema
    );
    const all_checks = [
      {
        name: 'Global Controller',
        ok: true,
        detail: `process ${controller.pid} is running`,
        fix: null,
      },
      ...checks,
    ];
    return { ok: all_checks.every(({ ok }) => ok), checks: all_checks };
  },

  async rotate_redis_password(workflow_group_id, row) {
    await running_controller(workflow_group_id, row);
    throw conflict(
      'workflow_groups.rotation_unsupported',
      'A venv deploy runs Redis with one password, which it cannot rotate'
    );
  },

  async agent_logs(workflow_group_id, row, name, tail) {
    const controller = await running_controller(workflow_group_id, row);
    const reply = await run_in_controller(
      controller,
      ['agent-logs', name, '--tail', tail],
      AGENT_LOGS_TIMEOUT_MS
    );
    const unknown = core_error(reply, UNKNOWN_AGENT_EXIT_CODE);
    if (unknown !== null) throw notFound('workflow_groups.unknown_agent', unknown);
    const unreadable = core_error(reply, EXPLAINED_FAILURE_EXIT_CODE);
    if (unreadable !== null)
      throw serviceUnavailable('workflow_groups.replicas_unreadable', unreadable);
    return core_answer(reply, TargetReplicaLogsSchema);
  },

  /** Registers the workflow group's workflows and its Redis with this API, as
   * `canyonos deploy` sets up its Global Controller and before that starts: the status reads
   * that Redis once the deploy runs. 422 without it: the body is optional only for Kubernetes. */
  async register_workflows(workflow_group_id, row, registration, opened) {
    if (registration === undefined) {
      throw unprocessable(
        'workflow_groups.registration_required',
        "Send the workflow group's workflows and its Redis: on venv the API has no " +
          'other way to know them'
      );
    }
    await locate(workflow_group_id, row);
    return { workflows: await register_workflow_group(workflow_group_id, registration, opened) };
  },
};
