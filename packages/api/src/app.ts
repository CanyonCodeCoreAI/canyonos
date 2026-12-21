// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { cors } from '@elysiajs/cors';
import { openapi } from '@elysiajs/openapi';
import { Elysia } from 'elysia';
import { ZodFirstPartyTypeKind } from 'zod';
import { ignoreOverride, zodToJsonSchema } from 'zod-to-json-schema';
import type { ZodOptionalDef, ZodType, ZodTypeDef } from 'zod';

import { close_db, run_migrations } from '@api/db/client';
import { set_database_state, wait_for_database } from '@api/db/database';
import { seedDevData } from '@api/db/seed';
import { apiKeyGuard } from '@api/modules/auth/auth.plugin';
import { authRoutes } from '@api/modules/auth/auth.routes';
import { healthRoutes } from '@api/modules/health/health.routes';
import { start_registered_workflows_tick } from '@api/modules/registry/registry.service';
import { registry_source } from '@api/modules/registry/registry.source';
import { resourcesRoutes } from '@api/modules/resources/resources.routes';
import { start_requests_retention } from '@api/modules/runtime/runtime.retention';
import { workflowCallRoutes } from '@api/modules/runtime/runtime.routes';
import {
  start_logs_retention,
  start_metrics_retention,
} from '@api/modules/telemetry/telemetry.retention';
import { resume_apply_loops } from '@api/modules/workflow-groups/workflow-groups.apply';
import {
  noCorsOnWorkflowGroups,
  workflowGroupsGuard,
} from '@api/modules/workflow-groups/workflow-groups.caller';
import {
  MAX_UPLOAD_BYTES,
  workflowGroupsRoutes,
} from '@api/modules/workflow-groups/workflow-groups.routes';
import { WORKFLOW_GROUP_MODELS } from '@api/modules/workflow-groups/workflow-groups.types';
import { workflowsRoutes } from '@api/modules/workflows/workflows.routes';
import { dotSegmentGuard } from '@core/dot-segments';
import { config } from '@core/env';
import { ApiErrorSchema, errorPlugin } from '@core/errors';
import { emit_metric, LOG_DOMAINS, logger } from '@core/logger';
import { begin_request, request_timing } from '@core/request-context';
import { securityHeaders } from '@core/security-headers';

import packageJson from '../package.json';

const http_logger = logger.child({ domain: LOG_DOMAINS.HTTP });
const database_logger = logger.child({ domain: LOG_DOMAINS.DB });

// Probes, asked every few seconds: no request metric for them.
const UNMEASURED_PATHS = new Set(['/v1/healthz', '/v1/readyz']);

// The API reference page /docs loads; pinned, so it does not change under a running API.
const SCALAR_VERSION = '1.76.4';

// The API reference at /docs. It reads the spec from docs/json, relative so it also works behind
// a proxy's prefix. The plugin's own page writes the spec into a single-quoted HTML attribute
// without escaping it, so any ' in a description cut it short and the page rendered empty.
const API_REFERENCE_PAGE = `<!doctype html>
<html>
  <head>
    <title>CanyonOS API</title>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
  </head>
  <body>
    <script id="api-reference" data-configuration='${JSON.stringify({ url: 'docs/json' })}'></script>
    <script src="https://cdn.jsdelivr.net/npm/@scalar/api-reference@${SCALAR_VERSION}/dist/browser/standalone.min.js" crossorigin></script>
  </body>
</html>
`;

