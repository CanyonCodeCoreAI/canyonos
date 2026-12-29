// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { RedisClient } from 'bun';

import { reconcile_live_prompts } from '@api/modules/prompts/prompts.service';
import {
  ACTIVE_AGENTS_KEY,
  agent_replicas_key,
  agent_samples_key,
  agent_spec_key,
  API_KEY_HASH_KEY,
  CONTROLLER_IDENTITY_KEY,
  desired_replicas_key,
  ENDPOINT_KEY,
  ENDPOINT_WEBHOOKS_KEY,
  GOVERNANCE_CONFIG_KEY,
  GOVERNANCE_SPEND_KEY,
  LAUNCH_ERRORS_KEY,
  LLMS_CONFIG_KEY,
  MACHINE_ERRORS_KEY,
  MAX_COST_PER_REQUEST_KEY,
  ON_MAX_COST_KEY,
  PROMPTS_CONFIG_KEY,
  PROMPTS_YAML_KEY,
  replica_failures_key,
  replica_key,
  ROUTING_REPLICAS_KEY,
  SCALING_CONFIG_KEY,
  STOPPED_AGENTS_KEY,
  UP_AGENTS_KEY,
} from '@api/modules/registry/registry.contract';
import { assert_workflow_running } from '@api/modules/registry/registry.redis';
import { with_redis } from '@api/modules/registry/registry.source';
import { ROUTING_ADDRESSES_KEY } from '@api/modules/runtime/runtime.contract';
import { config } from '@core/env';

/** The workflow group, and the name of the workflow, a seeded workflow runs as. */
export const TEST_WORKFLOW_GROUP_ID = '00000000-0000-4000-8000-000000000000';
export const TEST_WORKFLOW = 'app';

/** An agent as the controller publishes it: its spec, desired count and newest load sample. */
export interface SeededAgent {
  readonly name: string;
  /** Its workflow, TEST_WORKFLOW unless given. */
  readonly workflow?: string;
  readonly type?: 'agent' | 'endpoint';
  readonly replicas?: number;
  readonly desired?: number;
  /** Written as-is instead of the spec, to stand in for a controller that wrote junk. */
  readonly raw_spec?: string;
  readonly raw_sample?: string;
  readonly sample?: {
    readonly replicas_running: number;
    readonly replicas_expected: number;
    readonly queue_length_total: number;
    readonly requests_per_minute_per_replica: number;
    readonly observed_at: number;
  };
}

export interface StoredSystemPrompt {
  readonly version: string;
  readonly content: string;
  readonly updated_at: string | null;
  readonly live?: boolean;
}

export interface PromptsConfig {
  readonly prompts: Record<string, StoredSystemPrompt[]>;
}

/** prompts:config: each prompt's live version. */
export interface LivePromptsConfig {
  readonly prompts: Record<string, StoredSystemPrompt>;
}

/** Runs operation against the same Redis the API reads the running controller from. */
export async function with_test_redis<T>(
  operation: (redis: RedisClient) => Promise<T>
): Promise<T> {
  const { redisHost, redisPort } = config.canyonos;
  const redis = new RedisClient(`redis://${redisHost}:${redisPort}`, {
    autoReconnect: false,
    maxRetries: 0,
    connectionTimeout: 5000,
  });
  try {
    await redis.connect();
    await redis.send('CLIENT', ['SETNAME', 'e2e-test']);
    return await operation(redis);
  } finally {
    redis.close();
  }
}

/** Publishes workflow_id as the running controller's one workflow, named `name`, with
 * prompts_yaml as its prompts.yaml. */
export async function seed_running_workflow(
  workflow_id: string,
  prompts_yaml: PromptsConfig,
  name: string = TEST_WORKFLOW
): Promise<void> {
  // A freshly started controller carries no leftovers from whatever the previous test corrupted.
  await reset_controller();
  await with_test_redis(async (redis) => {
    await redis.hset(CONTROLLER_IDENTITY_KEY, 'workflow_group_id', TEST_WORKFLOW_GROUP_ID);
    await redis.set(PROMPTS_YAML_KEY, JSON.stringify(prompts_yaml));
  });
  await seed_workflows({ [workflow_id]: name });
}

