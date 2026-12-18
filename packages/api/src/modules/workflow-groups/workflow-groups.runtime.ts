// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { z } from 'zod';
import type { RedisClient } from 'bun';

import { conflict } from '@core/errors';
import { parse_json } from '@core/json';

import {
  ACTIVE_AGENTS_KEY,
  agent_replicas_key,
  agent_spec_key,
  desired_replicas_key,
  LAUNCH_ERRORS_KEY,
  MACHINE_ERRORS_KEY,
  REDIS_PASSWORD_ROTATION_KEY,
  replica_failures_key,
  replica_key,
  REQUEST_EVENTS_CHANNEL,
} from '../registry/registry.contract';
import { running_workflows } from '../registry/registry.redis';
import { with_group_redis } from '../registry/registry.source';
import { read_endpoint, reported_endpoint } from '../runtime/runtime.endpoint';
import { refuse_while_rotating } from './workflow-groups.errors';
import { ROTATION_STATES } from './workflow-groups.types';
import type { DeployReport } from './workflow-groups.target';
import type {
  AgentStatus,
  Endpoint,
  RedisPasswordRotation,
  ReplicaFailure,
} from './workflow-groups.types';

// The running deploy's endpoint, agents, machine errors and Redis password rotation, read from
// the workflow group's Redis as the Global Controller and the reconciler keep them there,
// through the Redis `canyonos deploy` registered with this dashboard
// (PUT /v1/workflow-groups/:id/dashboard); and a rotation asked for there.

export type RuntimeStatus = Pick<
  DeployReport,
  'endpoint' | 'agents' | 'machine_errors' | 'redis_password_rotation' | 'errors'
>;

const NOT_REGISTERED = 'Not registered with the dashboard; run canyonos deploy again';
const NOT_PUBLISHED = 'The Global Controller has not published to its Redis yet';
const ENDPOINT_UNREADABLE = 'The endpoint the Global Controller published in Redis is unreadable';

const AgentNamesSchema = z.array(z.string());
const AgentSpecSchema = z.object({
  name: z.string().min(1),
  // A toy bundle: one replica that runs every agent listed here.
  agents: z.array(z.object({ name: z.string().min(1) })).optional(),
});

const unread = (errors: string[]): RuntimeStatus => ({
  endpoint: null,
  agents: null,
  machine_errors: null,
  redis_password_rotation: null,
  errors,
});

/** What the workflow group serves through this API, null while it publishes nothing. */
async function read_reported_endpoint(
  redis: RedisClient,
  workflow_group_id: string
): Promise<{ endpoint: Endpoint | null; error?: string }> {
  const read = await read_endpoint(redis);
  if (read.published) return { endpoint: reported_endpoint(workflow_group_id, read.record) };
  return read.unreadable ? { endpoint: null, error: ENDPOINT_UNREADABLE } : { endpoint: null };
}

/** A replica counts as running once its launch finished: only the last write adds `address`. */
async function running_replicas(redis: RedisClient, agent: string): Promise<number> {
  const replica_ids = await redis.smembers(agent_replicas_key(agent));
  const addresses = await Promise.all(
    replica_ids.map((replica_id) => redis.hget(replica_key(replica_id), 'address'))
  );
  return addresses.filter(Boolean).length;
}

function desired_replicas(raw: string | null): number {
  const desired = raw === null ? Number.NaN : Number(raw);
  return Number.isInteger(desired) ? Math.max(0, desired) : 0;
}

/** Failures in the last hour that make an agent crashlooping. */
export const CRASHLOOP_FAILURES = 3;
const FAILURE_WINDOW_MS = 3_600_000;

const ReplicaFailureEntrySchema = z.object({
  at: z.number(),
  replica_id: z.string().nullable().catch(null),
  reason: z.string(),
});

export type ReplicaFailures = Pick<
  AgentStatus,
  'failures_last_hour' | 'last_failure' | 'crashlooping'
