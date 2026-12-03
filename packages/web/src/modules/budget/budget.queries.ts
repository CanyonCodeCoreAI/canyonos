// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { queryOptions, useMutation, useQueryClient } from '@tanstack/react-query';

import type { BudgetResponse, OnMaxCost } from '@canyonos/api/budget';

import { apiCall } from '@/api';
import { groupWorkflowApi } from '@/modules/workflows/workflows.queries';
import {
  dashboardPollInterval,
  workflowQueryKeys,
} from '@/modules/workflows/workflows.query-cache';

// Polled: a request pauses whenever one of its LLM calls reaches a budget.
export const budgetQueryOptions = (workflow_id: string) =>
  queryOptions({
    queryKey: workflowQueryKeys.budget(workflow_id),
    queryFn: ({ client }) =>
      apiCall<BudgetResponse>(async () =>
        (await groupWorkflowApi(client, workflow_id)).api.budget.get()
      ),
    retry: false,
    refetchInterval: dashboardPollInterval,
  });

/** Approves or stops a paused request, then shows the reading the answer returns. */
export function useAnswerRequest(workflow_id: string, request_id: string) {
  const query_client = useQueryClient();
  return useMutation({
    mutationFn: (approve: boolean, { client }) =>
      apiCall<BudgetResponse>(async () =>
        (await groupWorkflowApi(client, workflow_id)).api.budget.requests[request_id]!.answer.post({
          approve,
        })
      ),
    onSuccess: (response) =>
      query_client.setQueryData(workflowQueryKeys.budget(workflow_id), response),
  });
}

/** Sets the workflow's default max cost per request, or clears it with null. */
export function useSetMaxCostPerRequest(workflow_id: string) {
  const query_client = useQueryClient();
  return useMutation({
    mutationFn: (max_cost_per_request: number | null, { client }) =>
      apiCall<BudgetResponse>(async () =>
        (await groupWorkflowApi(client, workflow_id)).api.budget['max-cost-per-request'].put({
          max_cost_per_request,
        })
      ),
    onSuccess: (response) =>
      query_client.setQueryData(workflowQueryKeys.budget(workflow_id), response),
  });
}

/** Sets what a request of the workflow does when it reaches its max cost. */
export function useSetOnMaxCost(workflow_id: string) {
  const query_client = useQueryClient();
  return useMutation({
    mutationFn: (on_max_cost: OnMaxCost, { client }) =>
      apiCall<BudgetResponse>(async () =>
        (await groupWorkflowApi(client, workflow_id)).api.budget['on-max-cost'].put(on_max_cost)
      ),
    onSuccess: (response) =>
      query_client.setQueryData(workflowQueryKeys.budget(workflow_id), response),
  });
}
