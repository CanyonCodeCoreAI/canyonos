// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { helpers } from './env.helpers';

const env = Bun.env;
const { parseInteger, parseBoolean } = helpers;

const APP_ENVIRONMENTS = ['development', 'test', 'production', 'demo', 'staging'] as const;
export type AppEnvironment = (typeof APP_ENVIRONMENTS)[number];

export function resolveAppEnvironment(value: string | undefined): AppEnvironment {
  if (value === undefined || value === '') return 'development';
  if ((APP_ENVIRONMENTS as readonly string[]).includes(value)) return value as AppEnvironment;
  throw new Error(`APP_ENV must be one of ${APP_ENVIRONMENTS.join(', ')}, got ${value}`);
}

export function resolveConfiguredEnvironment(
  appEnv: string | undefined,
  nodeEnv: string | undefined
): AppEnvironment {
  return resolveAppEnvironment(appEnv || nodeEnv);
}

const environment = resolveConfiguredEnvironment(env.APP_ENV, env.NODE_ENV);

const KEY_HASH = /^[0-9a-f]{64}$/;

/** A key's hash read from the variable `name`: its sha256 in lowercase hex, or null for none. */
export function resolveKeyHash(name: string, value: string | undefined): string | null {
  if (value === undefined || value === '') return null;
  if (KEY_HASH.test(value)) return value;
  throw new Error(
    `${name} must be the sha256 of the key as 64 lowercase hex characters, or empty for none`
  );
}

const DEVELOPMENT_REDIS_PASSWORD_KEY = 'canyonos-local-development-only-redis-password-key';
const MIN_REDIS_PASSWORD_KEY_LENGTH = 32;

/** The key the API encrypts each workflow's Redis password with before storing it. Development
 * and test fall back to a fixed key; anywhere else a missing, committed, or short key refuses
 * the start. */
export function resolveRedisPasswordKey(
  key: string | undefined,
  environment: AppEnvironment
): string {
  if (environment === 'development' || environment === 'test') {
    return key || DEVELOPMENT_REDIS_PASSWORD_KEY;
  }
  if (!key || key === DEVELOPMENT_REDIS_PASSWORD_KEY) {
    throw new Error(
      'REDIS_PASSWORD_ENCRYPTION_KEY must be set outside development and test. Generate one with `openssl rand -base64 32`.'
    );
  }
  if (key.length < MIN_REDIS_PASSWORD_KEY_LENGTH) {
    throw new Error(
      `REDIS_PASSWORD_ENCRYPTION_KEY must be at least ${MIN_REDIS_PASSWORD_KEY_LENGTH} characters. Generate one with \`openssl rand -base64 32\`.`
    );
  }
  return key;
}

// canyonos_shared/redis_address.py's, which `bun run copied-values:check` checks these against.
const REDIS_HOST_ENV = 'CANYONOS_REDIS_HOST';
const REDIS_PORT_ENV = 'CANYONOS_REDIS_PORT';
const DEFAULT_REDIS_PORT = 6379;

const canyonos = {
  redisHost: env[REDIS_HOST_ENV] ?? 'host.docker.internal',
  redisPort: parseInteger(env[REDIS_PORT_ENV], DEFAULT_REDIS_PORT),
  redisPasswordKey: resolveRedisPasswordKey(env.REDIS_PASSWORD_ENCRYPTION_KEY, environment),
  // Kubernetes: the workflows (and their Redis) the operator lists for this API.
  workflowsFile: env.CANYONOS_PROJECTS_FILE ?? null,
};

/** How often the API visits the Redis of every registered workflow: governance spend, live
 * prompts. */
const registry = {
  tickIntervalMs: parseInteger(env.WORKFLOWS_TICK_INTERVAL_MS, 60_000),
};

/** A retention period in whole days; zero or less would delete every metric as it arrives. */
function resolveRetentionDays(name: string, value: string | undefined, fallback: number): number {
  if (value === undefined || value === '') return fallback;
  if (!/^\d+$/.test(value) || Number(value) < 1) {
    throw new Error(`${name} must be a whole number of days, at least 1, got ${value}`);
  }
  return Number(value);
}

const metrics = {
  rawRetentionDays: resolveRetentionDays(
    'METRICS_RAW_RETENTION_DAYS',
    env.METRICS_RAW_RETENTION_DAYS,
    3
  ),
  rollupRetentionDays: resolveRetentionDays(
    'METRICS_ROLLUP_RETENTION_DAYS',
    env.METRICS_ROLLUP_RETENTION_DAYS,
    120
  ),
};

/** How long the dashboard keeps logs. OTel export is the long-term store. */
const logs = {
  retentionDays: resolveRetentionDays('LOGS_RETENTION_DAYS', env.LOGS_RETENTION_DAYS, 7),
  warningRetentionDays: resolveRetentionDays(
    'LOGS_WARNING_RETENTION_DAYS',
    env.LOGS_WARNING_RETENTION_DAYS,
    30
  ),
};

