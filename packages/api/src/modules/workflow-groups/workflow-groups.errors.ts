// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { conflict, notFound } from '@core/errors';
import type { AppError } from '@core/errors';

import { RUNNING_ROTATION_STATES } from './workflow-groups.types';
import type { RedisPasswordRotation } from './workflow-groups.types';

// The refusals every target answers alike.

export function unknown_workflow_group(workflow_group_id: string): AppError {
  return notFound(
    'workflow_groups.unknown_workflow_group',
    `No workflow group has the id ${workflow_group_id}`
  );
}

export function unknown_workflow(workflow_id: string): AppError {
  return notFound('workflow_groups.unknown_workflow', `No workflow has the id ${workflow_id}`);
}

export function no_redis(workflow_group_id: string): AppError {
  return conflict(
    'workflow_groups.not_running',
    `Workflow group ${workflow_group_id} is not running: this API knows none of its workflows`
  );
}

export function graph_unavailable(workflow_id: string): AppError {
  return notFound(
    'workflow_groups.graph_unavailable',
    `Workflow ${workflow_id} has no agent graph: its code couldn't be read when it was ` +
      'uploaded, or it was uploaded before the API read graphs. Run `canyonos deploy` again'
  );
}

/** Throws 409 `rotation_running` while `rotation`, the last one asked for, still runs: a
 * workflow group takes one Redis password rotation at a time. */
export function refuse_while_rotating(rotation: RedisPasswordRotation | null): void {
  if (!rotation || !RUNNING_ROTATION_STATES.includes(rotation.state)) return;
  throw conflict(
    'workflow_groups.rotation_running',
    `A Redis password rotation is already running (${rotation.message ?? 'not started yet'}). ` +
      '`canyonos status` shows how it goes'
  );
}
