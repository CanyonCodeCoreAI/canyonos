// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { Elysia } from 'elysia';
import { z } from 'zod';
import type { Context } from 'elysia';

import { databasePlugin } from '@api/db/database';
import { early_refusal, payloadTooLarge } from '@core/errors';

import { decoded_segment } from '../auth/auth.plugin';
import { budgetRoutes } from '../budget/budget.routes';
import { governanceRoutes } from '../governance/governance.routes';
import { metricsRoutes } from '../metrics/metrics.routes';
import { monitoringRoutes } from '../monitoring/monitoring.routes';
import { promptsRoutes } from '../prompts/prompts.routes';
import { WorkflowGroupRegistrationSchema } from '../registry/registry.types';
import { requestsRoutes } from '../requests/requests.routes';
import { runtimeRoutes } from '../runtime/runtime.routes';
import { scalingRoutes } from '../scaling/scaling.routes';
import { telemetryRoutes } from '../telemetry/telemetry.routes';
import { workflowHistoryRoutes } from '../workflows/workflows.routes';
import { GroupWorkflowParams } from '../workflows/workflows.types';
import { upload_started } from './workflow-groups.apply';
import { check_settings_caller, opened_workflow_groups } from './workflow-groups.caller';
import { request_events } from './workflow-groups.runtime';
import {
  agent_logs,
  check_health,
  controller_log,
  delete_workflow,
  delete_workflow_group,
  get_finishing,
  get_status,
  get_workflow_graph,
  list_workflow_groups,
  list_workflows,
  put_workflow,
  put_workflow_group,
  register_workflows,
  rotate_redis_password,
  set_finishing,
} from './workflow-groups.service';
import {
  AgentParams,
  LogsQuery,
  TailQuery,
  WORKFLOW_GROUP_MODELS,
  WorkflowGroupParams,
} from './workflow-groups.types';

/** The largest workflow archive a PUT takes, as the Kubernetes receiver
 * (canyonos_core/kubernetes/receiver.py `MAX_UPLOAD_BYTES`). */
export const MAX_UPLOAD_BYTES = 512 * 1024 * 1024;

const PREFIX = '/v1/workflow-groups';
// The PUTs that change an upload, counted from before their body is read.
const UPLOAD_PATH = /^\/v1\/workflow-groups\/([^/]+)(?:\/workflows\/[^/]+)?$/;

// The deploy key or the workflow group's key on Docker, the caller's own Kubernetes login on
// Kubernetes.
const security: Record<string, string[]>[] = [{ bearerAuth: [] }, { kubernetesToken: [] }];
const doc = { tags: ['WorkflowGroups'], security };

const refused = 'WorkflowGroupError' as const;
// Every route: not signed in (401), not allowed in the workflow group's namespace (403, on
// Kubernetes), a request it cannot read (422), the Kubernetes API failing (502), Docker out of
// reach (503).
const refusals = { 401: refused, 403: refused, 422: refused, 502: refused, 503: refused } as const;

const GZIP_BODY = {
  required: true,
  description:
    'A gzip tar archive of the workflow folder. Paths are relative to the folder. Include the ' +
    '`.env` file.',
  content: { 'application/gzip': { schema: { type: 'string', format: 'binary' } } },
} as const;

const registration_schemas = {
  params: WorkflowGroupParams,
  // Optional: Docker needs it (422 without), Kubernetes has the operator's registry instead.
  body: WorkflowGroupRegistrationSchema.optional(),
  response: {
    200: 'RegisteredWorkflows',
    ...refusals,
    404: refused,
    409: refused,
    500: refused,
  },
} as const;

const REGISTRATION_DESCRIPTION =
  'Stores the name of each workflow, by `workflow_id`, with the Redis connection of the ' +
  'workflow group. The connection includes the container name, port and password. It also ' +
  'includes a client certificate when Redis accepts only TLS. `canyonos deploy` calls ' +
  'this route after it creates the Global Controller container and before it starts it. ' +
  'The API does not connect to Redis during this call. The status route and the workflow ' +
  'routes use the connection once the deploy runs.\n\nReturns the workflows with the names ' +
  'the API knows them by. A workflow that is already registered keeps its name. To move a ' +
  'workflow from another workflow group, the caller must also open that group with its key, ' +
  'the deploy key, or because it has no key. Otherwise the API returns 409 ' +
  '`registry.workflow_taken`.\n\nOn Docker, the body is required. A request without a body ' +
  'returns 422 `workflow_groups.registration_required`. Returns 404 if the workflow group ' +
  'has no container or upload. On Kubernetes, the registry of the operator already lists ' +
  'the workflow group. The API ignores the body and returns the workflows it knows for the ' +
  'group.';