>;

export const NO_REPLICA_FAILURES: ReplicaFailures = {
  failures_last_hour: 0,
  last_failure: null,
  crashlooping: false,
};

/** How often `name`'s replicas failed in the last hour, and the newest failure, as its replicas
 * and the reconciler record them; an entry that does not parse is skipped. */
export async function read_replica_failures(
  redis: RedisClient,
  name: string,
  now = Date.now()
): Promise<ReplicaFailures> {
  const failures = (await redis.lrange(replica_failures_key(name), 0, -1)).flatMap((raw) => {
    const entry = ReplicaFailureEntrySchema.safeParse(parse_json(raw));
    return entry.success ? [entry.data] : [];
  });
  const newest = failures.reduce<(typeof failures)[number] | null>(
    (latest, failure) => (latest === null || failure.at > latest.at ? failure : latest),
    null
  );
  const failures_last_hour = failures.filter(
    (failure) => now - failure.at * 1000 <= FAILURE_WINDOW_MS
  ).length;
  const last_failure: ReplicaFailure | null = newest && {
    at: new Date(newest.at * 1000).toISOString(),
    replica_id: newest.replica_id,
    reason: newest.reason,
  };
  return {
    failures_last_hour,
    last_failure,
    crashlooping: failures_last_hour >= CRASHLOOP_FAILURES,
  };
}

/** Each of `agents` with its replica failures from the workflow group's Redis; null while the
 * dashboard knows no Redis of the group. */
export function with_replica_failures(
  workflow_group_id: string,
  agents: Omit<AgentStatus, keyof ReplicaFailures>[]
): Promise<AgentStatus[] | null> {
  return with_group_redis(workflow_group_id, (redis) =>
    Promise.all(
      agents.map(async (agent) => ({
        ...agent,
        ...(await read_replica_failures(redis, agent.name)),
      }))
    )
  );
}

/** Each published agent's desired and running replica counts and why its last launch failed,
 * if it did; none while no agent spec is published. Each agent of a toy bundle is listed with
 * its bundle's counts. */
async function read_agents(
  redis: RedisClient,
  running: Record<string, string>
): Promise<AgentStatus[]> {
  const workflow_ids = new Map(Object.entries(running).map(([id, workflow]) => [workflow, id]));
  const names = AgentNamesSchema.safeParse(parse_json(await redis.get(ACTIVE_AGENTS_KEY)));
  if (!names.success) return [];
  const launch_errors = await redis.hgetall(LAUNCH_ERRORS_KEY);
  const agents = await Promise.all(
    names.data.map(async (listed): Promise<AgentStatus[]> => {
      const spec = AgentSpecSchema.safeParse(parse_json(await redis.get(agent_spec_key(listed))));
      if (!spec.success) return [];
      const { name } = spec.data;
      // Agents are named `<workflow>.<agent>`.
      const workflow_id = workflow_ids.get(name.split('.')[0]!);
      const desired = desired_replicas(await redis.get(desired_replicas_key(name)));
      const running_count = await running_replicas(redis, name);
      const failures = await read_replica_failures(redis, name);
      return (spec.data.agents ?? [spec.data]).map((agent) => ({
        agent_id: workflow_id ? Bun.randomUUIDv5(agent.name, workflow_id) : null,
        name: agent.name,
        desired_replicas: desired,
        running_replicas: running_count,
        launch_error: launch_errors[name] ?? null,
        ...failures,
      }));
    })
  );
  return agents.flat();
}

/** The Redis password rotation asked for last, as far as the reconciler got; null when none
 * was. */
function rotation_of(record: Record<string, string>): RedisPasswordRotation | null {
  const { requested } = record;
  if (!requested) return null;
  // The reconciler has yet to take it: what the record says is of an earlier request.
  if (record.answering !== requested) return { requested, state: 'rotating', message: null };
  const state = ROTATION_STATES.find((known) => known === record.state) ?? 'rotating';
  return { requested, state, message: record.message || null };
}

