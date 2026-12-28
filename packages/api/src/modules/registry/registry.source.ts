// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { z } from 'zod';
import type { RedisClient } from 'bun';

import { config } from '@core/env';
import { AppError, notFound, unprocessable } from '@core/errors';
import { LOG_DOMAINS, logger } from '@core/logger';
import { with_redis_target } from '@core/redis';
import type { RedisTarget } from '@core/redis';

import { workflow_groups_repo } from '../workflow-groups/workflow-groups.repo';
import { API_KEY_HASH_KEY, CONTROLLER_IDENTITY_KEY } from './registry.contract';
import { listed_workflow_groups } from './registry.listed';
import { controller_redis_password } from './registry.network';
import {
  listed_workflow_group,
  registered_target,
  running_workflows,
  with_registered_target,
} from './registry.redis';
import { registry_repo } from './registry.repo';
import type { ListedWorkflowGroup } from './registry.listed';
import type { WorkflowGroupRegistration } from './registry.repo';
import type { RedisClientTls, RegisteredWorkflow } from './registry.types';

// Where the API learns which workflow groups run and how to reach each one's Redis. On
// Docker, `canyonos deploy` registers each workflow group (registry.service.ts) before its Global
// Controller starts, and an API started next to one controller registers that one's
// workflows itself (bootstrap_registry). On Kubernetes the operator lists the workflow groups
// (registry.listed.ts) and the API stores the workflows each group's Redis names. Each is a
// RegistrySource; registry_source() picks one. A workflow stays in its workflow group: each of
// these moves one into another workflow group only out of one it may take from, so a workflow
// group's key never reads another's history (registry.repo.ts).

/** How often the operator's list (Kubernetes) is brought into the API. */
const SYNC_MS = 10_000;

const registry_logger = logger.child({ domain: LOG_DOMAINS.DB });

/** What a controller published as its identity and its API key hash, before it is checked:
 * the hash "" for a workflow group with no key, null while it published none yet. */
interface PublishedIdentity {
  readonly workflow_group_id: string | null;
  readonly workflows: Record<string, string>;
  readonly api_key_hash: string | null;
}

const PublishedKeyHashSchema = z.string().regex(/^(?:[0-9a-f]{64})?$/);

/** How the api reaches and signs in to a workflow group's Redis, as the registration has it. */
type RegisteredRedis = Omit<WorkflowGroupRegistration, 'workflow_group_id' | 'workflows'>;

async function read_identity(redis: RedisClient): Promise<PublishedIdentity> {
  return {
    workflow_group_id: await redis.hget(CONTROLLER_IDENTITY_KEY, 'workflow_group_id'),
    workflows: await running_workflows(redis),
    api_key_hash: await redis.get(API_KEY_HASH_KEY),
  };
}

/** Stores each workflow of the identity, or gives an existing one the workflow group and the
 * new Redis, its password and its client certificate: the controller on the configured Redis is
 * this machine's own, so it takes a workflow from any workflow group, as the deploy key does. */
export async function save_controller_workflows(
  { workflow_group_id, workflows }: PublishedIdentity,
  redis: RegisteredRedis
): Promise<RegisteredWorkflow[]> {
  const group = z.string().uuid().safeParse(workflow_group_id);
  if (!group.success) {
    throw unprocessable(
      'registry.identity_unusable',
      `The controller on Redis port ${redis.redis_port} published no usable workflow group id`
    );
  }
  return registry_repo.save_registration(
    { workflow_group_id: group.data, workflows, ...redis },
    () => true
  );
}

/** The row of the workflow group the configured controller runs, with the key hash it published
 * (`auth:api_key_hash`, "" for none), so the API lists its workflows and its key signs in;
 * nothing while the controller has not published its hash yet, or published one that is no
 * sha256, which the next start reads again. */
async function adopt_controller_workflow_group(
  workflow_group_id: string,
  api_key_hash: string | null
): Promise<void> {
  const published = PublishedKeyHashSchema.safeParse(api_key_hash);
  if (!published.success) {
    registry_logger.warn(
      'The configured controller published no usable API key hash; its workflow group is ' +
        'not listed until it does',
      { workflow_group_id }
    );
    return;
  }
  await workflow_groups_repo.adopt(workflow_group_id, published.data || null);
}

/** Registers the workflows of a controller on the configured Redis (CANYONOS_REDIS_HOST and
 * CANYONOS_REDIS_PORT), for an API run beside one that no `canyonos deploy` registers, as
 * self-host does, and its workflow group with the API key hash it published. Docker deploys
 * register themselves (register_workflow_group), so no controller there, or none that published
 * its identity, is the usual case and only logged at debug; the API starts either way. */
