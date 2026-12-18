// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { z } from 'zod';

// The Redis keys of a workflow call, in one place: what the API writes when it submits one and
// reads to report it, as the workflow group's Local Controllers write and read them too
// (controller/future.py, controller/local_controller.py, local_controller_frontend.py), and the
// routing table the reconciler writes (canyonos_shared/routing.py ROUTING_ADDRESSES_KEY, which
// `bun run copied-values:check` checks this one against).

/** Each agent's routed replica addresses, as a JSON list by agent name. */
export const ROUTING_ADDRESSES_KEY = 'routing_table:addresses';
/** The endpoint's field in ROUTING_ADDRESSES_KEY. A workflow group deployed before calls went
 * straight to its agents still has one, and its calls and answers go through it. */
export const RUNTIME_AGENT = 'endpoint';
/** The requests whose root call finished, for the Global Controller to clean up. */
export const COMPLETED_REQUESTS_KEY = 'request:completed';

/** One call's hash: its id, request, caller, agent, method, arguments, times and outcome. */
export const future_key = (future_id: string): string => `future:${future_id}`;
/** The `_context` the request was submitted with, as JSON. */
export const request_context_key = (request_id: string): string => `request:${request_id}:context`;
/** Every call of the request. */
export const request_futures_key = (request_id: string): string => `request:${request_id}:futures`;
/** The id of the request's root call. */
export const request_root_key = (request_id: string): string => `request:${request_id}:future`;
/** The root call's outcome, kept an hour after the request's calls are cleaned up. A result
 * over 1 MB is left out and `result_omitted` set: the root span then has it. */
export const request_result_key = (request_id: string): string => `request:${request_id}:result`;
/** The Global Controller sets this when it cleans up the request, to stop writes from recreating keys. */
export const request_locked_key = (request_id: string): string => `request:${request_id}:locked`;
/** Every request not finished yet, scored by when it was sent in epoch milliseconds, for the
 * Global Controller to check its time limits (controller/request_deadlines.py). */
export const OPEN_REQUESTS_KEY = 'request:open';
/** The questions the request waits on, newest first, each a JSON WaitingQuestion. */
export const request_waiting_key = (request_id: string): string => `request:${request_id}:waiting`;
/** Every request's waiting list, for SCAN; the request id is the key's second part. */
export const ANY_REQUEST_WAITING = request_waiting_key('*');
/** A webhook delivery already queued, by the webhook's path and the event's id. */
export const webhook_seen_key = (webhook_path: string, event_id: string): string =>
  `webhook:seen:${webhook_path}:${event_id}`;

/** Set while the workflow group finishes its open requests and takes no new ones: when it was
 * set, in epoch milliseconds. A newer version of its workflows takes their new calls meanwhile.
 * The API sets it (PUT /v1/workflow-groups/<id>/finishing); the Global Controller clears it when
 * it applies a deploy (core's endpoint FINISHING_KEY); no agent may write it. */
export const FINISHING_KEY = 'workflow_group:finishing';

/** The request id of a key ANY_REQUEST_WAITING matched. */
export const waiting_request_id = (key: string): string => key.split(':')[1] ?? '';

/** How full the workflow group's Redis is, as its Global Controller writes it every poll
 * (core's controller/utils/redis_memory.py MEMORY_KEY): `used` and `max` in bytes, `ratio`
 * (none when Redis has no limit), `observed_at` in epoch seconds, `poll_interval` in seconds,
 * and `refused_calls`, which the API adds to. */
export const REDIS_MEMORY_KEY = 'redis:memory';

export const RedisMemorySchema = z.object({
  ratio: z.coerce.number().optional(),
  observed_at: z.coerce.number().optional(),
  poll_interval: z.coerce.number().optional(),
});

/** The fields of a future's hash the status reads. `result_dropped` is set when the Global
 * Controller removed a cleaned-up request's result to free memory in Redis. */
export const FutureOutcomeSchema = z.object({
  failed: z.string().optional(),
  error: z.string().optional(),
  result: z.string().optional(),
  result_dropped: z.string().optional(),
  result_omitted: z.string().optional(),
});

/** A question an agent asked a person, as its Local Controller lists it: the asking call's id,
 * what it asks and the answer it takes, when it was asked and until when it is waited for, in
 * epoch milliseconds, the agent that asked when known, and the address of the replica that
 * asked, where its answer goes. A question listed by an endpoint names no address. */
export const WaitingQuestionSchema = z.object({
  future_id: z.string().min(1),
  /** What `ask_human` asks, as its agent put it: `question` is its text, or what a review gate
   * shows the reviewer (`{kind: "review", agent, method, arguments, reviewers}`). */
  question: z.object({ question: z.unknown(), input_schema: z.unknown() }).passthrough(),
  asked_at: z.number().nullish(),
  expires_at: z.number().nullish(),
  agent: z.string().nullish(),
  address: z.string().min(1).nullish(),
});

/** The runtime's answer to Execute when governance refuses the call. */
export const ExecuteRefusalSchema = z.object({
  refused: z.object({ error_name: z.string(), error: z.string() }),
});

export const RuntimeAddressesSchema = z.array(z.string().min(1)).min(1);

export type FutureOutcome = z.infer<typeof FutureOutcomeSchema>;
export type WaitingQuestion = z.infer<typeof WaitingQuestionSchema>;
