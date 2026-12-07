// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { sql } from 'drizzle-orm';
import type { SQL } from 'drizzle-orm';

import { db } from '@api/db/client';
import type { TimeRange } from '@core/time-range';

import { OTEL_DISTRIBUTION_VALUES } from '../metrics/metrics.distribution';
import {
  allWorkflowSpans,
  isModelSpan,
  spanCacheReadTokens,
  spanCost,
  spanDurationMs,
  spanErrorCount,
  spanErrorType,
  spanFailed,
  spanInput,
  spanInputTokens,
  spanModel,
  spanOutput,
  spanOutputTokens,
  spanPromptName,
  spanPromptVersion,
  spanProvider,
  spanReplicaId,
  spanServerCost,
  spanTokenCost,
  spanTotalTokens,
  workflowRequestSpans,
} from '../metrics/metrics.sql';
import { FailureCodeSchema } from './requests.types';
import type {
  Future,
  RequestList,
  RequestMetricRange,
  RequestSort,
  RequestStatus,
  RequestTrace,
  RequestTraceBlock,
  SortDirection,
} from './requests.types';

/** What narrows the listing. The page and its `total` must be counted over the same set. */
export interface RequestFilters extends TimeRange {
  readonly status?: RequestStatus;
  readonly range?: RequestMetricRange;
  readonly created_from?: string;
  readonly created_to?: string;
}

export interface RequestPage extends RequestFilters {
  readonly limit: number;
  readonly offset: number;
  readonly sort: RequestSort;
  readonly order: SortDirection;
}

const REQUESTS_CTE = `requests as (
    select
      s.trace_id,
      min(s.start_time_unix_nano) as first_start,
      max(s.end_time_unix_nano) as last_end,
      count(*)::int as block_count,
      (count(*) filter (where ${spanFailed('s')}))::int as failed_block_count,
      coalesce(sum(${spanErrorCount('s')}), 0)::float8 as error_count,
      coalesce(sum(${spanTotalTokens('s')}), 0)::float8 as token_count,
      coalesce(sum(${spanTokenCost('s')}), 0)::numeric(20, 10) as llm_cost,
      coalesce(sum(${spanServerCost('s')}), 0)::numeric(20, 10) as harness_cost,
      coalesce(sum(${spanCost('s')}), 0)::numeric(20, 10) as total_cost
    from scoped s
    group by s.trace_id
  )`;

const REQUEST_STATUS = `(case when q.failed_block_count > 0 then 'failed' else 'completed' end)`;
const REQUEST_CREATED_AT = `to_timestamp(q.first_start / 1e9)`;
const REQUEST_FINISHED_AT = `to_timestamp(q.last_end / 1e9)`;
const REQUEST_DURATION_MS = `round((q.last_end - q.first_start) / 1e6)::float8`;

const REQUEST_COLUMNS = `q.trace_id as session_id,
      ${REQUEST_STATUS} as status,
      ${REQUEST_CREATED_AT}::text as created_at,
      ${REQUEST_CREATED_AT}::text as started_at,
      ${REQUEST_FINISHED_AT}::text as finished_at,
      ${REQUEST_DURATION_MS} as duration_ms,
      q.block_count,
      q.failed_block_count,
      q.error_count,
      q.token_count,
      q.llm_cost::text as llm_cost,
      q.harness_cost::text as harness_cost,
      q.total_cost::text as total_cost`;

const status_predicate = (status: RequestStatus | undefined): SQL => {
  if (status === undefined) return sql.empty();
  // `running` stays in the public union for the dashboard, but the store cannot hold one:
  // end_time_unix_nano is NOT NULL, so every span it returns has already finished.
  if (status === 'running') return sql` and false`;
  return sql` and ${sql.raw(REQUEST_STATUS)} = ${status}`;
};

// The final bucket includes its upper bound, matching metrics.distribution.ts.
const requests_in_metric_range = (range: RequestMetricRange): SQL => {
  const { value, having } = OTEL_DISTRIBUTION_VALUES[range.metric];
  return sql`
    select scored.trace_id
    from (
      select
        per_request.trace_id,
        per_request.value,
        max(per_request.value) over () as max_value
      from (
        select s.trace_id, ${sql.raw(value)} as value
        from scoped s
        group by s.trace_id
        ${sql.raw(having)}
      ) per_request
    ) scored
    where scored.value >= ${range.min}
      and case
        when ${range.max} >= scored.max_value then scored.value <= ${range.max}
        else scored.value < ${range.max}
      end
  `;
};

