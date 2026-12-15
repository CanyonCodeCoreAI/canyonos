// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { randomBytes } from 'node:crypto';

import type { RedisClient } from 'bun';

import { conflict, serviceUnavailable } from '@core/errors';
import { parse_json } from '@core/json';
import { LOG_DOMAINS, logger } from '@core/logger';

import { BudgetQuestionSchema } from '../budget/budget.types';
import { MAX_COST_PER_REQUEST_KEY } from '../registry/registry.contract';
import { internal_tls } from '../registry/registry.source';
import {
  ANY_REQUEST_WAITING,
  COMPLETED_REQUESTS_KEY,
  ExecuteRefusalSchema,
  future_key,
  FutureOutcomeSchema,
  request_context_key,
  request_futures_key,
  request_result_key,
  request_root_key,
  request_waiting_key,
  ROUTING_ADDRESSES_KEY,
  RUNTIME_AGENT,
  RuntimeAddressesSchema,
  waiting_request_id,
  WaitingQuestionSchema,
} from './runtime.contract';
import { execute, RuntimeCallFailed, write_result } from './runtime.grpc';
import { write_unless_locked } from './runtime.redis';
import { runtime_repo } from './runtime.repo';
import type { FutureOutcome, WaitingQuestion } from './runtime.contract';
import type { RuntimeTarget } from './runtime.grpc';
import type { Question, RequestStatus, WaitingQuestions } from './runtime.types';

// A workflow call as the API makes it: the request and its root call written to the workflow
// group's Redis as core's Future does, then handed to the runtime (Execute), which routes it to
// a replica of its agent; an answer to a question handed back the same way (WriteResult). The
// runtime and the replicas write the outcome; the status reads it.

/** How many waiting questions a workflow's list holds at most, the oldest first. */
const MAX_LISTED_QUESTIONS = 1000;
const SCAN_COUNT = '1000';
/** The `error_name` of a call the runtime never took, as core's SEND_FAILED. */
const SEND_FAILED = 'SendFailed';

const runtime_logger = logger.child({ domain: LOG_DOMAINS.RUNTIME });

const epoch_ns = (): string => (BigInt(Date.now()) * 1_000_000n).toString();

/** A call to one agent method of a workflow, with its keyword arguments and its `_context`. */
export interface WorkflowCall {
  readonly workflow_group_id: string;
  readonly workflow_id: string;
  /** The agent's name in its workflow group: `<workflow>.<agent>`. */
  readonly agent: string;
  readonly method: string;
  readonly args: Record<string, unknown>;
  readonly context: Record<string, unknown>;
}

/** What became of a submitted call: queued, refused by governance, or never taken by the runtime;
 * the request is recorded either way and /status reports it. */
export type Submitted =
  | { readonly outcome: 'queued'; readonly request_id: string }
  | {
      readonly outcome: 'refused' | 'unsent';
      readonly request_id: string;
      readonly error: string;
      readonly error_name: string;
    };

/** Where the workflow group on `redis` runs its runtime, as the routing table has it; 503 while
 * it has none up. */
async function runtime_target(redis: RedisClient, workflow_id: string): Promise<RuntimeTarget> {
  const addresses = RuntimeAddressesSchema.safeParse(
    parse_json(await redis.hget(ROUTING_ADDRESSES_KEY, RUNTIME_AGENT))
  );
  if (!addresses.success) {
    throw serviceUnavailable(
      'runtime.not_running',
      "The workflow group's runtime is not running: it is starting or restarting. Try again shortly."
    );
  }
  return { address: addresses.data[0]!, tls: await internal_tls(workflow_id) };
}

const hset = (redis: RedisClient, key: string, fields: Record<string, string>) =>
  redis.send('HSET', [key, ...Object.entries(fields).flat()]);

/** Marks the call failed as core's Future does when it could not send it, and its request
 * complete, so the Global Controller cleans it up. */
async function record_unsent(
  redis: RedisClient,
  request_id: string,
  future_id: string,
  error: string
): Promise<void> {
  await write_unless_locked(
    redis,
    request_id,
    [
      'HSET',
      future_key(future_id),
      'error',
      error,
      'failed',
      '1',
      'error_name',
      SEND_FAILED,
      'finished_at',
      epoch_ns(),
    ],
    ['SADD', COMPLETED_REQUESTS_KEY, request_id]
  );
}

/** Queues `call` as a new request, with its workflow's default max cost when its `_context`
 * sets none: written to the workflow group's Redis, recorded here, then handed to its runtime,
 * retried while the runtime does not answer. */
