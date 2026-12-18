// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { z } from 'zod';
import type { RedisClient } from 'bun';

import {
  AppError,
  badRequest,
  conflict,
  notFound,
  payloadTooLarge,
  serviceUnavailable,
} from '@core/errors';
import { is_exact_integer, parse_json_exact } from '@core/json';
import { LOG_DOMAINS, logger } from '@core/logger';

import { call_refusal } from '../auth/auth.plugin';
import { with_redis } from '../registry/registry.source';
import { workflows_repo } from '../workflows/workflows.repo';
import { workflow_not_found } from '../workflows/workflows.service';
import { FINISHING_KEY, webhook_seen_key } from './runtime.contract';
import { read_endpoint, webhook_path, webhook_url } from './runtime.endpoint';
import { runtime_repo } from './runtime.repo';
import {
  answer_question,
  request_status,
  submit_call,
  workflow_questions,
} from './runtime.requests';
import { WEBHOOK_PROVIDERS } from './runtime.webhook-providers';
import type { EndpointRouteRecord, EndpointWebhookRecord } from '../registry/registry.contract';
import type { Submitted } from './runtime.requests';
import type { RequestStatus, WaitingQuestions } from './runtime.types';
import type { WebhookReply, WebhookRequest } from './runtime.webhook-providers';

// The workflow call routes: a call to a workflow's route, its status, the answers to the
// questions it asks, and the webhooks that start one.

/** How long a delivered event's id is remembered, so a resent copy is not queued again. */
const SEEN_SECONDS = 7 * 24 * 60 * 60;
/** GitHub's payload cap, the largest of any supported provider. */
const MAX_WEBHOOK_BODY_BYTES = 25 * 1024 * 1024;

const runtime_logger = logger.child({ domain: LOG_DOMAINS.RUNTIME });

const request_not_found = () => notFound('requests.not_found', 'Request not found');

/** Whether the workflow group whose Redis `redis` is finishes its open requests and takes no new
 * ones (FINISHING_KEY). */
async function is_finishing(redis: RedisClient): Promise<boolean> {
  return (await redis.get(FINISHING_KEY)) !== null;
}

const finishing_refusal = (workflow_id: string) =>
  conflict(
    'requests.finishing',
    `Workflow ${workflow_id} is finishing its open requests and takes no new ones. ` +
      'Send the call to its newer version.'
  );

/** The workflow group of workflow `workflow_id`; 404 for a workflow this API does not know. */
async function group_of_workflow(workflow_id: string): Promise<string> {
  const workflow_group_id = z.string().uuid().safeParse(workflow_id).success
    ? await workflows_repo.workflow_group_id(workflow_id.toLowerCase())
    : null;
  if (!workflow_group_id) throw workflow_not_found(workflow_id);
  return workflow_group_id;
}

async function require_call_key(request: Request, workflow_group_id: string): Promise<void> {
  const refusal = await call_refusal(request, workflow_group_id);
  if (refusal) throw refusal;
}

const is_object = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === 'object' && !Array.isArray(value) && !is_exact_integer(value);

/** A body that is a JSON object, an empty one when there is none. */
function object_body(text: string): Record<string, unknown> {
  if (text === '') return {};
  let body: unknown;
  try {
    body = parse_json_exact(text);
  } catch {
    throw badRequest('requests.invalid_json', 'Invalid JSON in request body');
  }
  if (!is_object(body)) {
    throw badRequest('requests.invalid_body', 'Request body must be a JSON object');
  }
  return body;
}

/** A call's body: the method's keyword arguments, with its reserved `_context` taken out. */
function call_body(text: string): {
  args: Record<string, unknown>;
  context: Record<string, unknown>;
} {
  const { _context: context = {}, ...args } = object_body(text);
  if (!is_object(context)) {
    throw badRequest('requests.invalid_context', '_context must be a JSON object');
  }
  if ('max_cost' in context && !(typeof context.max_cost === 'number' && context.max_cost > 0)) {
    throw badRequest('requests.invalid_context', '_context.max_cost must be a positive number');
  }
  return { args, context };
}

const route_name = ({ agent, method }: EndpointRouteRecord) => `agent=${agent}&method=${method}`;

/** The route `query` names of the routes workflow `workflow_id` serves, its first one without
 * one; 404 when it serves none, or none of that agent and method. */