const docker = {
  // The Docker Engine socket /v1/workflow-groups drives each workflow group's Global Controller container
  // through; empty runs the API without Docker, and every /v1/workflow-groups route answers 503.
  socket: env.DOCKER_SOCKET === '' ? null : (env.DOCKER_SOCKET ?? '/var/run/docker.sock'),
  // `CANYONOS_API_CONTAINER`: the container this API runs in, which joins each Docker workflow
  // group's network to reach its Redis by name. Unset, as on the host or in a cluster, it
  // joins none and reaches each Redis as `reachable_redis_host` says.
  apiContainer: env.CANYONOS_API_CONTAINER || null,
};

/** `CANYONOS_TARGET`: where /v1/workflow-groups runs workflow groups, `kubernetes` in the cluster this API runs
 * in, `venv` as processes on this machine, anything else on Docker. One per process. */
export type WorkflowGroupTargetName = 'docker' | 'kubernetes' | 'venv';

/** How the API calls the Local Controllers of a workflow group's agent replicas over gRPC. */
const runtime = {
  // `CANYONOS_RUNTIME_CALL_ATTEMPTS`: how many times a call no replica answers is sent
  // before it fails, the waits between them doubling from half a second up to eight.
  callAttempts: Math.max(1, parseInteger(env.CANYONOS_RUNTIME_CALL_ATTEMPTS, 8)),
};

const workflowGroups = {
  target: (env.CANYONOS_TARGET === 'kubernetes' || env.CANYONOS_TARGET === 'venv'
    ? env.CANYONOS_TARGET
    : 'docker') as WorkflowGroupTargetName,
  // `CANYONOS_CORE_PYTHON`: on venv, the Python with canyonos_core that runs each Global Controller.
  corePython: env.CANYONOS_CORE_PYTHON,
};

const kubernetes = {
  // Another API server than the pod's own, such as `kubectl proxy`, called without a token;
  // the tests point it at a stand-in.
  apiUrl: env.CANYONOS_K8S_API || null,
  serviceHost: env.KUBERNETES_SERVICE_HOST || null,
  servicePort: env.KUBERNETES_SERVICE_PORT || '443',
  // The service account token, its CA and its namespace, as the chart projects them.
  serviceAccountDir:
    env.CANYONOS_K8S_SERVICE_ACCOUNT_DIR || '/var/run/secrets/kubernetes.io/serviceaccount',
  // The emptyDir the API shares with its core sidecar: each workflow group's upload, and the
  // sidecar's job queue, under `.canyonos`.
  workspaceDir: env.CANYONOS_WORKSPACE_DIR || '/workspace',
};

const LOCAL_DATABASE_URL = 'postgres://canyonos:canyonos@localhost:5432/canyonos';

/** `DATABASE_URL`: unset, development and test use a local database and anywhere else the start
 * is refused. A database that is set but down is waited for: the API listens before it connects. */
export function resolveDatabaseUrl(value: string | undefined, environment: AppEnvironment): string {
  if (value === undefined || value === '') {
    if (environment === 'development' || environment === 'test') return LOCAL_DATABASE_URL;
    throw new Error(
      `DATABASE_URL must be set explicitly outside development and test; refusing to default to a local database on a ${environment} environment.`
    );
  }
  return value;
}

export const config = {
  environment,
  canyonos,
  registry,
  metrics,
  logs,
  docker,
  workflowGroups,
  runtime,
  kubernetes,
  isDevelopment: environment === 'development',
  isProduction: environment === 'production',
  isDemo: environment === 'demo',
  isStaging: environment === 'staging',
  isTest: environment === 'test',
  app: {
    port: parseInteger(env.PORT, 8080),
    host: env.HOST ?? '0.0.0.0',
    // `API_URL`: where callers reach this API, which the workflow URLs it reports start with.
    apiUrl: env.API_URL ?? 'http://localhost:8080',
  },
  web: {
    publicUrl: env.WEB_PUBLIC_URL ?? 'http://localhost:5173',
  },
  database: {
    url: resolveDatabaseUrl(env.DATABASE_URL, environment),
  },
  seed: {
    devData: parseBoolean(env.SEED_DEV_DATA, false),
    // `SEED_DEV_API_KEY_HASH`: the key hash of every workflow group the dev seed makes; unset,
    // they are open.
    apiKeyHash: resolveKeyHash('SEED_DEV_API_KEY_HASH', env.SEED_DEV_API_KEY_HASH),
  },
  auth: {
    // `CANYONOS_DEPLOY_KEY_HASH`: the hash of this machine's deploy key, which creating a workflow
    // group on Docker takes; unset, creating one takes no key.
    deployKeyHash: resolveKeyHash('CANYONOS_DEPLOY_KEY_HASH', env.CANYONOS_DEPLOY_KEY_HASH),
  },
};

export type Config = typeof config;