/** Bun cuts a request its handler leaves silent for 30 s; a stop, an upload's check or a log
 * read can take longer, each bounded by its own timeout instead. */
function lift_idle_timeout({ server, request }: Pick<Context, 'server' | 'request'>): void {
  server?.timeout(request, 0);
}

const upload_releases = new WeakMap<Request, () => void>();

export const workflowGroupsRoutes = new Elysia({ prefix: PREFIX, name: 'workflow-groups.routes' })
  .model(WORKFLOW_GROUP_MODELS)
  // Every route reads or writes the workflow group's row: 503 `database.unavailable` until the
  // database is ready, after the caller check.
  .use(databasePlugin)
  // After the caller check, which the app mounts first: only an accepted PUT counts.
  .onRequest(({ request, set }) => {
    if (request.method !== 'PUT') return;
    const match = UPLOAD_PATH.exec(new URL(request.url).pathname);
    if (!match) return;
    if (Number(request.headers.get('content-length') ?? 0) > MAX_UPLOAD_BYTES) {
      return early_refusal(
        set,
        payloadTooLarge(
          'workflow_groups.upload_too_large',
          `An upload takes at most ${MAX_UPLOAD_BYTES / (1024 * 1024)} MiB`
        )
      );
    }
    const release = upload_started(decoded_segment(match[1]!));
    upload_releases.set(request, release);
    request.signal.addEventListener('abort', release, { once: true });
  })
  .onAfterResponse(({ request }) => upload_releases.get(request)?.())
  // After the caller check: the workflow groups an accepted caller opens, which the list shows
  // and a registration may move workflows out of.
  .derive(async ({ request }) => ({ opened: await opened_workflow_groups(request) }))
  .get('', ({ opened }) => list_workflow_groups(opened), {
    response: { 200: 'WorkflowGroups', 401: refused, 502: refused, 503: refused },
    detail: {
      ...doc,
      operationId: 'listWorkflowGroups',
      summary: 'List workflow groups',
      description:
        'Returns each workflow group that has an upload or a deploy. A deploy is a Global ' +
        'Controller container on Docker, or a CanyonProject on Kubernetes. Each group shows the ' +
        'name from its last `PUT`. The name is empty before the first `PUT`. On Docker, the ' +
        'deploy key lists every workflow group. Any other key lists the open workflow groups ' +
        'and the groups the key opens.',
    },
  })
  .put(
    '/:workflow_group_id',
    async (context) => {
      lift_idle_timeout(context);
      await check_settings_caller(context.request, context.body.config);
      return put_workflow_group(context.params.workflow_group_id, context.body);
    },
    {
      params: WorkflowGroupParams,
      parse: 'json',
      body: 'WorkflowGroupBody',
      response: { 200: 'Uploaded', ...refusals, 409: refused },
      detail: {
        ...doc,
        operationId: 'putWorkflowGroup',
        summary: 'Upload the workflow group configuration',
        description:
          'Writes `workflow_group.yaml` and its `.env` file to the workspace of the workflow ' +
          'group. Set `env` to null to delete the `.env` file. The API stores `name` as the name ' +
          'of the workflow group.\n\n- `workflows`: the API removes uploaded workflows that this ' +
          'list leaves out.\n- `api_key_hash`: the API stores this hash as the key the endpoint ' +
          'checks. An empty value removes the key.\n\nOn Docker, returns 409 `controller_missing` ' +
          'when the CLI has not created the Global Controller container. On Kubernetes, returns ' +
          '403 when the caller cannot update CanyonProjects in the namespace that `config` names. ' +
          'On Kubernetes, it also returns 409 `reupload_needed` when the request has no ' +
          '`workflows` and the API holds none of the workflows. This happens after the API ' +
          'restarts.',
      },
    }
  )
  .delete(
    '/:workflow_group_id',
    (context) => {
      lift_idle_timeout(context);
      return delete_workflow_group(context.params.workflow_group_id);
    },
    {
      params: WorkflowGroupParams,
      response: { 200: 'Generation', ...refusals, 404: refused, 500: refused, 504: refused },
      detail: {
        ...doc,
        operationId: 'deleteWorkflowGroup',
        summary: 'Delete a workflow group',
        description:
          'Stops the deploy, then deletes the upload. The request waits until the deploy stops. ' +
          'Returns 504 when the deploy does not stop in time. Returns 500 when the stop fails. In ' +
          'both cases the API keeps the upload. The API also stops a deploy that has no upload.',
      },
    }
  )
  .get('/:workflow_group_id', ({ params }) => get_status(params.workflow_group_id), {
    params: WorkflowGroupParams,
    response: { 200: 'WorkflowGroupStatus', ...refusals, 404: refused },
    detail: {
      ...doc,
      operationId: 'getWorkflowGroupStatus',
      summary: 'Get the status of a workflow group',
      description:
        'Returns the name and the last uploaded `workflow_group.yaml` of the workflow group. It ' +
        'also returns the deploy progress, phase and result. While the deploy runs, it returns ' +
        'the endpoint, the agents and any machine errors. When the API cannot read a field, ' +
        'the field is null and `errors` names it.',
    },
  })
  .put(
    '/:workflow_group_id/workflows/:workflow_id',
    (context) => {
      lift_idle_timeout(context);
      const { params, request } = context;
      return put_workflow(params.workflow_group_id, params.workflow_id, request.body);
    },
    {
      params: GroupWorkflowParams,
      // Read by the target: on Kubernetes it is streamed to disk, never held in memory.
      parse: 'none',
      response: {
        200: 'Uploaded',
        ...refusals,
        400: refused,
        404: refused,
        409: refused,
        413: refused,
      },
      detail: {
        ...doc,
        operationId: 'putWorkflow',
        summary: 'Upload a workflow',
        description:
          'Send the workflow folder as a gzip tar archive. The API validates it the same way ' +
          '`canyonos validate` does. It then unpacks the archive into the workspace of the ' +
          'workflow group. Files from the last upload that are missing from this archive are ' +
          'deleted.\n\nReturns 400 for a bad archive, an unsafe path or a validation error. In ' +
          'that case the API keeps the old files. Returns 404 when the uploaded ' +
          '`workflow_group.yaml` has no workflow with this `workflow_id`.',
        requestBody: GZIP_BODY,
      },
    }
  )
  .delete(
    '/:workflow_group_id/workflows/:workflow_id',
    (context) => {
      lift_idle_timeout(context);
      return delete_workflow(context.params.workflow_group_id, context.params.workflow_id);
    },
    {
      params: GroupWorkflowParams,
      response: { 200: 'Generation', ...refusals, 404: refused },
      detail: {
        ...doc,
        operationId: 'deleteWorkflow',
        summary: 'Delete the uploaded files of a workflow',
        description:
          'Deletes the files of the last upload of the workflow from the workspace of the ' +
          'workflow group. Returns 404 if the workflow was never uploaded.',
      },
    }
  )
  .get('/:workflow_group_id/workflows', ({ params }) => list_workflows(params.workflow_group_id), {
    params: WorkflowGroupParams,
    response: { 200: 'Workflows', ...refusals, 404: refused },
    detail: {
      ...doc,
      operationId: 'listWorkflows',
      summary: 'List uploaded workflows',
      description: 'Returns each uploaded workflow of the workflow group, by `workflow_id`.',
    },
  })
  .get(
    '/:workflow_group_id/workflows/:workflow_id/graph',
    ({ params }) => get_workflow_graph(params.workflow_group_id, params.workflow_id),
    {
      params: GroupWorkflowParams,
      response: { 200: 'WorkflowGraph', ...refusals, 404: refused },
      detail: {
        ...doc,
        operationId: 'getWorkflowGraph',
        summary: 'Get the agent graph of a workflow',
        description:
          'Returns the agents of the workflow and the agents each one can call. Each call lists ' +
          'the earlier calls it waits for. The API builds the graph from the code of the last ' +
          'upload. It does not run the code. A request trace shows which calls ran, how often and ' +
          'in what order.\n\nReturns 404 `unknown_workflow` if the workflow was never uploaded. ' +
          'Returns 404 `graph_unavailable` if the API could not read the code, or if the upload ' +
          'happened before the API supported graphs.',
      },
    }
  )
  .get(
    '/:workflow_group_id/logs/controller',
    (context) => {
      lift_idle_timeout(context);
      const { params, query, request } = context;
      return controller_log(params.workflow_group_id, query.tail, query.follow, request.signal);
    },
    {
      params: WorkflowGroupParams,
      query: LogsQuery,
      // Text: the handler answers a stream of the log's lines.
      response: { 200: z.string(), ...refusals, 404: refused },
      detail: {
        ...doc,
        operationId: 'getControllerLog',
        summary: 'Get the controller log',
        description:
          'Returns the last `tail` lines of the deploy log as text. Set `follow=true` to keep ' +
          'streaming new lines until the deploy stops. On Docker, the log comes from the Global ' +
          'Controller container since its last start. On Kubernetes, the log comes from the build ' +
          'pod during the build, then from the Global Controller pod. The response is empty ' +
          'before the deploy starts.',
      },
    }
  )
  .get(
    '/:workflow_group_id/events',
    (context) => {
      lift_idle_timeout(context);
      return request_events(context.params.workflow_group_id, context.request.signal);
    },
    {
      params: WorkflowGroupParams,
      // Text: the handler answers a stream of Server-Sent Events.
      response: { 200: z.string(), ...refusals, 409: refused },
      detail: {
        ...doc,
        operationId: 'getWorkflowGroupEvents',
        summary: 'Stream request events',
        description:
          'Server-Sent Events, one per event the endpoint publishes while the caller listens: ' +
          'today a request waiting for approval, as `{request_id, status: ' +
          '"waiting_for_approval", question}` with `question` shaped like an entry of ' +
          "`GET /status/<request_id>`'s `questions`. Nothing is replayed; read " +
          '`/status` on connecting. 409 while the API knows no Redis of the deploy.',
      },
    }
  )
  .get(
    '/:workflow_group_id/logs/agents/:agent_id',
    (context) => {
      lift_idle_timeout(context);
      const { params, query } = context;
      return agent_logs(params.workflow_group_id, params.agent_id, query.tail);
    },
    {
      params: AgentParams,
      query: TailQuery,
      response: { 200: 'ReplicaLogs', ...refusals, 404: refused, 409: refused },
      detail: {
        ...doc,
        operationId: 'getAgentLogs',
        summary: 'Get the logs of an agent',
        description:
          'Returns the last `tail` lines of each running replica of the agent in `logs`. In ' +
          '`stopped`, returns the stored last lines of up to 5 replicas that stopped in the last ' +
          "24 hours, newest first. They are kept after the replica's container and machine are " +
          "gone, so a crashed replica's last output is there. Set `agent_id` to " +
          'an agent ID for all its replicas, or to a replica ID for one replica. Returns 409 if ' +
          'the deploy is not running. Returns 404 with the list of agents if `agent_id` matches ' +
          'no agent or replica. Returns 503 if the API cannot read Redis.',
      },
    }
  )
  .get(
    '/:workflow_group_id/health',
    (context) => {
      lift_idle_timeout(context);
      return check_health(context.params.workflow_group_id);
    },
    {
      params: WorkflowGroupParams,
      response: { 200: 'Health', ...refusals, 404: refused, 409: refused },
      detail: {
        ...doc,
        operationId: 'getWorkflowGroupHealth',
        summary: 'Check the health of a deploy',
        description:
          'Checks the Global Controller, Redis, the replica count of each agent and the endpoint. ' +
          'Each failed check includes the steps to fix it. Returns 409 if the deploy is not ' +
          'running.',
      },
    }
  )
  .post(
    '/:workflow_group_id/redis-password/rotate',
    ({ params, set }) => {
      set.status = 202;
      return rotate_redis_password(params.workflow_group_id);
    },
    {
      params: WorkflowGroupParams,
      response: { 202: 'RedisPasswordRotation', ...refusals, 404: refused, 409: refused },
      detail: {
        ...doc,
        operationId: 'rotateRedisPassword',
        summary: 'Rotate the Redis password',
        description:
          'Asks for a new password for each user of the Redis of the running deploy, and returns ' +
          'at once. Redis takes each new password beside the old one, the pods (on Docker, the ' +
          'agent replicas, each drained first, and the metrics collectors) move to the new ones ' +
          'a few at a time, then the old ones stop working. Nothing restarts Redis. The ' +
          '`redis_password_rotation` of the status reports how far it got.\n\nReturns 409 ' +
          '`rotation_unsupported` for a workflow group on an external Redis, 409 ' +
          '`rotation_running` while a rotation runs, and 409 `not_running` when the deploy is ' +
          'not running.',
      },
    }
  )
  .get('/:workflow_group_id/finishing', ({ params }) => get_finishing(params.workflow_group_id), {
    params: WorkflowGroupParams,
    response: { 200: 'Finishing', ...refusals, 409: refused },
    detail: {
      ...doc,
      operationId: 'getWorkflowGroupFinishing',
      summary: 'Get whether a workflow group is finishing',
      description:
        'Returns `finishing` true, with `since`, while the workflow group finishes its open ' +
        'requests and takes no new ones. Returns 409 `not_running` when the API reaches no ' +
        'Redis of the workflow group.',
    },
  })
  .put(
    '/:workflow_group_id/finishing',
    ({ params, body }) => set_finishing(params.workflow_group_id, body.finishing),
    {
      params: WorkflowGroupParams,
      body: 'FinishingBody',
      response: { 200: 'Finishing', ...refusals, 409: refused },
      detail: {
        ...doc,
        operationId: 'putWorkflowGroupFinishing',
        summary: 'Start or end finishing a workflow group',
        description:
          'With `finishing` true, the workflow group finishes the requests it has and takes no ' +
          'new ones, while a newer version of its workflows takes them: a call to one of its ' +
          'workflows returns 409 `requests.finishing`, and a webhook event 503 ' +
          '`webhooks.finishing`, so the provider sends it again. Status, questions, answers and ' +
          'logs of its requests keep working. Nothing restarts. With `finishing` false, it takes ' +
          'new calls again. Returns 409 `not_running` when the API reaches no Redis of the ' +
          'workflow group.',
      },
    }
  )
  .put(
    '/:workflow_group_id/registration',
    ({ params, body, opened }) => register_workflows(params.workflow_group_id, body, opened),
    {
      ...registration_schemas,
      detail: {
        ...doc,
        operationId: 'putWorkflowGroupRegistration',
        summary: 'Register workflows with the CanyonOS API',
        description: REGISTRATION_DESCRIPTION,
      },
    }
  )
  // The registration's old path, which the CLI of v0.2.4 and older calls; until v0.2.6.
  .put(
    '/:workflow_group_id/dashboard',
    ({ params, body, opened }) => register_workflows(params.workflow_group_id, body, opened),
    {
      ...registration_schemas,
      detail: {
        ...doc,
        operationId: 'putWorkflowGroupDashboard',
        summary: 'Register workflows with the CanyonOS API (deprecated)',
        description:
          'Deprecated, and removed in v0.2.6: call ' +
          '`PUT /v1/workflow-groups/{workflow_group_id}/registration`, which answers the same.' +
          `\n\n${REGISTRATION_DESCRIPTION}`,
        deprecated: true,
      },
    }
  )
  // What a client reads and sets of one workflow; these take the workflow group's key.
  .use(requestsRoutes)
  .use(metricsRoutes)
  .use(monitoringRoutes)
  .use(promptsRoutes)
  .use(scalingRoutes)
  .use(governanceRoutes)
  .use(budgetRoutes)
  .use(workflowHistoryRoutes)
  // The questions a workflow's calls ask and their answers take the key; its webhooks take
  // none, the provider's signature checked instead.
  .use(runtimeRoutes)
  // Deliberately unauthenticated: the Global Controller that sends telemetry holds no key.
  .use(telemetryRoutes);
