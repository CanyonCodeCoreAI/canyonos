// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { randomBytes } from 'node:crypto';

import type { RedisClient } from 'bun';

import { conflict, serviceUnavailable } from '@core/errors';
import { parse_json } from '@core/json';
import { LOG_DOMAINS, logger } from '@core/logger';

import { BudgetQuestionSchema } from '../budget/budget.types';
import { MAX_COST_PER_REQUEST_KEY, MAX_INPUT_BYTES_KEY } from '../registry/registry.contract';
import { internal_tls } from '../registry/registry.source';
import {
  ANY_REQUEST_WAITING,
  COMPLETED_REQUESTS_KEY,
  ExecuteRefusalSchema,
  future_key,
  FutureOutcomeSchema,
  OPEN_REQUESTS_KEY,
  REDIS_MEMORY_KEY,
  RedisMemorySchema,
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
// group's Redis as core's Future does, then handed to a replica of its agent (Execute), which runs
// it; an answer to a question handed to the replica that asked it (WriteResult). The replicas
// write the outcome to this Redis; the status reads it. A workflow group deployed before calls
// went straight to its agents routes both through its endpoint instead.

/** How many waiting questions a workflow's list holds at most, the oldest first. */
const MAX_LISTED_QUESTIONS = 1000;
const SCAN_COUNT = '1000';
/** The `error_name` of a call the runtime never took: canyonos_shared/failure_codes.py's
 * SEND_FAILED, which `bun run copied-values:check` checks it against. */
const SEND_FAILED = 'SendFailed';
/** The `error_name` of a call refused for its input size: canyonos_shared/failure_codes.py's
 * INPUT_TOO_LARGE, which `bun run copied-values:check` checks it against. */
const INPUT_TOO_LARGE = 'InputTooLarge';
/** A workflow's largest input when its policy.yaml sets none, as core's
 * DEFAULT_MAX_INPUT_BYTES. */
const DEFAULT_MAX_INPUT_BYTES = 20 * 1024 * 1024;
/** How long a key a request writes lives at most, as core's REQUEST_KEY_TTL_SECONDS. Cleanup
 * deletes the keys long before. */
const REQUEST_KEY_TTL_SECONDS = 24 * 60 * 60;

/** New calls are refused from this share of Redis's memory limit (core's
 * controller/utils/redis_memory.py REFUSE_RATIO). */
const REFUSE_RATIO = 0.85;
/** A memory reading older than this many of its Global Controller's polls is ignored, so a
 * Global Controller that stopped never blocks calls. */
const STALE_POLLS = 3;
const DEFAULT_POLL_SECONDS = 5;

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

/** What became of a submitted call: queued, refused by governance, refused for an input over its
 * workflow's limit, or never taken by the runtime; the request is recorded either way and /status
 * reports it. */
export type Submitted =
  | { readonly outcome: 'queued'; readonly request_id: string }
  | {
      readonly outcome: 'refused' | 'too_large' | 'unsent';
      readonly request_id: string;
      readonly error: string;
      readonly error_name: string;
    };

/** The routed addresses of `agent` in the routing table on `redis`, or null when it has none. */
async function routed(redis: RedisClient, agent: string): Promise<string[] | null> {
  const addresses = RuntimeAddressesSchema.safeParse(
    parse_json(await redis.hget(ROUTING_ADDRESSES_KEY, agent))
  );
  return addresses.success ? addresses.data : null;
}

/** The endpoint of a workflow group deployed before calls went straight to its agents, while
 * the routing table on `redis` lists one; else null. */
async function endpoint_target(
  redis: RedisClient,
  workflow_id: string
): Promise<RuntimeTarget | null> {
  const addresses = await routed(redis, RUNTIME_AGENT);
  return addresses ? { address: addresses[0]!, tls: await internal_tls(workflow_id) } : null;
}

/** Where a call to `agent` goes: each of its replicas, in random order, so calls spread across
 * them, or the workflow group's endpoint while it has one. 503 while neither is up. */
async function call_targets(
  redis: RedisClient,
  workflow_id: string,
  agent: string
): Promise<RuntimeTarget[]> {
  const endpoint = await endpoint_target(redis, workflow_id);
  if (endpoint) return [endpoint];
  const addresses = await routed(redis, agent);
  if (!addresses) {
    throw serviceUnavailable(
      'runtime.not_running',
      `No replica of ${agent} is running: it is stopped, starting or restarting. Try again shortly.`
    );
  }
  const tls = await internal_tls(workflow_id);
  const shuffled = [...addresses];
  for (let i = shuffled.length - 1; i > 0; i -= 1) {
    const j = Math.floor(Math.random() * (i + 1));
    [shuffled[i], shuffled[j]] = [shuffled[j]!, shuffled[i]!];
  }
  return shuffled.map((address) => ({ address, tls }));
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

/** 503 when the workflow group's Redis is at REFUSE_RATIO of its memory limit or more, as its
 * Global Controller last read it, and that reading is fresh. The refusal is logged and counted
 * in REDIS_MEMORY_KEY's `refused_calls`. */
async function refuse_when_redis_is_full(redis: RedisClient, call: WorkflowCall): Promise<void> {
  const memory = RedisMemorySchema.safeParse(await redis.hgetall(REDIS_MEMORY_KEY));
  if (!memory.success) return;
  const { ratio, observed_at, poll_interval } = memory.data;
  if (ratio === undefined || observed_at === undefined || ratio < REFUSE_RATIO) return;
  const stale_seconds = STALE_POLLS * Math.max(poll_interval ?? 0, DEFAULT_POLL_SECONDS);
  if (Date.now() / 1000 - observed_at > stale_seconds) return;
  const percent = Math.round(ratio * 100);
  runtime_logger.warn("Refused a new call: the workflow group's Redis is nearly full", {
    workflow_id: call.workflow_id,
    agent: call.agent,
    method: call.method,
    redis_memory_percent: percent,
  });
  try {
    await redis.send('HINCRBY', [REDIS_MEMORY_KEY, 'refused_calls', '1']);
  } catch (error) {
    runtime_logger.warn('Could not count a refused call', { error });
  }
  throw serviceUnavailable(
    'runtime.redis_full',
    `Redis is ${percent}% full. New calls are refused. Try again in a few minutes.`
  );
}

/** A size as a person reads it, to a tenth of its unit, as core's governance.size_text. With a
 * limit `rounded` by Math.floor, a size over it always reads larger. */
const size_text = (size_bytes: number, rounded = Math.ceil): string => {
  if (size_bytes < 1024) return `${size_bytes} B`;
  const [unit, unit_bytes] = size_bytes < 1024 ** 2 ? ['KB', 1024] : ['MB', 1024 ** 2];
  return `${rounded((size_bytes * 10) / unit_bytes) / 10} ${unit}`;
};

/** Gives each of the request's keys the expiry core's write_unless_locked gives the keys it
 * writes, so none lives forever. Sent together, so the client pipelines them in one round trip. */
async function expire_request_keys(redis: RedisClient, keys: readonly string[]): Promise<void> {
  await Promise.all(keys.map((key) => redis.expire(key, REQUEST_KEY_TTL_SECONDS)));
}

/** SET with the request keys' expiry in the same command, so the key never lives without one. */
const set_request_key = (redis: RedisClient, key: string, value: string) =>
  redis.send('SET', [key, value, 'EX', String(REQUEST_KEY_TTL_SECONDS)]);

/** Records `call` as a request refused for its input of `size_bytes`, over `limit_bytes`: its
 * root call failed, with its agent, method, time, size and reason but not the input, so /status
 * and the dashboard show it. */
async function refuse_input(
  redis: RedisClient,
  call: WorkflowCall,
  request_id: string,
  future_id: string,
  size_bytes: number,
  limit_bytes: number
): Promise<Submitted> {
  const workflow = call.agent.split('.')[0]!;
  const reason =
    `The input is ${size_text(size_bytes)}. ` +
    `Workflow ${workflow} accepts at most ${size_text(limit_bytes, Math.floor)}.`;
  const now = epoch_ns();
  await hset(redis, future_key(future_id), {
    id: future_id,
    request_id,
    parent: '',
    service: call.agent,
    method: call.method,
    created_at: now,
    finished_at: now,
    input_bytes: String(size_bytes),
    failed: '1',
    error: reason,
    error_name: INPUT_TOO_LARGE,
  });
  await redis.sadd(request_futures_key(request_id), future_id);
  await set_request_key(redis, request_root_key(request_id), future_id);
  await expire_request_keys(redis, [future_key(future_id), request_futures_key(request_id)]);
  await runtime_repo.record_request(request_id, {
    workflow_group_id: call.workflow_group_id,
    workflow_id: call.workflow_id,
  });
  await redis.sadd(COMPLETED_REQUESTS_KEY, request_id);
  runtime_logger.warn('Refused a call over its input limit', {
    request_id,
    agent: call.agent,
    method: call.method,
    input_bytes: size_bytes,
    max_input_bytes: limit_bytes,
  });
  return { outcome: 'too_large', request_id, error: reason, error_name: INPUT_TOO_LARGE };
}

/** Queues `call` as a new request, with its workflow's default max cost when its `_context`
 * sets none: written to the workflow group's Redis, recorded here, then handed to a replica of
 * its agent, retried while none answers. 503, with nothing written, while no replica is up or
 * the group's Redis is nearly full (refuse_when_redis_is_full). */
export async function submit_call(redis: RedisClient, call: WorkflowCall): Promise<Submitted> {
  const targets = await call_targets(redis, call.workflow_id, call.agent);
  await refuse_when_redis_is_full(redis, call);
  const request_id = crypto.randomUUID().replaceAll('-', '');
  // 64 bits: the id doubles as the root span's id.
  const future_id = randomBytes(8).toString('hex');
  const created_at = epoch_ns();
  const workflow = call.agent.split('.')[0]!;
  const size_bytes = Buffer.byteLength(JSON.stringify({ ...call.args, _context: call.context }));
  const limit = Number(
    (await redis.hget(MAX_INPUT_BYTES_KEY, workflow)) ?? DEFAULT_MAX_INPUT_BYTES
  );
  if (size_bytes > limit) {
    return refuse_input(redis, call, request_id, future_id, size_bytes, limit);
  }
  const context = { ...call.context };
  if (!('max_cost' in context)) {
    const max_cost = await redis.hget(MAX_COST_PER_REQUEST_KEY, workflow);
    if (max_cost !== null) context.max_cost = Number(max_cost);
  }
  if (Object.keys(context).length > 0) {
    await set_request_key(redis, request_context_key(request_id), JSON.stringify(context));
  }
  if ('max_cost' in context) {
    await set_request_key(redis, `request:${request_id}:max_cost`, String(context.max_cost));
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
  await set_request_key(redis, request_root_key(request_id), future_id);
  await expire_request_keys(redis, [future_key(future_id), request_futures_key(request_id)]);
  // The Global Controller checks its time limits from now on.
  await redis.send('ZADD', [OPEN_REQUESTS_KEY, String(Date.now()), request_id]);
  await runtime_repo.record_request(request_id, {
    workflow_group_id: call.workflow_group_id,
    workflow_id: call.workflow_id,
  });

  let reply: string;
  try {
    reply = await execute(targets, {
      future_id,
      request_id,
      parent: '',
      service: call.agent,
      function: call.method,
      args: call.args,
      future_args: [],
      future_refs: [],
      created_at,
      // The replica that takes the call reads the request's `_context` from here.
      ...(Object.keys(context).length > 0 ? { baggage: { context } } : {}),
    });
  } catch (error) {
    if (!(error instanceof RuntimeCallFailed)) throw error;
    const reason = error.unanswered ? `no replica of ${call.agent} answered` : error.message;
    const message = `Could not send the call to ${call.agent}.${call.method}: ${reason}`;
    runtime_logger.error('Could not send a call to a replica', {
      request_id,
      addresses: targets.map(({ address }) => address),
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
 * or its root span here once that expired too, or when cleanup left out a large result; null
 * when there is none. */
async function request_outcome(
  redis: RedisClient | null,
  request_id: string
): Promise<FutureOutcome | null> {
  if (redis) {
    const root_id = await redis.get(request_root_key(request_id));
    for (const key of [...(root_id ? [future_key(root_id)] : []), request_result_key(request_id)]) {
      const record = await redis.hgetall(key);
      if (Object.keys(record).length === 0) continue;
      const outcome = FutureOutcomeSchema.parse(record);
      // Its result was removed to free memory in Redis: the root span here still has it.
      if (outcome.result_dropped === '1' && outcome.result === undefined) {
        return (await runtime_repo.root_span_outcome(request_id)) ?? outcome;
      }
      if (outcome.result_omitted === '1') break;
      return outcome;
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
  // Done, but its result was removed to free memory in Redis and is stored nowhere else.
  if (outcome.result_dropped === '1') return { request_id, status: 'done', result: null };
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

/** One question taken off a request's waiting list: its raw entry, its id, and the address of
 * the replica that asked it, null for a question an endpoint listed. */
interface TakenQuestion {
  readonly raw: string;
  readonly future_id: string;
  readonly address: string | null;
}

/** Takes one of the request's waiting questions off its list: the one `question_id` names, else
 * the oldest still waited for; null when no such question waits. Of two answers at once, only
 * one takes it. */
async function take_question(
  redis: RedisClient,
  request_id: string,
  question_id: string | undefined
): Promise<TakenQuestion | null> {
  const key = request_waiting_key(request_id);
  const now_ms = Date.now();
  if (question_id === undefined) {
    for (;;) {
      const raw: string | null = await redis.send('RPOP', [key]);
      if (raw === null) return null;
      const entry = WaitingQuestionSchema.safeParse(parse_json(raw));
      if (entry.success && is_live(entry.data, now_ms)) {
        return { raw, future_id: entry.data.future_id, address: entry.data.address ?? null };
      }
    }
  }
  for (const raw of await waiting_entries(redis, request_id)) {
    const entry = WaitingQuestionSchema.safeParse(parse_json(raw));
    if (!entry.success || entry.data.future_id !== question_id || !is_live(entry.data, now_ms)) {
      continue;
    }
    const removed: number = await redis.send('LREM', [key, '1', raw]);
    return removed === 1
      ? { raw, future_id: question_id, address: entry.data.address ?? null }
      : null;
  }
  return null;
}

/** Where the answer to `taken` goes: the replica that asked it. A question listed by the
 * endpoint, before questions named their replica, goes to the endpoint while it runs, else to
 * the consumers of its future, as the Global Controller sends its failure. Empty when there is
 * none. */
async function asker_targets(
  redis: RedisClient,
  workflow_id: string,
  taken: TakenQuestion
): Promise<RuntimeTarget[]> {
  if (taken.address) return [{ address: taken.address, tls: await internal_tls(workflow_id) }];
  const endpoint = await endpoint_target(redis, workflow_id);
  if (endpoint) return [endpoint];
  const consumers: string[] = await redis.smembers(`${future_key(taken.future_id)}:consumers`);
  if (consumers.length === 0) return [];
  const tls = await internal_tls(workflow_id);
  return consumers.map((address) => ({ address, tls }));
}

/** Answers one of the request's questions with `answer`: the one `question_id` names, else the
 * oldest. It is handed to the replica that asked. 409 when no such question waits; a question
 * that could not be handed over goes back on the list if cleanup has not locked the request, and
 * the answer is 503. */
export async function answer_question(
  redis: RedisClient,
  workflow_id: string,
  request_id: string,
  question_id: string | undefined,
  answer: unknown
): Promise<void> {
  const first = await take_question(redis, request_id, question_id);
  if (!first) {
    throw conflict(
      'requests.not_waiting',
      question_id === undefined
        ? `Request ${request_id} is not waiting for input`
        : `Question ${question_id} of request ${request_id} is not waiting for an answer`
    );
  }
  let taken: TakenQuestion = first;
  let targets = await asker_targets(redis, workflow_id, taken);
  if (targets.length === 0) {
    await write_unless_locked(redis, request_id, [
      'RPUSH',
      request_waiting_key(request_id),
      taken.raw,
    ]);
    throw serviceUnavailable(
      'runtime.not_running',
      'Could not find the replica that asked this question. Try again shortly.'
    );
  }
  for (let attempt = 0; ; attempt++) {
    const result = {
      future_id: taken.future_id,
      request_id,
      result: JSON.stringify(answer),
      finished_at: epoch_ns(),
    };
    try {
      // Each consumer of the question's future gets the answer; one is enough to keep it.
      const sent = await Promise.allSettled(targets.map((target) => write_result(target, result)));
      const failure = sent.find((outcome) => outcome.status === 'rejected');
      if (failure && !sent.some((outcome) => outcome.status === 'fulfilled')) {
        throw failure.reason;
      }
      break;
    } catch (error) {
      if (!(error instanceof RuntimeCallFailed)) throw error;
      // A call running again after its replica was lost may have listed the question
      // again meanwhile, naming its new replica: the answer goes there instead.
      const retaken: TakenQuestion | null =
        attempt === 0 ? await take_question(redis, request_id, taken.future_id) : null;
      const retargets = retaken ? await asker_targets(redis, workflow_id, retaken) : [];
      if (retaken && retargets.length > 0) {
        taken = retaken;
        targets = retargets;
        continue;
      }
      await write_unless_locked(redis, request_id, [
        'RPUSH',
        request_waiting_key(request_id),
        (retaken ?? taken).raw,
      ]);
      throw serviceUnavailable(
        'runtime.unreachable',
        `Could not hand the answer to the replica that asked: ${error.message}`,
        { cause: error }
      );
    }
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
