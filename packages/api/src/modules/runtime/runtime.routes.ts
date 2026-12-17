// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { Elysia } from 'elysia';
import type { Context } from 'elysia';

import { databasePlugin, require_database } from '@api/db/database';
import { known_app_error } from '@core/errors';

import { resolve_group_workflow_access } from '../workflows/workflows.access';
import { GroupWorkflowParams } from '../workflows/workflows.types';
import { answer, call_workflow, questions_of, receive_webhook, status_of } from './runtime.service';
import {
  AnswerParams,
  AnswerQuery,
  CallErrorSchema,
  CallParams,
  CallQuery,
  RequestAcceptedSchema,
  RequestStatusSchema,
  StatusParams,
  WaitingQuestionsSchema,
  WebhookParams,
  WebhookSkippedSchema,
} from './runtime.types';
import type { Submitted } from './runtime.requests';
import type { WebhookAnswer } from './runtime.service';
import type { WebhookReply } from './runtime.webhook-providers';

const doc = { tags: ['Requests'], security: [{ bearerAuth: [] }] };

const call_errors = {
  400: CallErrorSchema,
  401: CallErrorSchema,
  403: CallErrorSchema,
  404: CallErrorSchema,
  409: CallErrorSchema,
  502: CallErrorSchema,
  503: CallErrorSchema,
} as const;

type CallErrorStatus = keyof typeof call_errors;
type Answering = Pick<Context, 'set'>;

/** The answer to a call the API submitted: 202 queued, 403 refused by governance, 413 refused
 * for its input size, 503 never taken by the runtime. */
function submitted_answer(set: Answering['set'], submitted: Submitted) {
  if (submitted.outcome === 'queued') {
    set.status = 202;
    return { request_id: submitted.request_id };
  }
  const { request_id, error, error_name } = submitted;
  set.status = { refused: 403, too_large: 413, unsent: 503 }[submitted.outcome];
  return { request_id, error, error_name };
}

/** A refusal of the call routes in the shape the workflow group's endpoint answered with,
 * `{error: <message>, error_name: <code>}`; an error the API does not know is thrown on. */
function call_error(set: Answering['set'], error: unknown) {
  const known = known_app_error(error);
  if (!known || !(known.status in call_errors)) throw error;
  set.status = known.status as CallErrorStatus;
  if (known.status === 401) set.headers['www-authenticate'] = 'Bearer';
  return { error: known.message, error_name: known.code };
}

function provider_reply({ status, body = '', content_type = 'text/plain' }: WebhookReply) {
  return new Response(status === 204 ? null : body, {
    status,
    headers: { 'content-type': content_type },
  });
}

/** A webhook delivery's answer: the provider's own reply when it needs one. */
function webhook_answer(answer: WebhookAnswer): Response {
  switch (answer.kind) {
    case 'reply':
      return provider_reply(answer.reply);
    case 'skipped': {
      const { status, event } = answer;
      return Response.json(event === undefined ? { status } : { status, event });
    }
    case 'submitted': {
      const set: Answering['set'] = { headers: {} };
      const body = submitted_answer(set, answer.submitted);
      return Response.json(body, { status: Number(set.status) });
    }
  }
}

/** Calls a workflow and reports the call, at the API's root: `POST /<workflow_id>` and
 * `GET /status/<request_id>`, as the workflow group's own endpoint served them. Each takes the
 * key of the workflow group, checked before the body is read. */
