// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { Elysia } from 'elysia';
import { z } from 'zod';

import { databasePlugin } from '@api/db/database';
import { TimeRangeQuerySchema } from '@core/time-range';

import { resolve_group_workflow_access } from '../workflows/workflows.access';
import { GroupWorkflowParams } from '../workflows/workflows.types';
import { get_request_trace, list_finished_futures, list_requests } from './requests.service';
import {
  FutureListSchema,
  ListFuturesQuerySchema,
  ListRequestsQuerySchema,
  RequestListSchema,
  RequestTraceSchema,
} from './requests.types';

const doc = { tags: ['Requests'], security: [{ bearerAuth: [] }] };

// Prefix-less: composed into workflow-groups.routes so both live in one `/v1/workflow-groups`
// tree. Two separate plugins on it would make Eden type `workflows[:id]` a union and drop `.get`
// for clients.
export const requestsRoutes = new Elysia({ name: 'requests.routes' })
  .use(databasePlugin)
  .resolve(resolve_group_workflow_access)
  .get(
    '/:workflow_group_id/workflows/:workflow_id/requests',
    ({ params, query }) => list_requests(params.workflow_id, query),
    {
      params: GroupWorkflowParams,
      query: ListRequestsQuerySchema,
      response: { 200: RequestListSchema },
      detail: {
        ...doc,
        summary: 'List requests',
        description:
          'Returns the requests of the workflow in the time range. Each request includes totals ' +
          'from its trace, such as cost, tokens and duration.',
      },
    }
  )
  .get(
    '/:workflow_group_id/workflows/:workflow_id/requests/:request_id',
    ({ params, query }) => get_request_trace(params.workflow_id, params.request_id, query),
    {
      params: GroupWorkflowParams.extend({
        // OTEL trace IDs are opaque; this API accepts up to 255 characters. The otel_spans
        // column itself has no length limit.
        request_id: z.string().min(1).max(255),
      }),
      query: TimeRangeQuerySchema,
      response: { 200: RequestTraceSchema },
      detail: {
        ...doc,
        summary: 'Get one request trace',
        description:
          'Returns the full trace of one request. The median values compare the request with the ' +
          'requests that started between `from` and `to`.',
      },
    }
  )
  .get(
    '/:workflow_group_id/workflows/:workflow_id/futures',
    ({ params, query }) => list_finished_futures(params.workflow_id, query.finished_after),
    {
      params: GroupWorkflowParams,
      query: ListFuturesQuerySchema,
      response: { 200: FutureListSchema },
      detail: { ...doc, summary: 'List the futures that finished after a time' },
    }
  );