async function bootstrap_registry(): Promise<void> {
  const redis: RegisteredRedis = {
    redis_host: config.canyonos.redisHost,
    redis_port: config.canyonos.redisPort,
    redis_username: '',
    redis_password: '',
    redis_tls: null,
  };
  try {
    const identity = await with_redis_target(
      registered_target(redis.redis_host, redis.redis_port, '', ''),
      read_identity
    );
    if (identity.workflow_group_id === null) {
      registry_logger.debug('No controller identity on the configured Redis to register');
      return;
    }
    const registered = await save_controller_workflows(identity, redis);
    if (registered.length > 0) {
      await adopt_controller_workflow_group(identity.workflow_group_id, identity.api_key_hash);
    }
  } catch (error) {
    if (error instanceof AppError && error.code === 'registry.controller_unreachable') {
      registry_logger.debug('No controller on the configured Redis to register', { error });
      return;
    }
    registry_logger.warn('Could not register the configured controller workflows', { error });
  }
}

// On Kubernetes nothing posts registrations: the API stores the workflows each listed
// workflow group's Global Controller publishes in its Redis (`controller:identity` `workflows`),
// by workflow id, with their workflow group, so each workflow's routes reach the
// group's Redis through it.

// The name and workflow group stored for each workflow, so an unchanged one costs no query.
const stored = new Map<string, string>();

/** Stores each workflow the listed workflow group's Redis names, and removes the row an older
 * API stored for the group itself. A workflow another listed workflow group holds stays
 * its own, and is logged: a Redis may name any id, and the one that runs it had it first; one a
 * workflow group the operator no longer lists held moves in. */
async function sync_listed_group(entry: ListedWorkflowGroup, listed: Set<string>): Promise<void> {
  const workflows = await with_redis_target(entry.redis, running_workflows);
  if (!stored.has(entry.project_id)) {
    await registry_repo.remove_group_row(entry.project_id);
    stored.set(entry.project_id, '');
  }
  for (const [workflow_id, name] of Object.entries(workflows)) {
    const record = `${entry.project_id}/${name}`;
    if (stored.get(workflow_id) === record) continue;
    const kept_by = await registry_repo.save_listed_workflow(
      { workflow_id, name, workflow_group_id: entry.project_id },
      (held_by) => !listed.has(held_by)
    );
    if (kept_by) {
      registry_logger.warn('A listed workflow group names a workflow another one runs', {
        workflow_group_id: entry.project_id,
        workflow_id,
        held_by: kept_by,
      });
      continue;
    }
    stored.set(workflow_id, record);
  }
}

/** Stores every workflow of each listed workflow group, read from its Redis each time, so a
 * workflow added to a running group shows up; a group whose Redis cannot be read is skipped
 * until the next sync. */
export async function sync_listed_workflows(
  path: string | null = config.canyonos.workflowsFile
): Promise<void> {
  const entries = await listed_workflow_groups(path);
  const listed = new Set(entries.keys());
  for (const entry of entries.values()) {
    await sync_listed_group(entry, listed).catch((error: unknown) =>
      registry_logger.warn("Could not store a listed workflow group's workflows", {
        error,
        workflow_group_id: entry.project_id,
      })
    );
  }
}

/** Syncs the operator's list now, then every SYNC_MS. */
async function start_listed_workflows_sync(): Promise<{ stop(): void }> {
  await sync_listed_workflows();
  const timer = setInterval(() => void sync_listed_workflows(), SYNC_MS);
  timer.unref();
  return { stop: () => clearInterval(timer) };
}

/** For tests: forget what was stored, so the next sync stores everything again. */
export function forget_synced_workflows(): void {
  stored.clear();
}

/** Where the API learns which workflow groups run and how to reach each one's Redis. */
export interface RegistrySource {
  /** At API start: brings the registry up to date with the source; a loop to stop, or null. */
  start(): Promise<{ stop(): void } | null>;
  /** Runs operation against workflow_id's Redis. */
  with_redis<T>(workflow_id: string, operation: (redis: RedisClient) => Promise<T>): Promise<T>;
  /** Runs operation against the workflow group's Redis with the workflow_id of each of its
   * workflows; null while the source knows no Redis of it. */
  with_group_redis<T>(
    workflow_group_id: string,
    operation: (redis: RedisClient, workflow_ids: string[]) => Promise<T>
  ): Promise<T | null>;
  /** Whether the background jobs may run on workflow_id: not once its group stopped or left the
   * source. */
  runs(workflow_id: string): Promise<boolean>;
  /** The client certificate workflow_id's workflow group takes on its internal traffic, its
   * Redis and its runtime's gRPC; null where that traffic is plaintext. */
  internal_tls(workflow_id: string): Promise<RedisClientTls | null>;
}

/** Runs operation against the Redis a Docker workflow group registered at target. When that
 * Redis refuses the password stored here, as once its passwords were rotated, takes the current
 * one from the group's Global Controller, stores it, and runs operation once more. */
async function with_current_login<T>(
  workflow_group_id: string | null,
  target: RedisTarget,
  operation: (redis: RedisClient) => Promise<T>
): Promise<T> {
  try {
    return await with_registered_target(workflow_group_id, target, operation);
  } catch (error) {
    const refused = error instanceof AppError && error.code === 'registry.redis_auth_failed';
    if (!refused || workflow_group_id === null || !target.username) throw error;
    const password = await controller_redis_password(workflow_group_id, target.username);
    if (!password || password === target.password) throw error;
    await registry_repo.save_group_password(workflow_group_id, password);
    registry_logger.info("Took the workflow group's new Redis password", { workflow_group_id });
    return with_registered_target(workflow_group_id, { ...target, password }, operation);
  }
}