/** Publishes workflows, each name by its workflow_id, as the running controller's. */
export async function seed_workflows(workflows: Record<string, string>): Promise<void> {
  await with_test_redis((redis) =>
    redis.hset(CONTROLLER_IDENTITY_KEY, 'workflows', JSON.stringify(workflows))
  );
}

/** Publishes a controller's identity as given, `workflow_group_id` unchecked and left out when
 * null, and its API key's hash (`auth:api_key_hash`: a sha256, "" for a deploy with no key, or
 * nothing while it has published none), with no other controller state, as a Global Controller
 * nothing registered does. */
export async function seed_controller_identity(
  workflow_group_id: string | null,
  workflows: Record<string, string>,
  api_key_hash: string | null = null
): Promise<void> {
  await reset_controller();
  await with_test_redis(async (redis) => {
    if (workflow_group_id !== null) {
      await redis.hset(CONTROLLER_IDENTITY_KEY, 'workflow_group_id', workflow_group_id);
    }
    await redis.hset(CONTROLLER_IDENTITY_KEY, 'workflows', JSON.stringify(workflows));
    if (api_key_hash !== null) await redis.set(API_KEY_HASH_KEY, api_key_hash);
  });
}

/** Publishes raw as the running controller's `workflows`, to stand in for one that wrote junk. */
export async function seed_workflows_raw(raw: string): Promise<void> {
  await with_test_redis((redis) => redis.hset(CONTROLLER_IDENTITY_KEY, 'workflows', raw));
}

/** Leaves no controller running, so each test starts from the same Redis state. */
export async function reset_controller(): Promise<void> {
  await with_test_redis(async (redis) => {
    await redis.del(CONTROLLER_IDENTITY_KEY);
    await redis.del(API_KEY_HASH_KEY);
    await redis.del(PROMPTS_CONFIG_KEY);
    await redis.del(PROMPTS_YAML_KEY);
    await redis.del(SCALING_CONFIG_KEY);
    const agent_keys = (await redis.send('KEYS', ['agent:*'])) as string[];
    const replica_keys = (await redis.send('KEYS', [replica_key('*')])) as string[];
    const request_keys = (await redis.send('KEYS', ['request:*'])) as string[];
    const future_keys = (await redis.send('KEYS', ['future:*'])) as string[];
    const failure_keys = (await redis.send('KEYS', [replica_failures_key('*')])) as string[];
    for (const key of [
      ...agent_keys,
      ...replica_keys,
      ...request_keys,
      ...future_keys,
      ...failure_keys,
    ]) {
      await redis.del(key);
    }
    await redis.del(ENDPOINT_KEY);
    await redis.del(ENDPOINT_WEBHOOKS_KEY);
    // Calls go where the routing table sends them: a replica a test seeded must not
    // outlive it.
    await redis.del(ROUTING_ADDRESSES_KEY);
    await redis.del(LAUNCH_ERRORS_KEY);
    await redis.del(MACHINE_ERRORS_KEY);
    await redis.del(ACTIVE_AGENTS_KEY);
    await redis.del(GOVERNANCE_CONFIG_KEY);
    await redis.del(GOVERNANCE_SPEND_KEY);
    await redis.del(LLMS_CONFIG_KEY);
    await redis.del(UP_AGENTS_KEY);
    await redis.del(ROUTING_REPLICAS_KEY);
    await redis.del(STOPPED_AGENTS_KEY);
    await redis.del(MAX_COST_PER_REQUEST_KEY);
    await redis.del(ON_MAX_COST_KEY);
  });
}

/** Publishes agents the way write_config_specs and the poll loop do, newest sample first. */
export async function seed_scaling_agents(agents: readonly SeededAgent[]): Promise<void> {
  await with_test_redis(async (redis) => {
    for (const agent of agents) {
      await redis.set(
        agent_spec_key(agent.name),
        agent.raw_spec ??
          JSON.stringify({
            name: agent.name,
            type: agent.type,
            replicas: agent.replicas ?? 1,
            workflow: agent.workflow ?? TEST_WORKFLOW,
          })
      );
      if (agent.desired !== undefined) {
        await redis.set(desired_replicas_key(agent.name), String(agent.desired));
      }
      const sample = agent.raw_sample ?? (agent.sample ? JSON.stringify(agent.sample) : null);
      if (sample !== null) await redis.send('LPUSH', [agent_samples_key(agent.name), sample]);
    }
    await redis.set(ACTIVE_AGENTS_KEY, JSON.stringify(agents.map((agent) => agent.name)));
  });
}

