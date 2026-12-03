// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { Elysia } from 'elysia';
import { z } from 'zod';

import { databasePlugin } from '@api/db/database';

import { resolve_group_workflow_access } from '../workflows/workflows.access';
import { GroupWorkflowParams } from '../workflows/workflows.types';
import {
  answer_budget_question,
  get_budget,
  set_max_cost_per_request,
  set_on_max_cost,
} from './budget.service';
import {
  BudgetAnswerSchema,
  BudgetResponseSchema,
  MaxCostPerRequestSchema,
  OnMaxCostSchema,
} from './budget.types';

const doc = { tags: ['Budget'], security: [{ bearerAuth: [] }] };

const RequestParams = GroupWorkflowParams.extend({ request_id: z.string().min(1).max(255) });

export const budgetRoutes = new Elysia({ name: 'budget.routes' })
  .use(databasePlugin)
  .resolve(resolve_group_workflow_access)
  .get(
    '/:workflow_group_id/workflows/:workflow_id/budget',
    ({ params }) => get_budget(params.workflow_id),
    {
      params: GroupWorkflowParams,
      response: { 200: BudgetResponseSchema },
      detail: {
        ...doc,
        summary:
          'Get the default max cost per request and what happens at it, the requests with a max cost, and those paused on a budget question',
      },
    }
  )
  .put(
    '/:workflow_group_id/workflows/:workflow_id/budget/max-cost-per-request',
    ({ params, body }) => set_max_cost_per_request(params.workflow_id, body.max_cost_per_request),
    {
      params: GroupWorkflowParams,
      body: MaxCostPerRequestSchema,
      response: { 200: BudgetResponseSchema },
      detail: { ...doc, summary: "Set or clear the workflow's default max cost per request" },
    }
  )
  .put(
    '/:workflow_group_id/workflows/:workflow_id/budget/on-max-cost',
    ({ params, body }) => set_on_max_cost(params.workflow_id, body),
    {
      params: GroupWorkflowParams,
      body: OnMaxCostSchema,
      response: { 200: BudgetResponseSchema },
      detail: {
        ...doc,
        summary: 'Set what a request of the workflow does when it reaches its max cost',
      },
    }
  )
  .post(
    '/:workflow_group_id/workflows/:workflow_id/budget/requests/:request_id/answer',
    ({ params, body }) =>
      answer_budget_question(params.workflow_id, params.request_id, body.approve),
    {
      params: RequestParams,
      body: BudgetAnswerSchema,
      response: { 200: BudgetResponseSchema },
      detail: {
        ...doc,
        summary: "Answer a paused request's budget question",
      },
    }
  );