// The overview at the top of /docs, in Markdown. It is written for a developer new to CanyonOS.
const API_OVERVIEW = `The CanyonOS API deploys workflow groups and reports on the workflows they run. The \`canyonos\` CLI, the optional CanyonOS dashboard and your own clients use this API.

## Terms

- **Workflow**: one folder deployed with \`canyonos deploy\`. The \`workflow_id\` identifies it.
- **Workflow group**: the workflows deployed together. The \`workflow_group_id\` identifies it.
- **Agent**: one entry under \`agents:\` in \`workflow_config.yaml\`.
- **Replica**: one running copy of an agent. An agent can have many replicas.
- **Global Controller**: the process that runs a workflow group. It sends the group's telemetry to this API.
- **Target**: where the API runs workflow groups. The default target is Docker. Set \`CANYONOS_TARGET=kubernetes\` to use Kubernetes.

## Get started

1. Call \`GET /v1/readyz\`. A 200 response means the API is ready.
2. Call \`GET /v1/auth/status\`. If \`api_key_required\` is \`true\`, send an API key with each request.
3. Call \`GET /v1/auth/check\` with your key. A 200 response means the key is valid.
4. Call \`GET /v1/workflows\` to list the workflows your key can read.
5. Use the \`workflow_group_id\` and \`workflow_id\` of a workflow to call its routes under \`/v1/workflow-groups/{workflow_group_id}/workflows/{workflow_id}\`.

## Authentication

Send your key or token in the \`Authorization: Bearer <key>\` header.

### API keys

Each workflow group has its own API key. The deploy sets the key. A workflow group deployed without a key is open to every caller.

The API checks the key before it reads the rest of the request. When workflow groups have keys, a key that opens none of them returns 401. A missing key also returns 401, except on \`/v1/workflows\` and \`GET /v1/resources/overview\`. Without a key, those routes return only the workflows of open workflow groups.

| Routes | Access |
| --- | --- |
| \`GET /v1/healthz\`, \`GET /v1/readyz\`, \`GET /v1/auth/status\` | No key needed. |
| \`GET /v1/auth/check\` | Needs a key that opens a workflow group. If no workflow group has a key, every caller gets 200. |
| \`/v1/workflows\` | Returns the workflows of open workflow groups and of the groups your key opens. |
| \`GET /v1/resources/overview\` | Returns the totals for each workflow of open workflow groups and of the groups your key opens. |
| \`/v1/workflow-groups/{workflow_group_id}/workflows/{workflow_id}/\` followed by \`requests\`, \`futures\`, \`metrics\`, \`monitoring\`, \`prompts\`, \`scaling\`, \`governance\`, \`history\` or \`sample-data\` | Need the key of that workflow group. A key that opens a different workflow group returns 404 \`workflows.not_found\`. |
| \`POST /v1/workflow-groups/{workflow_group_id}/traces\`, \`/metrics\` and \`/logs\` | No key needed. The Global Controller sends telemetry to these routes and holds no key. |
| Other \`/v1/workflow-groups\` routes | Depend on the target. The next two sections describe each target. |

### Workflow group routes on Docker

These routes accept the deploy key of the machine or the key of the workflow group. \`CANYONOS_DEPLOY_KEY_HASH\` holds the SHA-256 hash of the deploy key.

- A workflow group without a key is open.
- A new workflow group that the API has no record of accepts only the deploy key.
- \`GET /v1/workflow-groups\` lists every workflow group for the deploy key. For any other key, it lists the open groups and the groups the key opens.
- If \`CANYONOS_DEPLOY_KEY_HASH\` is not set, routes that need the deploy key accept every caller.

### Workflow group routes on Kubernetes

Send your Kubernetes token as \`Authorization: Bearer <token>\`. Your Kubernetes account needs permissions on CanyonProjects in the namespace of the workflow group:

- \`get\` to read a workflow group.
- \`update\` to change a workflow group.

## Time ranges

Most read routes take \`from\` and \`to\` query parameters as ISO 8601 date-times. The API returns 422 when the range breaks one of these rules:

- \`from\` must be earlier than \`to\`.
- \`from\` must not be earlier than 2000-01-01.
- \`to\` must not be more than one day in the future.
- The range must not span more than 366 days.

The API counts a request in the range where the request started. It includes the whole request, even if the request ended after \`to\`. Log records and machine samples use their own timestamps.

## Errors

Each error response is JSON with an \`error\` code and a \`message\`. Some errors also include \`details\`, \`findings\` or \`warnings\`. Each response has an \`x-request-id\` header. Include it when you report a problem.

The API starts before its database is ready. Until the database is migrated and reachable, each route that reads the database returns 503 \`database.unavailable\`. The key checks read the database too. Call \`GET /v1/readyz\` to find out when the API is ready.`;