/** Docker: the workflow groups `canyonos deploy` registered with their Redis, stored here, and
 * the workflows of a controller on the configured Redis (bootstrap_registry). A workflow that
 * never registered is read from the configured Redis. */
const registered_source: RegistrySource = {
  async start() {
    await bootstrap_registry();
    return null;
  },
  async with_redis<T>(workflow_id: string, operation: (redis: RedisClient) => Promise<T>) {
    const workflow = await registry_repo.find_redis(workflow_id);
    return with_current_login(
      workflow?.workflow_group_id ?? null,
      registered_target(
        workflow?.redis_host ?? null,
        workflow?.redis_port ?? config.canyonos.redisPort,
        workflow?.redis_username ?? '',
        workflow?.redis_password ?? '',
        workflow?.redis_tls
      ),
      operation
    );
  },
  async with_group_redis<T>(
    workflow_group_id: string,
    operation: (redis: RedisClient, workflow_ids: string[]) => Promise<T>
  ) {
    const group = await registry_repo.find_group_redis(workflow_group_id);
    if (!group?.redis_port) return null;
    const { redis_host, redis_port, redis_username, redis_password, redis_tls, workflow_ids } =
      group;
    return with_current_login(
      workflow_group_id,
      registered_target(redis_host, redis_port, redis_username, redis_password, redis_tls),
      (redis) => operation(redis, workflow_ids)
    );
  },
  async runs(workflow_id: string) {
    return !(await workflow_groups_repo.stopped_for(workflow_id));
  },
  async internal_tls(workflow_id: string) {
    return (await registry_repo.find_redis(workflow_id))?.redis_tls ?? null;
  },
};

/** Kubernetes: the workflow groups the operator lists (registry.listed.ts), each reached at its
 * Redis, signed in, while it is listed; their workflows are stored by sync_listed_workflows. */
const listed_source: RegistrySource = {
  start: start_listed_workflows_sync,
  async with_redis<T>(workflow_id: string, operation: (redis: RedisClient) => Promise<T>) {
    const entry = await listed_workflow_group(workflow_id);
    if (entry) return with_redis_target(entry.redis, operation);
    // Deleted from the cluster, or not ready: there is no Redis of it to fall back to.
    throw notFound(
      'registry.workflow_not_running',
      "This workflow isn't running in the cluster. Deploy it again with `canyonos deploy --target kubernetes`."
    );
  },
  async with_group_redis<T>(
    workflow_group_id: string,
    operation: (redis: RedisClient, workflow_ids: string[]) => Promise<T>
  ) {
    const entry = (await listed_workflow_groups()).get(workflow_group_id);
    if (!entry) return null;
    const workflows = await registry_repo.workflows_of_group(workflow_group_id);
    const workflow_ids = workflows.map(({ workflow_id }) => workflow_id);
    return with_redis_target(entry.redis, (redis) => operation(redis, workflow_ids));
  },
  async runs(workflow_id: string) {
    return (await listed_workflow_group(workflow_id)) !== null;
  },
  async internal_tls(workflow_id: string) {
    // The operator's own Redis takes only mutual TLS, and the client certificate it lists for
    // it is signed by the project's CA, which the runtime's gRPC takes too; `true` is a
    // customer's Redis over TLS, whose project's traffic is plaintext.
    const tls = (await listed_workflow_group(workflow_id))?.redis.tls;
    return typeof tls === 'object' ? tls : null;
  },
};

/** The registry's source: the operator's list when this API has one (CANYONOS_PROJECTS_FILE,
 * on Kubernetes), else the registrations. Read on each call, so a test can switch it. */
export function registry_source(): RegistrySource {
  return config.canyonos.workflowsFile ? listed_source : registered_source;
}

/** Runs operation against workflow_id's Redis, as the registry's source reaches it. */
export function with_redis<T>(
  workflow_id: string,
  operation: (redis: RedisClient) => Promise<T>
): Promise<T> {
  return registry_source().with_redis(workflow_id, operation);
}

/** Runs operation against the workflow group's Redis with the workflow_id of each of its
 * workflows, as the registry's source reaches it; null while the source knows no Redis of it. */
export function with_group_redis<T>(
  workflow_group_id: string,
  operation: (redis: RedisClient, workflow_ids: string[]) => Promise<T>
): Promise<T | null> {
  return registry_source().with_group_redis(workflow_group_id, operation);
}

/** The client certificate workflow_id's workflow group takes on its internal traffic, as the
 * registry's source knows it; null where that traffic is plaintext. */
export function internal_tls(workflow_id: string): Promise<RedisClientTls | null> {
  return registry_source().internal_tls(workflow_id);
}