function chosen_route(
  routes: readonly EndpointRouteRecord[],
  workflow_id: string,
  query: { agent?: string; method?: string }
): EndpointRouteRecord {
  const served = routes.filter((route) => route.workflow_id === workflow_id);
  if (served.length === 0) {
    throw notFound(
      'requests.no_route',
      `Workflow ${workflow_id} serves no route: it is not running, or still starting`
    );
  }
  const route = served.find(
    ({ agent, method }) =>
      (query.agent === undefined || agent === query.agent) &&
      (query.method === undefined || method === query.method)
  );
  if (!route) {
    throw notFound(
      'requests.no_route',
      `Workflow ${workflow_id} serves no such route; it serves ${served.map(route_name).join(', ')}`
    );
  }
  return route;
}

/** Calls a route of workflow `workflow_id`, with the key of its workflow group checked before
 * the body is read: 404 for a workflow or route this API does not serve, 400 for a body that is
 * no JSON object or lacks one of the method's declared arguments. */
export async function call_workflow(
  request: Request,
  workflow_id: string,
  query: { agent?: string; method?: string }
): Promise<Submitted> {
  const workflow_group_id = await group_of_workflow(workflow_id);
  await require_call_key(request, workflow_group_id);
  const { args, context } = call_body(await request.text());
  const id = workflow_id.toLowerCase();
  return with_redis(id, async (redis) => {
    if (await is_finishing(redis)) throw finishing_refusal(id);
    const read = await read_endpoint(redis);
    const route = chosen_route(read.published ? read.record.routes : [], id, query);
    const missing = route.arguments.filter((name) => !(name in args));
    if (missing.length > 0) {
      throw badRequest(
        'requests.missing_arguments',
        `Missing argument(s) ${missing.join(', ')}; POST /${id} takes ${route.arguments.join(', ')}`
      );
    }
    return submit_call(redis, {
      workflow_group_id,
      workflow_id: id,
      agent: `${route.workflow}.${route.agent}`,
      method: route.method,
      args,
      context,
    });
  });
}

/** The status of request `request_id`, with the key of its workflow's group checked first; from
 * this API's own record of its root span once the group's Redis holds nothing of it or cannot
 * be read. 404 for a request this API never submitted, or of which nothing is left. */
export async function status_of(request: Request, request_id: string): Promise<RequestStatus> {
  const found = await runtime_repo.find_request(request_id);
  if (!found) throw request_not_found();
  await require_call_key(request, found.workflow_group_id);
  let status: RequestStatus | null;
  try {
    status = await with_redis(found.workflow_id, (redis) => request_status(redis, request_id));
  } catch (error) {
    if (!(error instanceof AppError)) throw error;
    runtime_logger.debug("Reading a request's status without its workflow group's Redis", {
      request_id,
      error,
    });
    status = await request_status(null, request_id);
  }
  if (!status) throw request_not_found();
  return status;
}

/** Answers a question of request `request_id` of workflow `workflow_id` with the JSON object
 * `body` sends; 404 when the workflow made no such request. */
export async function answer(
  workflow_id: string,
  request_id: string,
  question_id: string | undefined,
  body: string
): Promise<{ request_id: string }> {
  const id = workflow_id.toLowerCase();
  const found = await runtime_repo.find_request(request_id);
  if (found?.workflow_id !== id) throw request_not_found();
  const reply = object_body(body);
  await with_redis(id, (redis) => answer_question(redis, id, request_id, question_id, reply));
  return { request_id };
}

export function questions_of(workflow_id: string): Promise<WaitingQuestions> {
  const id = workflow_id.toLowerCase();
  return with_redis(id, (redis) => workflow_questions(redis, id));
}

/** What a webhook delivery got: the provider's own reply, a delivery taken without a call, or
 * the call it submitted. */
export type WebhookAnswer =
  | { readonly kind: 'reply'; readonly reply: WebhookReply }
  | { readonly kind: 'skipped'; readonly status: 'ignored' | 'already received'; event?: string }
  | { readonly kind: 'submitted'; readonly submitted: Submitted };

/** The body, refused 413 past MAX_WEBHOOK_BODY_BYTES, also when sent without a length. */
async function capped_body(request: Request): Promise<Uint8Array> {
  const too_large = () =>
    payloadTooLarge(
      'webhooks.body_too_large',
      `Body over the ${MAX_WEBHOOK_BODY_BYTES} byte webhook limit`
    );
  if (Number(request.headers.get('content-length') ?? 0) > MAX_WEBHOOK_BODY_BYTES) {
    throw too_large();
  }
  const chunks: Uint8Array[] = [];
  let size = 0;
  const reader = request.body?.getReader();
  if (!reader) return new Uint8Array(0);
  for (let read = await reader.read(); !read.done; read = await reader.read()) {
    size += read.value.byteLength;
    if (size > MAX_WEBHOOK_BODY_BYTES) {
      await reader.cancel();
      throw too_large();
    }
    chunks.push(read.value);
  }
  return Buffer.concat(chunks);
}

