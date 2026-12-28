// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { Elysia } from 'elysia';

import { databasePlugin } from '@api/db/database';
import { GridQuerySchema, TimeRangeQuerySchema } from '@core/time-range';

import { resolve_group_workflow_access } from '../workflows/workflows.access';
import { GroupWorkflowParams } from '../workflows/workflows.types';
import {
  get_endpoint,
  get_error_summary,
  get_llm_calls,
  get_log_sources,
  get_logs,
  get_replicas,
  get_resource_utilization,
  get_series,
  get_traces,
} from './monitoring.service';
import {
  MonitoringEndpointResponseSchema,
  MonitoringErrorSummaryResponseSchema,
  MonitoringListQuerySchema,
  MonitoringLlmCallsResponseSchema,
  MonitoringLogSourcesResponseSchema,
  MonitoringLogsQuerySchema,
  MonitoringLogsResponseSchema,
  MonitoringReplicasResponseSchema,
  MonitoringResourceUtilizationResponseSchema,
  MonitoringSeriesResponseSchema,
  MonitoringTracesResponseSchema,
} from './monitoring.types';

const doc = { tags: ['Monitoring'], security: [{ bearerAuth: [] }] };

export const monitoringRoutes = new Elysia({ name: 'monitoring.routes' })
  .use(databasePlugin)
  .resolve(resolve_group_workflow_access)
  .get(
    '/:workflow_group_id/workflows/:workflow_id/monitoring/series',
    ({ params, query }) => get_series(params.workflow_id, query),
    {
      params: GroupWorkflowParams,
      query: GridQuerySchema,
      response: { 200: MonitoringSeriesResponseSchema },
      detail: {
        ...doc,
        summary: 'Get traffic, errors, latency and saturation',
        description:
          'Returns the four golden signals on one time grid. Traffic, errors and latency count ' +
          'each request in the bucket where it started. Saturation samples use their own ' +
          'timestamps.',
      },
    }
  )
  .get(
    '/:workflow_group_id/workflows/:workflow_id/monitoring/logs',
    ({ params, query }) => get_logs(params.workflow_id, query),
    {
      params: GroupWorkflowParams,
      query: MonitoringLogsQuerySchema,
      response: { 200: MonitoringLogsResponseSchema },
      detail: {
        ...doc,
        summary: 'List logs',
        description: 'Returns the log records of the workflow in the time range, newest first.',
      },
    }
  )
  .get(
    '/:workflow_group_id/workflows/:workflow_id/monitoring/logs/sources',
    ({ params, query }) => get_log_sources(params.workflow_id, query),
    {
      params: GroupWorkflowParams,
      query: TimeRangeQuerySchema,
      response: { 200: MonitoringLogSourcesResponseSchema },
      detail: {
        ...doc,
        summary: 'List log sources',
        description: 'Returns the agents and replicas that wrote logs in the time range.',
      },
    }
  )
  .get(
    '/:workflow_group_id/workflows/:workflow_id/monitoring/llm',
    ({ params, query }) => get_llm_calls(params.workflow_id, query),
    {
      params: GroupWorkflowParams,
      query: MonitoringListQuerySchema,
      response: { 200: MonitoringLlmCallsResponseSchema },
      detail: {
        ...doc,
        summary: 'List model calls',
        description:
          'Returns the model calls of the requests that started in the time range, newest first.',
      },
    }
  )
  .get(
    '/:workflow_group_id/workflows/:workflow_id/monitoring/traces',
    ({ params, query }) => get_traces(params.workflow_id, query),
    {
      params: GroupWorkflowParams,
      query: MonitoringListQuerySchema,
      response: { 200: MonitoringTracesResponseSchema },
      detail: {
        ...doc,
        summary: 'List traces',
        description:
          'Returns the traces of the requests that started in the time range, with their spans, ' +
          'newest first.',
      },
    }
  )
  .get(
    '/:workflow_group_id/workflows/:workflow_id/monitoring/errors/summary',
    ({ params, query }) => get_error_summary(params.workflow_id, query),
    {
      params: GroupWorkflowParams,
      query: TimeRangeQuerySchema,
      response: { 200: MonitoringErrorSummaryResponseSchema },
      detail: {
        ...doc,
        summary: 'Get error counts',
        description:
          'Returns the number of error log records in the time range, by exception type and by ' +
          'agent.',
      },
    }
  )
  .get(
    '/:workflow_group_id/workflows/:workflow_id/monitoring/resources',
    ({ params, query }) => get_resource_utilization(params.workflow_id, query),
    {
      params: GroupWorkflowParams,
      query: GridQuerySchema,
      response: { 200: MonitoringResourceUtilizationResponseSchema },
      detail: {
        ...doc,
        summary: 'Get resource use',
        description:
          'Returns resource use for each machine and each agent. Machine samples use their own ' +
          'timestamps. Agent CPU comes from the requests that started in the time range.',
      },
    }
  )
  .get(
    '/:workflow_group_id/workflows/:workflow_id/monitoring/replicas',
    ({ params }) => get_replicas(params.workflow_id),
    {
      params: GroupWorkflowParams,
      response: { 200: MonitoringReplicasResponseSchema },
      detail: {
        ...doc,
        summary: 'List running replicas',
        description:
          'Returns the replicas that report as up, with the queue length of each replica.',
      },
    }
  )
  .get(
    '/:workflow_group_id/workflows/:workflow_id/monitoring/endpoint',
    ({ params }) => get_endpoint(params.workflow_group_id, params.workflow_id),
    {
      params: GroupWorkflowParams,
      response: { 200: MonitoringEndpointResponseSchema },
      detail: {
        ...doc,
        summary: 'Get the workflow addresses',
        description:
          "Returns the addresses where this API calls the workflow's routes and webhooks, " +
          'and its status address. The endpoint is null while the workflow publishes none. ' +
          'Returns 404 `registry.workflow_not_running` while the workflow is not running, or ' +
          'once each of its agents is stopped.',
      },
    }
  );