const metric_range_predicate = (range: RequestMetricRange | undefined): SQL =>
  range === undefined ? sql.empty() : sql` and q.trace_id in (${requests_in_metric_range(range)})`;

// Half-open [from, to), so two days asked for back to back never share a request.
const created_range_predicate = (filters: RequestFilters): SQL => {
  const from =
    filters.created_from === undefined
      ? sql.empty()
      : sql` and ${sql.raw(REQUEST_CREATED_AT)} >= ${filters.created_from}::timestamptz`;
  const to =
    filters.created_to === undefined
      ? sql.empty()
      : sql` and ${sql.raw(REQUEST_CREATED_AT)} < ${filters.created_to}::timestamptz`;
  return sql`${from}${to}`;
};

const filter_predicates = (filters: RequestFilters): SQL =>
  sql`${metric_range_predicate(filters.range)}${status_predicate(filters.status)}${created_range_predicate(filters)}`;

const SORT_ORDER: Record<RequestSort, string> = {
  created_at: 'q.first_start',
  total_cost: 'q.total_cost',
  token_count: 'q.token_count',
  duration_ms: REQUEST_DURATION_MS,
  error_count: 'q.error_count',
};

const order_by = (sort: RequestSort, order: SortDirection): string => {
  const primary = `${SORT_ORDER[sort]} ${order}`;
  return sort === 'created_at'
    ? `${primary}, q.trace_id desc`
    : `${primary}, q.first_start desc, q.trace_id desc`;
};

/** Stored as text: what parses ships as the object it is, anything else as the string it was. */
function payload(value: string | null): unknown {
  if (value === null) return null;
  try {
    return JSON.parse(value) as unknown;
  } catch {
    return value;
  }
}

