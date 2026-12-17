// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { z } from 'zod';

/**
 * What a paused request asks the person who sent it, in USD: to go on past the request's max
 * cost, where a yes gives it `requested` more past its cost so far, or past its agent's pausing
 * spend rule.
 */
export const BudgetQuestionSchema = z.discriminatedUnion('reason', [
  z.object({
    reason: z.literal('max_cost'),
    agent: z.string(),
    max_cost: z.number(),
    cost: z.number(),
    requested: z.number(),
  }),
  z.object({
    reason: z.literal('spend_cap'),
    agent: z.string(),
    cap_usd: z.number(),
    spent_usd: z.number(),
  }),
]);

export const BudgetRequestSchema = z.object({
  request_id: z.string(),
  /** In USD; null for a request paused on a spend cap that set no max cost. */
  max_cost: z.number().nullable(),
  /** What the request's LLM calls have cost so far, in USD. */
  cost: z.number(),
  /** The question a paused request waits on; null otherwise. */
  question: BudgetQuestionSchema.nullable(),
});

/** What a request of the workflow does when it reaches its max cost: stop its LLM calls, ask the
 * person who sent it, where each yes gives it `approve_amount` USD more past its cost so far (its
 * starting max cost when absent), or send them to `model` with no further cap. */
export const OnMaxCostSchema = z.discriminatedUnion('action', [
  z.object({ action: z.literal('stop') }),
  z.object({ action: z.literal('ask'), approve_amount: z.number().positive().optional() }),
  z.object({ action: z.literal('switch_model'), model: z.string().min(1) }),
]);

/**
 * The workflow's model calls whose cost was not fully recorded, counted by each replica's LLM
 * gateway since the workflow group started. Amounts are in USD.
 */
export const CostGapsSchema = z.object({
  /** Calls whose response had no token usage, recorded as 0 tokens. */
  no_usage: z.number(),
  /** Calls to a model CanyonOS has no price for, which cost $0 in every total. */
  no_price: z.number(),
  /** Calls without a future id, whose tokens are on no call in the dashboard. */
  no_future_id: z.number(),
  /** What the calls without a future id cost. */
  no_future_id_cost: z.number(),
  /** Calls that ended after their request finished, so their cost is not in the request. */
  late_calls: z.number(),
  /** What the calls that ended after their request finished cost. */
  late_cost: z.number(),
  /** Cost or token writes the gateway dropped: Redis refused them, did not take them for 5 minutes, or too many waited. */
  lost_writes: z.number(),
  /** What the calls whose writes were dropped cost, where known. */
  lost_cost: z.number(),
  /** Encrypted connections to hosts the gateway does not check, so a model call in them is not seen. */
  unknown_host: z.number(),
  /** Those connections by host. */
  unknown_hosts: z.record(z.string(), z.number()),
});

export const BudgetResponseSchema = z.object({
  /** In USD, the max cost of a request sent without its own `_context.max_cost`; null when none. */
  max_cost_per_request: z.number().nullable(),
  /** Ask when the workflow has none set. */
  on_max_cost: OnMaxCostSchema,
  requests: z.array(BudgetRequestSchema),
  cost_gaps: CostGapsSchema,
});

export const BudgetAnswerSchema = z.object({ approve: z.boolean() });

/** Null clears the workflow's default. */
export const MaxCostPerRequestSchema = z.object({
  max_cost_per_request: z.number().positive().nullable(),
});

export type OnMaxCost = z.infer<typeof OnMaxCostSchema>;
export type BudgetQuestion = z.infer<typeof BudgetQuestionSchema>;
export type BudgetRequest = z.infer<typeof BudgetRequestSchema>;
export type BudgetResponse = z.infer<typeof BudgetResponseSchema>;
export type BudgetAnswer = z.infer<typeof BudgetAnswerSchema>;
export type CostGaps = z.infer<typeof CostGapsSchema>;
