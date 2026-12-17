// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { z } from 'zod';
import type { RedisClient } from 'bun';

import { parse_json } from '@core/json';

import { MAX_COST_PER_REQUEST_KEY, ON_MAX_COST_KEY } from '../registry/registry.contract';
import { future_key, request_root_key } from '../runtime/runtime.contract';
import { BudgetQuestionSchema, OnMaxCostSchema } from './budget.types';
import type { BudgetQuestion, BudgetRequest, CostGaps, OnMaxCost } from './budget.types';

/** Written by each replica's LLM gateway (llm_gateway/ledger.py), per workflow name. */
const cost_gaps_key = (workflow: string) => `request:cost_gaps:${workflow}`;
const COST_GAP_FIELDS = [
  'no_usage',
  'no_price',
  'no_future_id',
  'no_future_id_cost',
  'late_calls',
  'late_cost',
  'lost_writes',
  'lost_cost',
  'unknown_host',
] as const;

// A `request:<id>:waiting` entry holding a budget question; any other question does not parse.
const WaitingSchema = z.object({
  future_id: z.string(),
  question: z.object({ question: BudgetQuestionSchema }),
});

/** Every key matching pattern, scanned so a busy Redis is not blocked. */
async function keys_matching(redis: RedisClient, pattern: string): Promise<string[]> {
  const keys: string[] = [];
  let cursor = '0';
  do {
    const [next, batch] = await redis.scan(cursor, 'MATCH', pattern);
    keys.push(...batch);
    cursor = next;
  } while (cursor !== '0');
  return keys;
}

export const budget_repo = {
  /** The workflow's default max cost of a request, in USD; null when it has none. */
  async read_max_cost_per_request(redis: RedisClient, workflow: string): Promise<number | null> {
    const usd = await redis.hget(MAX_COST_PER_REQUEST_KEY, workflow);
    return usd === null ? null : Number(usd);
  },

  /** Sets the workflow's default max cost of a request, or clears it when null. */
  async write_max_cost_per_request(
    redis: RedisClient,
    workflow: string,
    usd: number | null
  ): Promise<void> {
    if (usd === null) await redis.hdel(MAX_COST_PER_REQUEST_KEY, workflow);
    else await redis.hset(MAX_COST_PER_REQUEST_KEY, workflow, String(usd));
  },

  /** What a request of the workflow does at its max cost, as its Local Controllers read it; ask
   * when unset. */
  async read_on_max_cost(redis: RedisClient, workflow: string): Promise<OnMaxCost> {
    const raw = await redis.hget(ON_MAX_COST_KEY, workflow);
    return raw === null ? { action: 'ask' } : OnMaxCostSchema.parse(parse_json(raw));
  },

  async write_on_max_cost(
    redis: RedisClient,
    workflow: string,
    on_max_cost: OnMaxCost
  ): Promise<void> {
    await redis.hset(ON_MAX_COST_KEY, workflow, JSON.stringify(on_max_cost));
  },

  /** The workflow's model calls whose cost was not fully recorded; 0 for each count none wrote. */
  async read_cost_gaps(redis: RedisClient, workflow: string): Promise<CostGaps> {
    const [gaps, hosts] = await Promise.all([
      redis.hgetall(cost_gaps_key(workflow)),
      redis.hgetall(`${cost_gaps_key(workflow)}:hosts`),
    ]);
    const counts = Object.fromEntries(
      COST_GAP_FIELDS.map((field) => [field, Number(gaps[field] ?? 0) || 0])
    ) as Record<(typeof COST_GAP_FIELDS)[number], number>;
    const unknown_hosts = Object.fromEntries(
      Object.entries(hosts).map(([host, count]) => [host, Number(count) || 0])
    );
    return { ...counts, unknown_hosts };
  },

  /** The ids of the workflow's requests with a max cost or a question waiting. */
  async request_ids(redis: RedisClient, workflow: string): Promise<string[]> {
    const keys = await Promise.all([
      keys_matching(redis, 'request:*:max_cost'),
      keys_matching(redis, 'request:*:waiting'),
    ]);
    const ids = [...new Set(keys.flat().map((key) => key.split(':')[1]!))];
    const workflows = await Promise.all(ids.map((id) => budget_repo.workflow_of(redis, id)));
    return ids.filter((_, i) => workflows[i] === workflow);
  },

  /** The name of the workflow the request was sent to, read from its root call; null once
   * that has expired. */
  async workflow_of(redis: RedisClient, request_id: string): Promise<string | null> {
    const root = await redis.get(request_root_key(request_id));
    const agent = root === null ? null : await redis.hget(future_key(root), 'service');
    return agent?.split('.')[0] ?? null;
  },

  /** The request's oldest waiting budget question and its id, the asking future's, which an
   * answer names; null when none waits. */
  async oldest_budget_question(
    redis: RedisClient,
    request_id: string
  ): Promise<{ id: string; question: BudgetQuestion } | null> {
    // The list is newest first.
    const entries = await redis.lrange(`request:${request_id}:waiting`, 0, -1);
    for (const raw of entries.reverse()) {
      const waiting = WaitingSchema.safeParse(parse_json(raw));
      if (waiting.success) {
        return { id: waiting.data.future_id, question: waiting.data.question.question };
      }
    }
    return null;
  },

  /** The request's max cost, cost and oldest waiting budget question; null when it has
   * neither a max cost nor such a question. */
  async read_request(redis: RedisClient, request_id: string): Promise<BudgetRequest | null> {
    const [max_cost, cost, waiting] = await Promise.all([
      redis.get(`request:${request_id}:max_cost`),
      redis.get(`request:${request_id}:cost`),
      budget_repo.oldest_budget_question(redis, request_id),
    ]);
    const question = waiting?.question ?? null;
    if (max_cost === null && question === null) return null;
    return {
      request_id,
      max_cost: max_cost === null ? null : Number(max_cost),
      cost: Number(cost ?? 0),
      question,
    };
  },
};