export const requests_repo = {
  /** One page and the `total` of the same filtered set, read off one scan of the range. */
  async page_by_workflow(
    workflow_id: string,
    page: RequestPage
  ): Promise<Pick<RequestList, 'total' | 'items'>> {
    const rows = await db.execute(sql`
      with scoped as (${workflowRequestSpans(workflow_id, page)}),
      ${sql.raw(REQUESTS_CTE)},
      matched as (
        select q.* from requests q
        where true${filter_predicates(page)}
      ),
      page as (
        select ${sql.raw(REQUEST_COLUMNS)},
          row_number() over (order by ${sql.raw(order_by(page.sort, page.order))}) as position
        from matched q
        order by position
        limit ${page.limit} offset ${page.offset}
      )
      select
        (select count(*)::int from matched) as total,
        coalesce(
          (select json_agg(to_jsonb(p) - 'position' order by p.position) from page p),
          '[]'::json
        ) as items
    `);
    return (rows as unknown as [Pick<RequestList, 'total' | 'items'>])[0];
  },

  /** The request reads whole wherever it started; only its medians come from `range`. */
  async trace_by_workflow(
    workflow_id: string,
    session_id: string,
    range: TimeRange
  ): Promise<RequestTrace | null> {
    const rows = await db.execute(sql`
      with scoped as (
        select s.* from (${allWorkflowSpans(workflow_id)}) s where s.trace_id = ${session_id}
      ),
      ${sql.raw(REQUESTS_CTE)},
      -- Billed requests only: one that never priced itself contributes a $0 that drags the
      -- reference below every request a reader could compare against.
      workflow_requests as (
        select
          coalesce(sum(${sql.raw(spanTotalTokens('s'))}), 0)::float8 as token_count,
          sum(${sql.raw(spanCost('s'))}) as total_cost,
          coalesce(sum(${sql.raw(spanServerCost('s'))}), 0) as harness_cost
        from (${workflowRequestSpans(workflow_id, range)}) s
        group by s.trace_id
        having sum(${sql.raw(spanCost('s'))}) > 0
      ),
      medians as (
        select
          percentile_cont(0.5) within group (order by m.token_count)::float8 as median_token_count,
          percentile_cont(0.5) within group (order by m.total_cost)::numeric(20, 10) as median_cost,
          percentile_cont(0.5) within group (order by m.harness_cost)
            ::numeric(20, 10) as median_harness_cost
        from workflow_requests m
      ),
      block_rows as (
        select
          s.span_id as future_id,
          s.name as label,
          (case when ${sql.raw(isModelSpan('s'))} then 'model' else 'harness' end) as kind,
          ${sql.raw(spanModel('s'))} as model,
          ${sql.raw(spanPromptName('s'))} as prompt_name,
          ${sql.raw(spanPromptVersion('s'))} as prompt_version,
          round((s.start_time_unix_nano - min(s.start_time_unix_nano) over ()) / 1e6)::float8
            as started_offset_ms,
          round(${sql.raw(spanDurationMs('s'))})::float8 as execution_time_ms,
          coalesce(${sql.raw(spanInputTokens('s'))}, 0)::float8 as input_token_count,
          coalesce(${sql.raw(spanOutputTokens('s'))}, 0)::float8 as output_token_count,
          coalesce(${sql.raw(spanCost('s'))}, 0)::numeric(20, 10)::text as total_cost,
          coalesce(${sql.raw(spanErrorCount('s'))}, 0)::float8 as errors,
          ${sql.raw(spanFailed('s'))} as failed,
          ${sql.raw(spanErrorType('s'))} as error_name,
          s.status_message as error_message,
          ${sql.raw(spanInput('s'))} as input,
          ${sql.raw(spanOutput('s'))} as output,
          s.start_time_unix_nano,
          s.end_time_unix_nano
        from scoped s
      )
      select ${sql.raw(REQUEST_COLUMNS)},
        m.median_cost::text as median_cost,
        m.median_harness_cost::text as median_harness_cost,
        m.median_token_count,
        -- A zero median is a real reference but supports no multiple, so the ratio alone is null.
        (q.total_cost / nullif(m.median_cost, 0))::float8 as cost_vs_median,
        (q.harness_cost / nullif(m.median_harness_cost, 0))::float8 as harness_cost_vs_median,
        (q.token_count / nullif(m.median_token_count, 0))::float8 as token_count_vs_median,
        (
          select b.input from block_rows b
          where b.input is not null
          order by b.start_time_unix_nano, b.future_id
          limit 1
        ) as input,
        (
          select b.output from block_rows b
          where b.output is not null
          order by b.end_time_unix_nano desc, b.future_id desc
          limit 1
        ) as output,
        coalesce((
          select json_agg(json_build_object(
            'future_id', b.future_id,
            'label', b.label,
            'kind', b.kind,
            'model', b.model,
            'prompt_name', b.prompt_name,
            'prompt_version', b.prompt_version,
            'started_offset_ms', b.started_offset_ms,
            'execution_time_ms', b.execution_time_ms,
            'input_token_count', b.input_token_count,
            'output_token_count', b.output_token_count,
            'total_cost', b.total_cost,
            'errors', b.errors,
            'failed', b.failed,
            'error_name', b.error_name,
            'error_message', b.error_message
          ) order by b.start_time_unix_nano, b.future_id)
          from block_rows b
        ), '[]'::json) as blocks
      from requests q
      cross join medians m
    `);

    const row = (
      rows as unknown as [
        | (Omit<RequestTrace, 'input' | 'output' | 'blocks'> & {
            blocks: (Omit<RequestTraceBlock, 'error_name'> & { error_name: string | null })[];
            input: string | null;
            output: string | null;
          })
        | undefined,
      ]
    )[0];
    if (!row) return null;

    return {
      ...row,
      workflow_id,
      input: payload(row.input),
      output: payload(row.output),
      blocks: row.blocks.map((block) => ({
        ...block,
        error_name: FailureCodeSchema.safeParse(block.error_name).data ?? null,
      })),
    };
  },

  /** The workflow's futures that finished after `finished_after` (Unix ms). Spans without a
   * replica were sent in over OTLP, not run as futures, and are left out. */
  async finished_futures(workflow_id: string, finished_after: number): Promise<Future[]> {
    const rows = await db.execute(sql`
      select
        s.span_id as id,
        s.parent_span_id as parent_id,
        s.name as function,
        (s.start_time_unix_nano / 1e6)::float8 as started_at,
        (s.end_time_unix_nano / 1e6)::float8 as finished_at,
        ${sql.raw(spanFailed('s'))} as failed,
        ${sql.raw(spanModel('s'))} as model,
        ${sql.raw(spanInputTokens('s'))}::float8 as input_tokens,
        ${sql.raw(spanOutputTokens('s'))}::float8 as output_tokens,
        ${sql.raw(spanCacheReadTokens('s'))}::float8 as cache_read_input_tokens,
        ${sql.raw(spanProvider('s'))} as provider,
        ${sql.raw(spanCost('s'))}::float8 as cost
      from (${allWorkflowSpans(workflow_id)}) s
      where s.end_time_unix_nano > (${finished_after}::float8 * 1e6)::bigint
        and ${sql.raw(spanReplicaId('s'))} is not null
    `);
    return rows as unknown as Future[];
  },
};