// The sections of /docs, in the order a new developer reads them.
const API_TAGS = [
  { name: 'System', description: 'Check that the API is running and ready.' },
  { name: 'Auth', description: 'Find out whether you need an API key, and test a key.' },
  {
    name: 'Workflows',
    description: 'List the workflows your key can read, and manage the stored data of a workflow.',
  },
  { name: 'Resources', description: 'Compare cost, requests and tokens across your workflows.' },
  {
    name: 'WorkflowGroups',
    description:
      'Upload, deploy, check and stop workflow groups. The `canyonos` CLI uses these routes.',
  },
  {
    name: 'Requests',
    description: 'List the requests a workflow handled, and read the trace of each request.',
  },
  { name: 'Metrics', description: 'Read the cost, token use and latency of a workflow.' },
  {
    name: 'Monitoring',
    description: 'Read the traffic, errors, logs, model calls and resource use of a workflow.',
  },
  {
    name: 'Prompts',
    description: 'Read the prompts of a workflow, and choose which system prompt is live.',
  },
  { name: 'Scaling', description: 'Read and change how the agents of a workflow scale.' },
  {
    name: 'Governance',
    description: 'Set rules and spend limits for agents, and stop or start agents.',
  },
  {
    name: 'Budget',
    description:
      "Set a workflow's max cost per request, and answer a paused request's budget question.",
  },
  {
    name: 'Telemetry',
    description:
      'Receive OpenTelemetry (OTLP) traces, metrics and logs from a Global Controller. These routes need no key.',
  },
];

// The error every route answers: one component, which each error answer refers to.
const ERROR_COMPONENT = 'ApiError';
// Each registered model, by its schema, so a model nested in another is a reference to its
// component and the SDK generators make one type of each.
const COMPONENT_NAMES = new Map<ZodTypeDef, string>(
  Object.entries(WORKFLOW_GROUP_MODELS).map(([name, schema]) => [schema._def, name])
);
const component_ref = (name: string) => ({ $ref: `#/components/schemas/${name}` });
/** The schema `def` makes optional, if it is a ZodOptional. */
const optional_of = (def: ZodTypeDef): ZodTypeDef | undefined =>
  def instanceof Object && 'typeName' in def && def.typeName === ZodFirstPartyTypeKind.ZodOptional
    ? (def as ZodOptionalDef).innerType._def
    : undefined;

const to_openapi_schema = (schema: ZodType) =>
  zodToJsonSchema(schema, {
    target: 'openApi3',
    $refStrategy: 'none',
    override: (def, refs) => {
      if (def === ApiErrorSchema._def) return component_ref(ERROR_COMPONENT);
      // A model itself, where it is the component, stays whole; an optional body of one is the
      // model, which the route's description says may be left out.
      const nested = refs.currentPath.length > refs.basePath.length;
      const model = nested ? def : optional_of(def);
      const name = model && COMPONENT_NAMES.get(model);
      return name ? component_ref(name) : ignoreOverride;
    },
  });