export async function submit_call(redis: RedisClient, call: WorkflowCall): Promise<Submitted> {
  const target = await runtime_target(redis, call.workflow_id);
  const request_id = crypto.randomUUID().replaceAll('-', '');
  // 64 bits: the id doubles as the root span's id.
  const future_id = randomBytes(8).toString('hex');
  const created_at = epoch_ns();
  const context = { ...call.context };
  if (!('max_cost' in context)) {
    const max_cost = await redis.hget(MAX_COST_PER_REQUEST_KEY, call.agent.split('.')[0]!);
    if (max_cost !== null) context.max_cost = Number(max_cost);
  }
  if (Object.keys(context).length > 0) {
    await redis.set(request_context_key(request_id), JSON.stringify(context));
  }
  if ('max_cost' in context) {
    await redis.set(`request:${request_id}:max_cost`, String(context.max_cost));
  }
  await hset(redis, future_key(future_id), {
    id: future_id,
    request_id,
    parent: '',
    service: call.agent,
    method: call.method,
    args: JSON.stringify(call.args),
    created_at,
  });
  await redis.sadd(request_futures_key(request_id), future_id);
  // Before Execute, so a question the call asks at once finds its request's root.
  await redis.set(request_root_key(request_id), future_id);
  await runtime_repo.record_request(request_id, {
    workflow_group_id: call.workflow_group_id,
    workflow_id: call.workflow_id,
  });

  let reply: string;
  try {
    reply = await execute(target, {
      future_id,
      request_id,
      parent: '',
      service: call.agent,
      function: call.method,
      args: call.args,
      future_args: [],
      future_refs: [],
      created_at,
    });
  } catch (error) {
    if (!(error instanceof RuntimeCallFailed)) throw error;
    const reason = error.unanswered ? "the workflow group's runtime did not answer" : error.message;
    const message = `Could not send the call to ${call.agent}.${call.method}: ${reason}`;
    runtime_logger.error('Could not send a call to the runtime', {
      request_id,
      address: target.address,
      error,
    });
    await record_unsent(redis, request_id, future_id, message);
    return { outcome: 'unsent', request_id, error: message, error_name: 'runtime.unreachable' };
  }
  const refusal = ExecuteRefusalSchema.safeParse(parse_json(reply));
  if (refusal.success) {
    runtime_logger.info('Governance refused a call', {
      request_id,
      agent: call.agent,
      method: call.method,
      error_name: refusal.data.refused.error_name,
    });
    return { outcome: 'refused', request_id, ...refusal.data.refused };
  }
  runtime_logger.info('Queued a call', { request_id, agent: call.agent, method: call.method });
  return { outcome: 'queued', request_id };
}

const is_live = (question: WaitingQuestion, now_ms: number): boolean =>
  question.expires_at == null || question.expires_at > now_ms;

/** The questions of a waiting list, oldest first, leaving out the entries that are no question
 * and those nobody waits for any more: one past its `expires_at` was given up on. */
function live_questions(raw_entries: readonly string[]): WaitingQuestion[] {
  const now_ms = Date.now();
  return [...raw_entries]
    .reverse()
    .flatMap((raw) => {
      const entry = WaitingQuestionSchema.safeParse(parse_json(raw, { exact: true }));
      return entry.success ? [entry.data] : [];
    })
    .filter((question) => is_live(question, now_ms));
}

function question_view(entry: WaitingQuestion): Question {
  return {
    id: entry.future_id,
    question: entry.question.question ?? null,
    input_schema: entry.question.input_schema ?? null,
    asked_at: entry.asked_at ?? null,
    ...(entry.expires_at != null ? { expires_at: entry.expires_at } : {}),
    ...(entry.agent ? { agent: entry.agent } : {}),
  };
}

const waiting_entries = (redis: RedisClient, request_id: string): Promise<string[]> =>
  redis.send('LRANGE', [request_waiting_key(request_id), '0', '-1']);

/** The root call's outcome: its hash while the request runs, the outcome kept after its cleanup,
 * or its root span here once that expired too; null when there is none. */
async function request_outcome(
  redis: RedisClient | null,
  request_id: string
): Promise<FutureOutcome | null> {
  if (redis) {
    const root_id = await redis.get(request_root_key(request_id));
    for (const key of [...(root_id ? [future_key(root_id)] : []), request_result_key(request_id)]) {
      const record = await redis.hgetall(key);
      if (Object.keys(record).length > 0) return FutureOutcomeSchema.parse(record);
    }
  }
  return runtime_repo.root_span_outcome(request_id);
}

const parsed_result = (result: string): unknown => {
  const value = parse_json(result, { exact: true });
  return value === undefined ? result : value;
};

/** The request's status: `error` or `done` with its outcome once its root call has one, else
 * `input_required` with the questions it waits on (`waiting_for_approval` when the oldest is a
 * budget question), else `pending`; null when nothing of it is left. `redis` is null when the
 * workflow group's Redis cannot be read, as once it stopped. */