/** Asks the deploy's reconciler for a new password for each user of the workflow group's Redis
 * (core's reconciler/redis_rotation.py): 409 while a rotation runs, or while the dashboard
 * knows no Redis of the group. Two requests at once, or one the reconciler takes as it is
 * written, ask for no more than a rotation after the one running. */
export async function request_redis_password_rotation(
  workflow_group_id: string
): Promise<RedisPasswordRotation> {
  const requested = new Date().toISOString();
  const asked = await with_group_redis(workflow_group_id, async (redis) => {
    refuse_while_rotating(rotation_of(await redis.hgetall(REDIS_PASSWORD_ROTATION_KEY)));
    await redis.hset(REDIS_PASSWORD_ROTATION_KEY, 'requested', requested);
    return true;
  });
  if (asked === null) throw conflict('workflow_groups.not_registered', NOT_REGISTERED);
  return { requested, state: 'rotating', message: null };
}

/** What the controller on redis keeps of the deploy, unless it runs none of `workflow_ids`:
 * then its Redis still holds an earlier deploy's state, or nothing yet. */
async function read_runtime(
  redis: RedisClient,
  workflow_group_id: string,
  workflow_ids: readonly string[]
): Promise<RuntimeStatus> {
  const running = await running_workflows(redis);
  if (!workflow_ids.some((workflow_id) => workflow_id in running)) return unread([NOT_PUBLISHED]);
  const { endpoint, error } = await read_reported_endpoint(redis, workflow_group_id);
  return {
    endpoint,
    agents: await read_agents(redis, running),
    machine_errors: await redis.hgetall(MACHINE_ERRORS_KEY),
    redis_password_rotation: rotation_of(await redis.hgetall(REDIS_PASSWORD_ROTATION_KEY)),
    errors: error ? [error] : [],
  };
}

/** The deploy's endpoint, agents and machine errors from the workflow group's Redis; a part
 * that could not be read is left null and named under `errors`. */
export async function read_runtime_status(workflow_group_id: string): Promise<RuntimeStatus> {
  try {
    const status = await with_group_redis(workflow_group_id, (redis, workflow_ids) =>
      read_runtime(redis, workflow_group_id, workflow_ids)
    );
    return status ?? unread([NOT_REGISTERED]);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return unread([`Could not read the deploy's state in Redis: ${message}`]);
  }
}

/** Each event the workflow group's endpoint publishes on REQUEST_EVENTS_CHANNEL, as one
 * Server-Sent Event, until the caller goes; 409 while the dashboard knows no Redis of it. */
export async function request_events(
  workflow_group_id: string,
  signal: AbortSignal
): Promise<Response> {
  const encoder = new TextEncoder();
  let send = (_message: string): void => {};
  let end = (): void => {};
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      send = (message) => controller.enqueue(encoder.encode(`data: ${message}\n\n`));
      end = () => controller.close();
    },
  });
  const subscribed = Promise.withResolvers<true>();
  const streaming = with_group_redis(workflow_group_id, async (redis) => {
    await redis.subscribe(REQUEST_EVENTS_CHANNEL, (message) => send(message));
    subscribed.resolve(true);
    // with_group_redis closes the connection, and with it the subscription, once this returns.
    const dropped = await new Promise<boolean>((resolve) => {
      signal.addEventListener('abort', () => resolve(false), { once: true });
      redis.onclose = () => resolve(true);
    });
    // A dropped connection ends the stream, so the caller reconnects and subscribes again.
    if (dropped) end();
    return true;
  });
  if (!(await Promise.race([subscribed.promise, streaming]))) {
    throw conflict('workflow_groups.not_registered', NOT_REGISTERED);
  }
  return new Response(body, {
    headers: { 'content-type': 'text/event-stream', 'cache-control': 'no-cache' },
  });
}