export const app = new Elysia({ name: 'canyonos.api' })
  .use(errorPlugin)
  .use(securityHeaders())
  // First, so every refusal after it carries the request's id.
  .onRequest(({ request, set }) => {
    set.headers['x-request-id'] = begin_request(request).request_id;
  })
  .onAfterResponse(({ request, set, path: route }) => {
    const timing = request_timing(request);
    const path = new URL(request.url).pathname;
    if (!timing || UNMEASURED_PATHS.has(path)) return;
    emit_metric(
      'http.request.duration',
      Math.round((performance.now() - timing.started_at) * 100) / 100,
      {
        request_id: timing.request_id,
        method: request.method,
        path,
        route,
        status: set.status ?? 200,
      }
    );
  })
  // Before every guard: a `..` the router matches but request.url resolves would let a guard
  // judge another path than the route that answers.
  .use(dotSegmentGuard)
  // Before the CORS plugin, so a /v1/workflow-groups request it refuses gets no CORS answer.
  .use(workflowGroupsGuard)
  .use(cors())
  .use(noCorsOnWorkflowGroups)
  // After the CORS plugin, which answers a preflight before it, and whose headers a browser
  // needs to read the 401.
  .use(apiKeyGuard)
  .use(
    openapi({
      path: '/docs',
      provider: null,
      mapJsonSchema: { zod: to_openapi_schema },
      documentation: {
        info: {
          title: 'CanyonOS API',
          // The version every CanyonOS package shares, which `bun run version:set` writes.
          version: packageJson.version,
          description: API_OVERVIEW,
        },
        tags: API_TAGS,
        components: {
          schemas: {
            [ERROR_COMPONENT]: zodToJsonSchema(ApiErrorSchema, {
              target: 'openApi3',
              $refStrategy: 'none',
            }) as Record<string, unknown>,
          },
          securitySchemes: {
            bearerAuth: { type: 'http', scheme: 'bearer' },
            kubernetesToken: { type: 'http', scheme: 'bearer' },
          },
        },
      },
    })
  )
  // A handler, not a static Response: a static one keeps `bun test` from seeing any test finish.
  .get(
    '/docs',
    () =>
      new Response(API_REFERENCE_PAGE, {
        headers: { 'content-type': 'text/html; charset=utf-8' },
      }),
    { detail: { hide: true } }
  )
  .use(healthRoutes)
  .use(authRoutes)
  .use(resourcesRoutes)
  .use(workflowsRoutes)
  .use(workflowGroupsRoutes)
  // At the root, unversioned, as the workflow group's own endpoint served them.
  .use(workflowCallRoutes);

export type CanyonosApi = typeof app;

/** What runs on the database once it is ready; stopped on shutdown. */
const background: { stop(): void }[] = [];

/** Readies the database the routes need, then starts the loops that read it, unless `signal`
 * aborts first: the API is shutting down. */
async function prepare_database(signal: AbortSignal): Promise<void> {
  // A loop started while the API shuts down is stopped at once: stop() has already run.
  const keep = (loop: { stop(): void }) => {
    if (signal.aborted) loop.stop();
    else background.push(loop);
  };
  await wait_for_database(signal);
  if (signal.aborted) return;
  set_database_state('migrating');
  await run_migrations();
  await seedDevData();
  // The registry's source brings it up to date: on Kubernetes the operator's list, synced
  // from then on; on Docker a controller on the configured Redis, registered once.
  const registry = await registry_source().start();
  if (registry) keep(registry);
  // On Kubernetes first finds the deploys running in the cluster again, then resumes nothing.
  await resume_apply_loops();
  if (signal.aborted) return;
  keep(start_registered_workflows_tick(config.registry.tickIntervalMs));
  keep(start_metrics_retention());
  keep(start_logs_retention());
  keep(start_requests_retention());
  set_database_state('ready');
  database_logger.info('Database ready', { env: config.environment });
}

/** A started API: `stop` closes its connections, the loops on its database and the database. */
export interface RunningApi {
  stop(): Promise<void>;
}

/** Listens at once and readies the database in the background, so /v1/healthz, /v1/readyz and
 * /v1/auth/status answer while it is down and every route that needs it answers 503. A setup that
 * fails once the database answers (a migration, a restore) exits the process with code 1, so its
 * restart policy, or Kubernetes, starts it again; a database that does not answer is waited for. */
export function start_api({ host, port }: { host: string; port: number }): RunningApi {
  http_logger.info('Starting API', { env: config.environment });
  // Bun's own cap is 128 MB; a workflow archive may be larger.
  const listening = app.listen(
    { hostname: host, port, maxRequestBodySize: MAX_UPLOAD_BYTES },
    ({ port }) => {
      http_logger.info('API listening', { host, port, env: config.environment });
    }
  );
  const shutting_down = new AbortController();
  void prepare_database(shutting_down.signal).catch((error: unknown) => {
    // A shutdown closing the database under the setup is no failure: it exits 0 itself.
    if (shutting_down.signal.aborted) return;
    set_database_state('failed');
    database_logger.error('Database setup failed; exiting so the API is started again', {
      error,
    });
    process.exit(1);
  });
  return {
    async stop() {
      shutting_down.abort();
      for (const loop of background.splice(0)) loop.stop();
      // Closes open connections too: a followed log or a long stop would hold a graceful stop.
      await listening.stop(true);
      await close_db();
    },
  };
}