export async function request_status(
  redis: RedisClient | null,
  request_id: string
): Promise<RequestStatus | null> {
  const outcome = await request_outcome(redis, request_id);
  if (!outcome) return null;
  if (outcome.failed === '1') return { request_id, status: 'error', error: outcome.error ?? null };
  if (outcome.result) return { request_id, status: 'done', result: parsed_result(outcome.result) };
  const waiting = redis ? live_questions(await waiting_entries(redis, request_id)) : [];
  if (waiting.length === 0) return { request_id, status: 'pending' };
  return {
    request_id,
    status: BudgetQuestionSchema.safeParse(waiting[0]!.question.question).success
      ? 'waiting_for_approval'
      : 'input_required',
    question: waiting[0]!.question,
    questions: waiting.map(question_view),
  };
}

/** Takes one of the request's waiting questions off its list: the one `question_id` names, else
 * the oldest still waited for; its raw entry, or null when no such question waits. Of two
 * answers at once, only one takes it. */
async function take_question(
  redis: RedisClient,
  request_id: string,
  question_id: string | undefined
): Promise<{ raw: string; future_id: string } | null> {
  const key = request_waiting_key(request_id);
  const now_ms = Date.now();
  if (question_id === undefined) {
    for (;;) {
      const raw: string | null = await redis.send('RPOP', [key]);
      if (raw === null) return null;
      const entry = WaitingQuestionSchema.safeParse(parse_json(raw));
      if (entry.success && is_live(entry.data, now_ms)) {
        return { raw, future_id: entry.data.future_id };
      }
    }
  }
  for (const raw of await waiting_entries(redis, request_id)) {
    const entry = WaitingQuestionSchema.safeParse(parse_json(raw));
    if (!entry.success || entry.data.future_id !== question_id || !is_live(entry.data, now_ms)) {
      continue;
    }
    const removed: number = await redis.send('LREM', [key, '1', raw]);
    return removed === 1 ? { raw, future_id: question_id } : null;
  }
  return null;
}

/** Answers one of the request's questions with `answer`: the one `question_id` names, else the
 * oldest. The runtime hands it to the agent that asked. 409 when no such question waits; a
 * question the runtime could not be handed goes back on the list if cleanup has not locked the
 * request, and the answer is 503. */
export async function answer_question(
  redis: RedisClient,
  workflow_id: string,
  request_id: string,
  question_id: string | undefined,
  answer: unknown
): Promise<void> {
  const target = await runtime_target(redis, workflow_id);
  const taken = await take_question(redis, request_id, question_id);
  if (!taken) {
    throw conflict(
      'requests.not_waiting',
      question_id === undefined
        ? `Request ${request_id} is not waiting for input`
        : `Question ${question_id} of request ${request_id} is not waiting for an answer`,
      { retryable: false }
    );
  }
  try {
    await write_result(target, {
      future_id: taken.future_id,
      request_id,
      result: JSON.stringify(answer),
      finished_at: epoch_ns(),
    });
  } catch (error) {
    if (!(error instanceof RuntimeCallFailed)) throw error;
    await write_unless_locked(redis, request_id, [
      'RPUSH',
      request_waiting_key(request_id),
      taken.raw,
    ]);
    throw serviceUnavailable(
      'runtime.unreachable',
      `Could not hand the answer to the workflow group's runtime: ${error.message}`,
      { cause: error }
    );
  }
  runtime_logger.info('Answered a question', { request_id, question_id: taken.future_id });
}

/** Every key ANY_REQUEST_WAITING matches; SCAN may return a key twice. */
async function waiting_keys(redis: RedisClient): Promise<string[]> {
  const keys = new Set<string>();
  let cursor = '0';
  do {
    const [next, batch]: [string, string[]] = await redis.send('SCAN', [
      cursor,
      'MATCH',
      ANY_REQUEST_WAITING,
      'COUNT',
      SCAN_COUNT,
    ]);
    for (const key of batch) keys.add(key);
    cursor = next;
  } while (cursor !== '0');
  return [...keys].sort();
}

/** The questions the requests of workflow `workflow_id` wait on, oldest first, at most
 * MAX_LISTED_QUESTIONS, each with its request's id. */
export async function workflow_questions(
  redis: RedisClient,
  workflow_id: string
): Promise<WaitingQuestions> {
  const keys = await waiting_keys(redis);
  const of_workflow = await runtime_repo.requests_of_workflow(
    workflow_id,
    keys.map(waiting_request_id)
  );
  const questions = [];
  for (const key of keys) {
    const request_id = waiting_request_id(key);
    if (!of_workflow.has(request_id)) continue;
    for (const entry of live_questions(await redis.send('LRANGE', [key, '0', '-1']))) {
      questions.push({ request_id, ...question_view(entry) });
    }
  }
  questions.sort((a, b) => (a.asked_at ?? 0) - (b.asked_at ?? 0));
  return { questions: questions.slice(0, MAX_LISTED_QUESTIONS) };
}