export const workflowCallRoutes = new Elysia({ name: 'runtime.call-routes' })
  .post(
    '/:workflow_id',
    async ({ request, params, query, set }) => {
      try {
        require_database();
        return submitted_answer(set, await call_workflow(request, params.workflow_id, query));
      } catch (error) {
        return call_error(set, error);
      }
    },
    {
      params: CallParams,
      query: CallQuery,
      parse: 'none',
      response: { 202: RequestAcceptedSchema, 413: CallErrorSchema, ...call_errors },
      detail: {
        ...doc,
        operationId: 'callWorkflow',
        summary: 'Call a workflow',
        description:
          "Queues a call to the workflow's route with the body's keyword arguments, a JSON " +
          'object, and its optional `_context` object, and answers 202 with its request id. A ' +
          'workflow with several routes takes `?agent=<agent>&method=<method>`; without them, ' +
          "its first. Takes its workflow group's key. 400 for a body that is no JSON object, " +
          "or lacks one of the method's arguments; 404 for a workflow or route this API does " +
          'not serve; 403 with the request id when governance refuses the call; 413 with the ' +
          "request id for an input over the workflow's max input size, 20 MB unless its " +
          'policy.yaml sets `limits.max_input_mb`; 502 ' +
          "`registry.controller_unreachable` when the workflow group's Redis cannot be " +
          "reached; 503 when the workflow group's runtime is not running or did not take the " +
          'call. An error is ' +
          '`{error: <message>, error_name: <code>}`.',
        requestBody: {
          content: {
            'application/json': { schema: { type: 'object', additionalProperties: true } },
          },
        },
      },
    }
  )
  .get(
    '/status/:request_id',
    async ({ request, params, set }) => {
      try {
        require_database();
        return await status_of(request, params.request_id);
      } catch (error) {
        return call_error(set, error);
      }
    },
    {
      params: StatusParams,
      response: { 200: RequestStatusSchema, ...call_errors },
      detail: {
        ...doc,
        operationId: 'getRequestStatus',
        summary: 'Get the status of a workflow call',
        description:
          '`pending`, `input_required` with the questions it waits on (`waiting_for_approval` ' +
          'when the oldest asks to go past a max cost or a spend cap), `done` with its result ' +
          "or `error` with its error. Takes the key of its workflow's group. 404 " +
          '`{error: "Request not found"}` for a request this API did not submit, or of which ' +
          'nothing is left.',
      },
    }
  );

/** The questions a workflow's calls ask, their answers, and its webhooks, under its workflow
 * group. Prefix-less: composed into workflow-groups.routes. The answers and questions take the
 * workflow group's key (DASHBOARD_PATH); a webhook takes none, its provider's signature checked
 * instead (WEBHOOK_PATH). */
export const runtimeRoutes = new Elysia({ name: 'runtime.routes' })
  .use(databasePlugin)
  .resolve(resolve_group_workflow_access)
  .post(
    '/:workflow_group_id/workflows/:workflow_id/requests/:request_id/answers',
    async ({ request, params, query, set }) => {
      const answered = await answer(
        params.workflow_id,
        params.request_id,
        query.question,
        await request.text()
      );
      set.status = 202;
      return answered;
    },
    {
      params: AnswerParams,
      query: AnswerQuery,
      parse: 'none',
      response: { 202: RequestAcceptedSchema },
      detail: {
        ...doc,
        operationId: 'answerQuestion',
        summary: 'Answer a question a workflow call waits on',
        description:
          "The body, a JSON object, answers the request's question `?question=<id>` names, or " +
          'its oldest one; the agent that asked gets it. 409 `requests.not_waiting` when no ' +
          "such question waits; 503 when the workflow group's runtime did not take it.",
        requestBody: {
          content: {
            'application/json': { schema: { type: 'object', additionalProperties: true } },
          },
        },
      },
    }
  )
  .get(
    '/:workflow_group_id/workflows/:workflow_id/questions',
    ({ params }) => questions_of(params.workflow_id),
    {
      params: GroupWorkflowParams,
      response: { 200: WaitingQuestionsSchema },
      detail: {
        ...doc,
        operationId: 'listQuestions',
        summary: 'List waiting questions',
        description:
          "Returns the questions the workflow's calls wait on, oldest first, at most 1000. " +
          'Each question includes its request id and its own id.',
      },
    }
  )
  .post(
    '/:workflow_group_id/workflows/:workflow_id/webhooks/:provider',
    async ({ request, params }) => webhook_answer(await receive_webhook(request, params)),
    {
      params: WebhookParams,
      parse: 'none',
      response: {
        200: WebhookSkippedSchema,
        202: RequestAcceptedSchema,
        403: CallErrorSchema,
        503: CallErrorSchema,
      },
      detail: {
        tags: ['Requests'],
        operationId: 'receiveWebhook',
        summary: 'Receive a webhook event',
        description:
          "Takes no key: the provider's signature is checked with the webhook's secret, 401 " +
          'when it does not match. Answers a setup challenge, skips (200) an event type the ' +
          'webhook does not take and an event already queued, and queues a call to its agent ' +
          'method with `{"event": {provider, type, id, data}}` (202). 400 for an unreadable ' +
          'event, 404 for a webhook the workflow does not serve, 413 past 25 MiB or past the ' +
          "workflow's max input size.",
      },
    }
  );