/** What `read` gives, or null when it throws: a field the delivery lacks. */
function read_or_null<T>(read: () => T): T | null {
  try {
    return read();
  } catch {
    return null;
  }
}

/** What `read` gives; 400 when it throws: a field the delivery lacks. */
function readable<T>(read: () => T): T {
  try {
    return read();
  } catch (error) {
    throw badRequest(
      'webhooks.unreadable_event',
      `Unreadable webhook event: ${error instanceof Error ? error.message : String(error)}`
    );
  }
}

/** Takes one delivery of a webhook of workflow `workflow_id`, which the route checked is the
 * workflow group's: 404 for none, 401 for a bad signature,
 * the provider's setup challenge, 400 for an unreadable event, an event type the webhook does
 * not take or a repeated event skipped, else a call to the webhook's agent method with
 * `{"event": {provider, type, id, data}}`. An event whose call was not queued is forgotten, so
 * the provider's retry is taken. */
export async function receive_webhook(
  request: Request,
  params: { workflow_group_id: string; workflow_id: string; provider: string }
): Promise<WebhookAnswer> {
  const workflow_group_id = params.workflow_group_id.toLowerCase();
  const workflow_id = params.workflow_id.toLowerCase();
  const no_webhook = notFound(
    'webhooks.not_found',
    `Workflow ${workflow_id} has no ${params.provider} webhook`
  );
  const body = await capped_body(request);
  return with_redis(workflow_id, async (redis) => {
    const read = await read_endpoint(redis);
    const webhook = read.published
      ? read.record.webhooks.find(
          (entry): entry is EndpointWebhookRecord & { workflow_id: string } =>
            entry.workflow_id === workflow_id && entry.provider === params.provider
        )
      : undefined;
    const provider = webhook ? WEBHOOK_PROVIDERS[webhook.provider] : undefined;
    if (!webhook || !provider) throw no_webhook;
    const delivery: WebhookRequest = {
      headers: Object.fromEntries(request.headers),
      body,
      url: webhook.url || webhook_url(workflow_group_id, webhook),
    };
    if (!read_or_null(() => provider.verify(delivery, webhook.secret))) {
      throw new AppError(401, 'webhooks.invalid_signature', 'Invalid webhook signature');
    }
    // A challenge starts no request, so it is answered even while the workflow group finishes.
    const reply = readable(() => provider.challenge(delivery));
    if (reply) return { kind: 'reply', reply };
    // 503: a provider that retries sends the event again, by then perhaps to the newer version.
    if (await is_finishing(redis)) {
      throw serviceUnavailable(
        'webhooks.finishing',
        `Workflow ${workflow_id} is finishing its open requests and takes no new events. Retry.`
      );
    }
    const event = readable(() => ({
      id: provider.event_id(delivery),
      type: provider.event_type(delivery),
      data: parse_json_exact(new TextDecoder().decode(body)),
    }));
    if (webhook.events?.length && !webhook.events.includes(event.type)) {
      return { kind: 'skipped', status: 'ignored', event: event.type };
    }
    const seen_key = webhook_seen_key(
      webhook_path(workflow_group_id, workflow_id, webhook.provider),
      event.id
    );
    const first = await redis.send('SET', [seen_key, '1', 'NX', 'EX', String(SEEN_SECONDS)]);
    if (first === null) return { kind: 'skipped', status: 'already received' };
    let submitted: Submitted;
    try {
      submitted = await submit_call(redis, {
        workflow_group_id,
        workflow_id,
        agent: `${webhook.workflow}.${webhook.agent}`,
        method: webhook.method,
        args: {
          event: { provider: webhook.provider, type: event.type, id: event.id, data: event.data },
        },
        context: {},
      });
    } catch (error) {
      await redis.del(seen_key);
      throw error;
    }
    if (submitted.outcome !== 'queued') {
      await redis.del(seen_key);
      return { kind: 'submitted', submitted };
    }
    const accepted = provider.accepted?.(delivery);
    return accepted ? { kind: 'reply', reply: accepted } : { kind: 'submitted', submitted };
  });
}
