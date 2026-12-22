// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { sql } from 'drizzle-orm';
import type { SQL } from 'drizzle-orm';

import { workflows } from '@api/db/schema';
import { otelSpans } from '@api/modules/telemetry/telemetry.schema';
import { withinRange } from '@core/time-range';
import type { TimeRange } from '@core/time-range';

import {
  STATUS_CODE,
  WORKFLOW_GROUP_ID_ATTRIBUTE,
  WORKFLOW_ID_ATTRIBUTE,
} from '../telemetry/telemetry.contract';
import { GEN_AI, RUNTIME_ATTRIBUTES } from './metrics.contract';

const attrText = (alias: string, key: string): string => `(${alias}.attributes ->> '${key}')`;

// Only genuine JSON numbers are read; anything else reads as null instead of failing the aggregate.
const attrNumber = (alias: string, key: string): string =>
  `(case when jsonb_typeof(${alias}.attributes -> '${key}') = 'number'
      then (${alias}.attributes ->> '${key}')::numeric end)`;

export const spanFailed = (alias: string): string =>
  `(${alias}.status_code = '${STATUS_CODE.ERROR}')`;

export const spanWorkflowId = (alias: string): string => attrText(alias, WORKFLOW_ID_ATTRIBUTE);

// The receiver stores event attributes flat, so `exception.type` is one quoted key, not a path.
export const spanErrorType = (alias: string): string =>
  `(jsonb_path_query_first(${alias}.events, '$[*] ? (@.name == "exception").attributes."exception.type"') #>> '{}')`;

export const spanStart = (alias: string): string =>
  `to_timestamp(${alias}.start_time_unix_nano / 1e9)`;

export const spanDurationMs = (alias: string): string =>
  `((${alias}.end_time_unix_nano - ${alias}.start_time_unix_nano) / 1e6)`;

export const isModelSpan = (alias: string): string =>
  `(${alias}.attributes ? '${GEN_AI.REQUEST_MODEL}')`;

// The agent's id: one per agent name in its workflow, the same whichever replica ran the span.
export const spanAgentId = (alias: string): string => attrText(alias, GEN_AI.AGENT_ID);

export const spanReplicaId = (alias: string): string =>
  attrText(alias, RUNTIME_ATTRIBUTES.REPLICA_ID);

// Agent spans are named `<workflow>.<Agent>.<method>`; every replica that ran the agent shares it.
export const spanAgentName = (alias: string): string =>
  `regexp_replace(${alias}.name, '[.][^.]*$', '')`;

export const spanPromptName = (alias: string): string =>
  attrText(alias, RUNTIME_ATTRIBUTES.PROMPT_NAME);

export const spanPromptVersion = (alias: string): string =>
  attrText(alias, RUNTIME_ATTRIBUTES.PROMPT_VERSION);

export const spanProvider = (alias: string): string => attrText(alias, GEN_AI.PROVIDER_NAME);

export const spanModel = (alias: string): string =>
  `coalesce(${attrText(alias, GEN_AI.RESPONSE_MODEL)}, ${attrText(alias, GEN_AI.REQUEST_MODEL)})`;

// A count is a nonnegative whole JSON number. The casts sit inside the type branch so a string or
// object never reaches ::numeric, whatever order the planner picks.
const attrCount = (alias: string, key: string): string => {
  const value = `(${alias}.attributes ->> '${key}')::numeric`;
  return `(case when jsonb_typeof(${alias}.attributes -> '${key}') = 'number'
      then (case when ${value} >= 0 and ${value} = floor(${value}) then ${value} end)
    end)`;
};

export const spanInputTokens = (alias: string): string => attrCount(alias, GEN_AI.INPUT_TOKENS);

export const spanOutputTokens = (alias: string): string => attrCount(alias, GEN_AI.OUTPUT_TOKENS);

// Null when neither side was reported, so a span with no usage data is absent from token sums
// rather than counted as a zero.
export const spanTotalTokens = (alias: string): string =>
  `(case when ${spanInputTokens(alias)} is null and ${spanOutputTokens(alias)} is null then null
      else coalesce(${spanInputTokens(alias)}, 0) + coalesce(${spanOutputTokens(alias)}, 0) end)`;

