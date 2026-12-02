// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { and, eq, inArray, isNull, lt, sql } from 'drizzle-orm';

import { db } from '@api/db/client';

import { otelSpans } from '../telemetry/telemetry.schema';
import { workflowRequests } from './runtime.schema';
import type { FutureOutcome } from './runtime.contract';

const PRUNE_BATCH = 10_000;

export interface WorkflowRequest {
  readonly workflow_group_id: string;
  readonly workflow_id: string;
}

export const runtime_repo = {
  async record_request(request_id: string, request: WorkflowRequest): Promise<void> {
    await db.insert(workflowRequests).values({ request_id, ...request });
  },

  async find_request(request_id: string): Promise<WorkflowRequest | null> {
    const [row] = await db
      .select({
        workflow_group_id: workflowRequests.workflow_group_id,
        workflow_id: workflowRequests.workflow_id,
      })
      .from(workflowRequests)
      .where(eq(workflowRequests.request_id, request_id))
      .limit(1);
    return row ?? null;
  },

  /** Those of `request_ids` that called workflow `workflow_id`. */
  async requests_of_workflow(workflow_id: string, request_ids: string[]): Promise<Set<string>> {
    if (request_ids.length === 0) return new Set();
    const rows = await db
      .select({ request_id: workflowRequests.request_id })
      .from(workflowRequests)
      .where(
        and(
          eq(workflowRequests.workflow_id, workflow_id),
          inArray(workflowRequests.request_id, request_ids)
        )
      );
    return new Set(rows.map(({ request_id }) => request_id));
  },

  /** The outcome of the request's root span, as the Global Controller exported it, shaped like
   * its root call's hash: what /status reports once the request's Redis keys are gone. */
  async root_span_outcome(request_id: string): Promise<FutureOutcome | null> {
    const [row] = await db
      .select({
        output: otelSpans.output,
        status_code: otelSpans.status_code,
        status_message: otelSpans.status_message,
      })
      .from(otelSpans)
      .where(and(eq(otelSpans.trace_id, request_id), isNull(otelSpans.parent_span_id)))
      .limit(1);
    if (!row) return null;
    if (row.status_code === 'STATUS_CODE_ERROR') {
      return { failed: '1', error: row.status_message ?? undefined };
    }
    return { result: row.output ?? undefined };
  },

  /** Deletes the requests recorded before `cutoff`, in batches; how many went. */
  async prune_requests(cutoff: Date): Promise<number> {
    let deleted = 0;
    for (;;) {
      const batch = await db.execute(
        sql`delete from ${workflowRequests} where ${workflowRequests.request_id} in (select ${workflowRequests.request_id} from ${workflowRequests} where ${lt(workflowRequests.created_at, cutoff)} limit ${PRUNE_BATCH})`
      );
      if (batch.count === 0) return deleted;
      deleted += batch.count;
    }
  },
};
