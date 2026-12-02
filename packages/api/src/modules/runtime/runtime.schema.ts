// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { index, pgTable, text, timestamp, uuid } from 'drizzle-orm/pg-core';

/** Each workflow call this API submitted, with the workflow it called and that workflow's group:
 * `GET /status/<request_id>` finds the group's key and Redis through it, and a workflow's
 * questions are those of its requests. Pruned with the raw metrics. */
export const workflowRequests = pgTable(
  'workflow_requests',
  {
    request_id: text('request_id').primaryKey(),
    workflow_group_id: uuid('workflow_group_id').notNull(),
    workflow_id: text('workflow_id').notNull(),
    created_at: timestamp('created_at', { withTimezone: true, mode: 'date' })
      .notNull()
      .defaultNow(),
  },
  (table) => [
    index('idx_workflow_requests_workflow').on(table.workflow_id),
    index('idx_workflow_requests_created').on(table.created_at),
  ]
);
