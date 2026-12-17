// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import type { RedisClient } from 'bun';

import { notFound } from '@core/errors';

import { assert_workflow_running } from '../registry/registry.redis';
import { with_redis } from '../registry/registry.source';
import { answer_question } from '../runtime/runtime.requests';
import { budget_repo } from './budget.repo';
import type { BudgetRequest, BudgetResponse, OnMaxCost } from './budget.types';

async function read_budget(redis: RedisClient, workflow: string): Promise<BudgetResponse> {
  const [max_cost_per_request, on_max_cost, ids, cost_gaps] = await Promise.all([
    budget_repo.read_max_cost_per_request(redis, workflow),
    budget_repo.read_on_max_cost(redis, workflow),
    budget_repo.request_ids(redis, workflow),
    budget_repo.read_cost_gaps(redis, workflow),
  ]);
  const requests = await Promise.all(ids.map((id) => budget_repo.read_request(redis, id)));
  return {
    max_cost_per_request,
    on_max_cost,
    requests: requests.filter((request): request is BudgetRequest => request !== null),
    cost_gaps,
  };
}

export async function get_budget(workflow_id: string): Promise<BudgetResponse> {
  return with_redis(workflow_id, async (redis) =>
    read_budget(redis, await assert_workflow_running(redis, workflow_id))
  );
}

/** Sets the workflow's default max cost of a request, or clears it when null. */
export async function set_max_cost_per_request(
  workflow_id: string,
  usd: number | null
): Promise<BudgetResponse> {
  return with_redis(workflow_id, async (redis) => {
    const workflow = await assert_workflow_running(redis, workflow_id);
    await budget_repo.write_max_cost_per_request(redis, workflow, usd);
    return read_budget(redis, workflow);
  });
}

/** Sets what a request of the workflow does when it reaches its max cost. */
export async function set_on_max_cost(
  workflow_id: string,
  on_max_cost: OnMaxCost
): Promise<BudgetResponse> {
  return with_redis(workflow_id, async (redis) => {
    const workflow = await assert_workflow_running(redis, workflow_id);
    await budget_repo.write_on_max_cost(redis, workflow, on_max_cost);
    return read_budget(redis, workflow);
  });
}

/** Answers the request's oldest waiting budget question, handed to the agent that asked as the
 * runtime's answers route does; 404 `budget.no_question` when none waits or the request is
 * another workflow's. */
export async function answer_budget_question(
  workflow_id: string,
  request_id: string,
  approve: boolean
): Promise<BudgetResponse> {
  return with_redis(workflow_id, async (redis) => {
    const workflow = await assert_workflow_running(redis, workflow_id);
    const waiting =
      (await budget_repo.workflow_of(redis, request_id)) === workflow
        ? await budget_repo.oldest_budget_question(redis, request_id)
        : null;
    if (!waiting) {
      throw notFound('budget.no_question', 'This request has no budget question waiting');
    }
    await answer_question(redis, workflow_id, request_id, waiting.id, { approve });
    return read_budget(redis, workflow);
  });
}