/** Writes the endpoint's address the way the GlobalController does. */
export async function seed_endpoint(record: Record<string, string>): Promise<void> {
  await with_test_redis(async (redis) => {
    for (const [field, value] of Object.entries(record)) {
      await redis.hset(ENDPOINT_KEY, field, value);
    }
  });
}

/** Writes the webhooks, secrets included, the way the GlobalController does. */
export async function seed_webhooks(webhooks: readonly Record<string, unknown>[]): Promise<void> {
  await with_test_redis((redis) => redis.set(ENDPOINT_WEBHOOKS_KEY, JSON.stringify(webhooks)));
}

/** A request's keys as the API, its Local Controllers and the LLM gateway write them. */
export interface SeededRequest {
  readonly max_cost?: number;
  readonly cost?: number;
  /** The questions it asked, oldest first; the nth one's id is `<request_id>-<n>`. */
  readonly waiting?: readonly unknown[];
  /** The address of the replica that asked them, where their answers go. */
  readonly asked_by?: string;
  /** Its root future's fields, while it has one. */
  readonly future?: Record<string, string>;
  /** The outcome kept once its futures expire. */
  readonly result?: Record<string, string>;
}

export async function seed_request(request_id: string, request: SeededRequest): Promise<void> {
  const key = (part: string) => `request:${request_id}:${part}`;
  await with_test_redis(async (redis) => {
    if (request.max_cost !== undefined) await redis.set(key('max_cost'), String(request.max_cost));
    if (request.cost !== undefined) await redis.set(key('cost'), String(request.cost));
    for (const [n, question] of (request.waiting ?? []).entries()) {
      const entry = {
        future_id: `${request_id}-${n}`,
        question: { question, input_schema: {} },
        ...(request.asked_by ? { address: request.asked_by } : {}),
      };
      await redis.send('LPUSH', [key('waiting'), JSON.stringify(entry)]);
    }
    if (request.future) await redis.set(key('future'), request_id);
    const hashes = [
      [`future:${request_id}`, request.future],
      [key('result'), request.result],
    ] as const;
    for (const [hash, fields] of hashes) {
      for (const [field, value] of Object.entries(fields ?? {}))
        await redis.hset(hash, field, value);
    }
  });
}

/** Records a replica of agent the way the reconciler does: `address` is written last, so a
 * replica without one is still starting. */
export async function seed_replica(
  agent: string,
  replica_id: string,
  address: string | null
): Promise<void> {
  await with_test_redis(async (redis) => {
    await redis.sadd(agent_replicas_key(agent), replica_id);
    await redis.hset(replica_key(replica_id), 'agent_name', agent);
    if (address !== null) await redis.hset(replica_key(replica_id), 'address', address);
  });
}

/** Records why agents' last launches and machine types' last starts failed, as the reconciler
 * does. */
export async function seed_reconciler_errors(
  launch_errors: Record<string, string>,
  machine_errors: Record<string, string>
): Promise<void> {
  await with_test_redis(async (redis) => {
    for (const [agent, error] of Object.entries(launch_errors)) {
      await redis.hset(LAUNCH_ERRORS_KEY, agent, error);
    }
    for (const [machine_type, error] of Object.entries(machine_errors)) {
      await redis.hset(MACHINE_ERRORS_KEY, machine_type, error);
    }
  });
}

/** Records `agent`'s replica failures, `seconds_ago` each, as its replicas and the reconciler
 * do. */
export async function seed_replica_failures(
  agent: string,
  failures: { seconds_ago: number; replica_id: string; reason: string }[]
): Promise<void> {
  await with_test_redis(async (redis) => {
    for (const { seconds_ago, replica_id, reason } of failures) {
      const at = Date.now() / 1000 - seconds_ago;
      await redis.lpush(replica_failures_key(agent), JSON.stringify({ at, replica_id, reason }));
    }
  });
}