export const spanCacheReadTokens = (alias: string): string =>
  attrCount(alias, GEN_AI.CACHE_READ_INPUT_TOKENS);

// Cache reads sit outside `input_tokens` in the conventions, so the denominator is the whole prompt.
export const spanCacheHitRatio = (alias: string): string => {
  const cached = spanCacheReadTokens(alias);
  const input = spanInputTokens(alias);
  return `(case when ${cached} is null then null
      when coalesce(${cached}, 0) + coalesce(${input}, 0) > 0
      then coalesce(${cached}, 0)::float8 / (coalesce(${cached}, 0) + coalesce(${input}, 0))
    end)`;
};

export const spanCpuPercent = (alias: string): string =>
  attrNumber(alias, RUNTIME_ATTRIBUTES.CPU_PERCENT);

export const spanCost = (alias: string): string => attrNumber(alias, GEN_AI.USAGE_COST);

export const spanTokenCost = (alias: string): string =>
  attrNumber(alias, RUNTIME_ATTRIBUTES.TOKEN_COST);

export const spanServerCost = (alias: string): string =>
  attrNumber(alias, RUNTIME_ATTRIBUTES.SERVER_COST);

export const spanErrorCount = (alias: string): string =>
  attrCount(alias, RUNTIME_ATTRIBUTES.ERROR_COUNT);

// The receiver does not promise JSON in these columns: an agent's answer is often prose. An empty
// payload reads as absent so a span that recorded nothing is never rendered as an empty envelope.
export const spanInput = (alias: string): string => `nullif(btrim(${alias}.input::text), '')`;

export const spanOutput = (alias: string): string => `nullif(btrim(${alias}.output::text), '')`;

export const workflowSpans = (workflow_id: string, range: TimeRange): SQL => sql`
  select s.*
  from ${otelSpans} s
  where ${sql.raw(spanWorkflowId('s'))} = ${workflow_id}
    and ${withinRange('s.start_time_unix_nano', range)}`;

/** The id of the workflow group the workflow runs in, as a text subquery. */
export const workflowGroupId = (workflow_id: string): SQL =>
  sql`(select ${workflows.workflow_group_id}::text from ${workflows} where ${workflows.id} = ${workflow_id})`;

/** The spans of every workflow in the workflow's group. */
export const workflowGroupSpans = (workflow_id: string, range: TimeRange): SQL => sql`
  select s.*
  from ${otelSpans} s
  where ${sql.raw(attrText('s', WORKFLOW_GROUP_ID_ATTRIBUTE))} = ${workflowGroupId(workflow_id)}
    and ${withinRange('s.start_time_unix_nano', range)}`;

export const allWorkflowSpans = (workflow_id: string): SQL => sql`
  select s.*
  from ${otelSpans} s
  where ${sql.raw(spanWorkflowId('s'))} = ${workflow_id}`;

const requestSpans = (in_scope: (alias: string) => SQL, range: TimeRange): SQL => sql`
  select s.*
  from (
    select s.*,
      min(s.start_time_unix_nano) over (
        partition by ${sql.raw(spanWorkflowId('s'))}, s.trace_id
      ) as request_start_unix_nano
    from ${otelSpans} s
    where ${in_scope('s')}
      and s.trace_id in (
        select c.trace_id from ${otelSpans} c
        where ${in_scope('c')} and ${withinRange('c.start_time_unix_nano', range)}
      )
  ) s
  where ${withinRange('s.request_start_unix_nano', range)}`;

/**
 * The one rule every request-level reader shares: a request belongs to the range its first span
 * starts in, whole, so its spans after `to` come along. Each span carries that start as
 * `request_start_unix_nano`.
 */
export const workflowRequestSpans = (workflow_id: string, range: TimeRange): SQL =>
  requestSpans((alias) => sql`${sql.raw(spanWorkflowId(alias))} = ${workflow_id}`, range);

/** `workflowRequestSpans` for every workflow at once. */
export const fleetRequestSpans = (range: TimeRange): SQL =>
  requestSpans((alias) => sql`${sql.raw(spanWorkflowId(alias))} is not null`, range);

/** The start of the request a `workflowRequestSpans` row belongs to. */
export const requestStart = (alias: string): string =>
  `to_timestamp(${alias}.request_start_unix_nano / 1e9)`;