/** Overwrites the published agent list with a raw payload. */
export async function seed_active_agents(raw: string): Promise<void> {
  await with_test_redis((redis) => redis.set(ACTIVE_AGENTS_KEY, raw));
}

/** Publishes scaling_config as the running controller's raw scaling:config payload. */
export async function seed_scaling(scaling_config: string): Promise<void> {
  await with_test_redis((redis) => redis.set(SCALING_CONFIG_KEY, scaling_config));
}

export async function read_scaling_config(): Promise<unknown> {
  const raw = await with_test_redis((redis) => redis.get(SCALING_CONFIG_KEY));
  return raw === null ? null : JSON.parse(raw);
}

/** Publishes prompts as prompts:config, each prompt's live version by name, as a controller
 * does at its start. */
export async function seed_live_prompts(
  prompts: Record<string, StoredSystemPrompt>
): Promise<void> {
  await with_test_redis((redis) => redis.set(PROMPTS_CONFIG_KEY, JSON.stringify({ prompts })));
}

export async function read_prompts_config(): Promise<LivePromptsConfig | null> {
  const raw = await with_test_redis((redis) => redis.get(PROMPTS_CONFIG_KEY));
  return raw === null ? null : (JSON.parse(raw) as LivePromptsConfig);
}

/** Publishes config as the running controller's governance:config. */
export async function seed_governance(config: unknown): Promise<void> {
  await with_test_redis((redis) => redis.set(GOVERNANCE_CONFIG_KEY, JSON.stringify(config)));
}

/** Publishes spend (agent name to USD) as governance:spend. */
export async function seed_governance_spend(spend: Record<string, number>): Promise<void> {
  await with_test_redis((redis) => redis.set(GOVERNANCE_SPEND_KEY, JSON.stringify(spend)));
}

/** Publishes llms as the running controller's llms.yaml. */
export async function seed_llms(llms: unknown): Promise<void> {
  await with_test_redis((redis) => redis.set(LLMS_CONFIG_KEY, JSON.stringify(llms)));
}

/** Publishes agents as the ones with a replica up, the way the reconciler does. */
export async function seed_up_agents(agents: readonly string[]): Promise<void> {
  await with_test_redis((redis) => redis.sadd(UP_AGENTS_KEY, ...agents));
}

/** Marks agents stopped, the way a stop through the API does. */
export async function seed_stopped_agents(agents: readonly string[]): Promise<void> {
  await with_test_redis((redis) => redis.sadd(STOPPED_AGENTS_KEY, ...agents));
}

export async function read_stopped_agents(): Promise<string[]> {
  return with_test_redis((redis) => redis.smembers(STOPPED_AGENTS_KEY));
}

export async function read_governance_config(): Promise<unknown> {
  const raw = await with_test_redis((redis) => redis.get(GOVERNANCE_CONFIG_KEY));
  return raw === null ? null : JSON.parse(raw);
}

export async function read_desired_replicas(agent: string): Promise<string | null> {
  return with_test_redis((redis) => redis.get(desired_replicas_key(agent)));
}

export async function read_governance_spend(): Promise<unknown> {
  const raw = await with_test_redis((redis) => redis.get(GOVERNANCE_SPEND_KEY));
  return raw === null ? null : JSON.parse(raw);
}

/** A workflow's default max cost of a request, as the endpoint reads it. */
export async function read_max_cost_per_request(workflow: string): Promise<string | null> {
  return with_test_redis((redis) => redis.hget(MAX_COST_PER_REQUEST_KEY, workflow));
}

/** A workflow's on_max_cost JSON, as its Local Controllers read it. */
export async function read_on_max_cost(workflow: string): Promise<string | null> {
  return with_test_redis((redis) => redis.hget(ON_MAX_COST_KEY, workflow));
}

/** Runs the tick's prompts job on workflow_id now, as the registered-workflows tick would: its
 * prompts.yaml prompts are stored and its live versions published to prompts:config. */
export async function reconcile_prompts_now(workflow_id: string): Promise<void> {
  await with_redis(workflow_id, async (redis) =>
    reconcile_live_prompts(redis, workflow_id, await assert_workflow_running(redis, workflow_id))
  );
}
