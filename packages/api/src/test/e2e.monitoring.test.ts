// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { beforeAll, beforeEach, describe, expect, test } from 'bun:test';
import { sql } from 'drizzle-orm';
import type { SQL } from 'drizzle-orm';

import { db } from '@api/db/client';
import { GEN_AI, RUNTIME_ATTRIBUTES } from '@api/modules/metrics/metrics.contract';
import {
  replicas_sql,
  resource_utilization_sql,
  series_sql,
} from '@api/modules/monitoring/monitoring.repo';
import {
  AGENT_DRAINING_METRIC,
  AGENT_UP_METRIC,
  MACHINE_UTILIZATION_METRICS,
  QUEUE_LENGTH_METRIC,
  REPLICA_UP_SECONDS,
  REQUESTS_COMPLETED_METRIC,
  REQUESTS_STARTED_METRIC,
  SATURATION_METRIC,
} from '@api/modules/monitoring/monitoring.signals';
import {
  RESOURCE_WORKFLOW_ATTRIBUTE,
  STATUS_CODE,
  WORKFLOW_ID_ATTRIBUTE,
} from '@api/modules/telemetry/telemetry.contract';
import { ROLLUP_SECONDS } from '@api/modules/telemetry/telemetry.rollup';
import { otelLogs, otelMetrics, otelSpans } from '@api/modules/telemetry/telemetry.schema';
import type { MonitoringGrid, MonitoringLogsQuery } from '@api/modules/monitoring/monitoring.types';
import { config } from '@core/env';

import { group_workflow, setupE2ETests } from './e2e.setup';
import {
  reset_controller,
  seed_endpoint,
  seed_running_workflow,
  seed_webhooks,
} from './redis-test.utils';
import {
  encode_metrics_export,
  metrics_export,
  post_otlp,
  write_workflow_span,
} from './telemetry-test.utils';
import {
  bearer,
  create_test_workflow,
  create_test_workflow_group,
  TEST_API_KEY,
} from './workflow-test.utils';

setupE2ETests();

const NANOS_PER_MS = 1_000_000n;
const HOUR_MS = 60 * 60 * 1000;
const DAY_MS = 24 * HOUR_MS;

// One frozen reference time, so every fixture's offset is exact relative to the others.
const BASE_MS = Date.now();
const RANGE_END_MS = Math.ceil(BASE_MS / HOUR_MS) * HOUR_MS;

const range_days = (days: number) => ({
  from: new Date(RANGE_END_MS - days * DAY_MS).toISOString(),
  to: new Date(RANGE_END_MS).toISOString(),
});

const ONE_DAY_RANGE = range_days(1);
const SEVEN_DAY_RANGE = range_days(7);

// An hour-aligned base for fixtures that need an absolute, bucket-aligned time: recent enough that
// the retention prune the API runs at startup never reaches it.
const ALIGNED_BASE_MS = Math.floor(BASE_MS / HOUR_MS) * HOUR_MS - 12 * HOUR_MS;

const nanos_ago = (ms_ago: number): bigint => BigInt(BASE_MS - Math.round(ms_ago)) * NANOS_PER_MS;

/** The second-precision UTC stamp the monitoring rows carry in `at`. */
const at_ago = (ms_ago: number): string =>
  `${new Date(BASE_MS - Math.round(ms_ago)).toISOString().slice(0, 19)}Z`;

interface SpanFixture {
  readonly span_id: string;
  readonly trace_id: string;
  readonly ms_ago: number;
  readonly duration_ms: number;
  readonly name?: string;
  readonly parent_span_id?: string;
  readonly failed?: boolean;
  readonly status_message?: string;
  readonly attributes?: Record<string, unknown>;
  readonly input?: string;
  readonly output?: string;
}

const span_attributes = (workflow_id: string, span: SpanFixture): Record<string, unknown> => ({
  [WORKFLOW_ID_ATTRIBUTE]: workflow_id,
  ...span.attributes,
});

async function write_span(workflow_id: string, span: SpanFixture): Promise<void> {
  const start = nanos_ago(span.ms_ago);
  await db.insert(otelSpans).values({
    span_id: span.span_id,
    trace_id: span.trace_id,
    parent_span_id: span.parent_span_id ?? null,
    name: span.name ?? span.span_id,
    status_code: span.failed === true ? STATUS_CODE.ERROR : STATUS_CODE.UNSET,
    status_message: span.status_message ?? null,
    start_time_unix_nano: start,
    end_time_unix_nano: start + BigInt(span.duration_ms) * NANOS_PER_MS,
    attributes: span_attributes(workflow_id, span),
    input: span.input ?? null,
    output: span.output ?? null,
  });
}

const METRIC_SCOPE = 'canyonos.test.monitoring';

interface MetricFixture {
  readonly metric_name: string;
  readonly ms_ago: number;
  readonly value: number;
  readonly host?: string;
  readonly service_name?: string;
}

interface GaugeReading {
  readonly workflow_id: string;
  readonly metric_name: string;
  readonly time_unix_nano: bigint;
  readonly value: number;
  readonly service_name: string;
  readonly host?: string;
}

// Through the ingest endpoint, so a reading lands in the raw rows and the five-minute rollups alike.
async function ingest_gauge(reading: GaugeReading): Promise<void> {
  const gauge = {
    name: reading.metric_name,
    gauge: {
      dataPoints: [{ timeUnixNano: String(reading.time_unix_nano), asDouble: reading.value }],
    },
  };
  // Machine readings are their workflow group's, which has the workflow's id in these tests.
  const response = await post_otlp(
    reading.workflow_id,
    'metrics',
    encode_metrics_export(
      metrics_export(reading.workflow_id, reading.service_name, METRIC_SCOPE, [gauge], {
        [RESOURCE_WORKFLOW_ATTRIBUTE]: reading.workflow_id,
        ...(reading.host === undefined ? {} : { 'host.name': reading.host }),
      })
    )
  );
  expect(response.status).toBe(200);
}

async function write_metric(workflow_id: string, metric: MetricFixture): Promise<void> {
  await ingest_gauge({
    workflow_id,
    metric_name: metric.metric_name,
    time_unix_nano: nanos_ago(metric.ms_ago),
    value: metric.value,
    service_name: metric.service_name ?? 'canyonos-node',
    host: metric.host,
  });
}

interface LogFixture {
  readonly ms_ago: number;
  readonly body: string;
  /** Null writes a log that names no workflow in its resource. */
  readonly workflow_id: string | null;
  readonly severity_text?: string;
  readonly severity_number?: number;
  readonly service_name?: string;
  readonly trace_id?: string;
  readonly span_id?: string;
  readonly attributes?: Record<string, unknown>;
}

async function write_log(log: LogFixture): Promise<void> {
  const at = nanos_ago(log.ms_ago);
  await db.insert(otelLogs).values({
    service_name: log.service_name ?? null,
    resource_attributes:
      log.workflow_id === null ? {} : { [RESOURCE_WORKFLOW_ATTRIBUTE]: log.workflow_id },
    time_unix_nano: at,
    observed_time_unix_nano: at,
    severity_text: log.severity_text ?? null,
    severity_number: log.severity_number ?? null,
    body: log.body,
    trace_id: log.trace_id ?? null,
    span_id: log.span_id ?? null,
    attributes: log.attributes ?? {},
  });
}

/** Index of the grid bucket a fixture written `ms_ago` falls in. */
function bucket_of(grid: MonitoringGrid, ms_ago: number): number {
  const at = BASE_MS - ms_ago;
  const index = grid.bucket_start_ats.findIndex((start_at) => {
    const start = Date.parse(start_at);
    return at >= start && at < start + grid.bucket_seconds * 1000;
  });
  if (index === -1) throw new Error(`No bucket covers ${ms_ago}ms ago`);
  return index;
}

/** A grid-long series that is `fill` everywhere except the given buckets. */
function grid_values(
  grid: MonitoringGrid,
  fill: number | null,
  points: readonly [ms_ago: number, value: number][]
): (number | null)[] {
  const values: (number | null)[] = grid.bucket_start_ats.map(() => fill);
  for (const [ms_ago, value] of points) values[bucket_of(grid, ms_ago)] = value;
  return values;
}

async function create_workflow(
  token: string,
  name = 'Monitoring Workflow'
): Promise<{ workflow_id: string }> {
  return create_test_workflow({ name });
}

interface PlanNode {
  readonly 'Relation Name'?: string;
  readonly 'Index Name'?: string;
  readonly 'Index Cond'?: string;
  readonly Plans?: readonly PlanNode[];
}

const plan_nodes = (node: PlanNode): PlanNode[] => [
  node,
  ...(node.Plans ?? []).flatMap(plan_nodes),
];

// On a test-sized table the planner seq-scans whatever the predicate, so forbid it: a plan
// that still seq-scans has no usable index for the statement.
async function explain_without_seqscan(statement: SQL): Promise<PlanNode> {
  const rows = await db.transaction(async (tx) => {
    await tx.execute(sql`set local enable_seqscan = off`);
    return tx.execute(sql`explain (format json) ${statement}`);
  });
  return (rows as unknown as { 'QUERY PLAN': [{ Plan: PlanNode }] }[])[0]!['QUERY PLAN'][0].Plan;
}

/**
 * Each scan of `table` with the index it goes through and the condition that bounds it. A bitmap
 * scan keeps both on its child index scans, so they are read from the scan's subtree; a scan that
 * uses no index has neither.
 */
const table_scans = (plan: PlanNode, table: string) =>
  plan_nodes(plan)
    .filter((node) => node['Relation Name'] === table)
    .map((scan) => {
      const index_scans = plan_nodes(scan).filter((node) => node['Index Name'] !== undefined);
      return {
        index: index_scans.map((node) => node['Index Name']).join(' & ') || null,
        cond: index_scans.map((node) => node['Index Cond'] ?? '').join(' AND ') || null,
      };
    });

const SECONDS_PER_HOUR = 3600;

let token: string;

beforeAll(async () => {
  token = TEST_API_KEY;
});

describe('GET /v1/workflow-groups/:workflow_group_id/workflows/:workflow_id/monitoring/series', () => {
  let workflow_id: string;
  let foreign_id: string;

  /**
   * Fixture (1d grid):
   * - 2.5h ago: trace `ser-a` (two failed spans, 1000ms wall clock) and `ser-b` (3000ms, ok).
   * - 5.5h ago: trace `ser-c` (500ms, ok).
   * - 2.5h ago: CPU readings 40 and 60 for this workflow; a memory reading that is not CPU.
   * - The foreign workflow has a span and a CPU reading in the same bucket.
   */
  beforeAll(async () => {
    ({ workflow_id } = await create_workflow(token));
    ({ workflow_id: foreign_id } = await create_workflow(token, 'Foreign Monitoring'));

    await write_span(workflow_id, {
      span_id: 'ser-a-root',
      trace_id: 'ser-a',
      ms_ago: 2.5 * HOUR_MS,
      duration_ms: 1000,
      failed: true,
    });
    await write_span(workflow_id, {
      span_id: 'ser-a-child',
      trace_id: 'ser-a',
      parent_span_id: 'ser-a-root',
      ms_ago: 2.5 * HOUR_MS - 200,
      duration_ms: 800,
      failed: true,
    });
    await write_span(workflow_id, {
      span_id: 'ser-b',
      trace_id: 'ser-b',
      ms_ago: 2.5 * HOUR_MS,
      duration_ms: 3000,
    });
    await write_span(workflow_id, {
      span_id: 'ser-c',
      trace_id: 'ser-c',
      ms_ago: 5.5 * HOUR_MS,
      duration_ms: 500,
    });
    await write_metric(workflow_id, {
      metric_name: MACHINE_UTILIZATION_METRICS.cpu,
      ms_ago: 2.5 * HOUR_MS,
      value: 40,
    });
    await write_metric(workflow_id, {
      metric_name: MACHINE_UTILIZATION_METRICS.cpu,
      ms_ago: 2.5 * HOUR_MS - 1000,
      value: 60,
    });
    await write_metric(workflow_id, {
      metric_name: MACHINE_UTILIZATION_METRICS.memory,
      ms_ago: 2.5 * HOUR_MS,
      value: 99,
    });

    await write_span(foreign_id, {
      span_id: 'ser-foreign',
      trace_id: 'ser-foreign',
      ms_ago: 2.5 * HOUR_MS,
      duration_ms: 9000,
      failed: true,
    });
    await write_metric(foreign_id, {
      metric_name: MACHINE_UTILIZATION_METRICS.cpu,
      ms_ago: 2.5 * HOUR_MS,
      value: 100,
    });
  });

  test('the four golden signals on one 24-hour grid, scoped to the workflow', async () => {
    const res = await group_workflow(workflow_id).monitoring.series.get({
      $headers: bearer(token),
      $query: ONE_DAY_RANGE,
    });
    expect(res.error).toBeNull();
    const grid = res.data!;
    const recent = 2.5 * HOUR_MS;
    const older = 5.5 * HOUR_MS;

    expect(res.data).toEqual({
      workflow_id,
      ...ONE_DAY_RANGE,
      bucket_seconds: SECONDS_PER_HOUR,
      bucket_start_ats: grid.bucket_start_ats,
      series: [
        {
          signal: 'traffic',
          unit: 'requests',
          kind: 'flow',
          values: grid_values(grid, 0, [
            [recent, 2],
            [older, 1],
          ]),
          average: 3 / 24,
          peak: 2,
          latest: 0,
          samples: 24,
        },
        {
          // `ser-a` failed in both of its spans and still counts once.
          signal: 'errors',
          unit: 'requests',
          kind: 'flow',
          values: grid_values(grid, 0, [[recent, 1]]),
          average: 1 / 24,
          peak: 1,
          latest: 0,
          samples: 24,
        },
        {
          // p95 over the traces' wall clocks (1000ms and 3000ms), not over the three spans.
          signal: 'latency',
          unit: 'ms',
          kind: 'stock',
          values: grid_values(grid, null, [
            [recent, 2900],
            [older, 500],
          ]),
          average: 1700,
          peak: 2900,
          latest: 2900,
          samples: 2,
        },
        {
          signal: 'saturation',
          unit: 'percent',
          kind: 'stock',
          values: grid_values(grid, null, [[recent, 50]]),
          average: 50,
          peak: 50,
          latest: 50,
          samples: 1,
        },
      ],
    });
  });

  test('the grid is 24 hourly buckets ending on the current hour', async () => {
    const res = await group_workflow(workflow_id).monitoring.series.get({
      $headers: bearer(token),
      $query: ONE_DAY_RANGE,
    });
    const starts = res.data!.bucket_start_ats.map((start_at) => Date.parse(start_at));

    expect(starts).toHaveLength(24);
    for (let i = 1; i < starts.length; i++) {
      expect(starts[i]! - starts[i - 1]!).toBe(HOUR_MS);
    }
    expect(starts.at(-1)).toBe(Math.floor(Date.now() / HOUR_MS) * HOUR_MS);
  });

  test('longer ranges use the shared bucket grid', async () => {
    const ranges = [
      { range: range_days(7), bucket_seconds: 6 * SECONDS_PER_HOUR },
      { range: range_days(30), bucket_seconds: DAY_MS / 1000 },
      { range: range_days(90), bucket_seconds: (3 * DAY_MS) / 1000 },
    ];
    for (const { range, bucket_seconds } of ranges) {
      const res = await group_workflow(workflow_id).monitoring.series.get({
        $headers: bearer(token),
        $query: range,
      });
      expect(res.error).toBeNull();
      expect(res.data).toMatchObject(range);
      expect(res.data!.bucket_seconds).toBe(bucket_seconds);
      for (const series of res.data!.series) {
        expect(series.values).toHaveLength(res.data!.bucket_start_ats.length);
      }
    }
  });

  test("daily buckets sit on the given zone's midnights", async () => {
    const time_zone = 'Asia/Kolkata';
    const local_time = new Intl.DateTimeFormat('en-US', {
      timeZone: time_zone,
      hour: 'numeric',
      minute: 'numeric',
      hourCycle: 'h23',
    });
    const res = await group_workflow(workflow_id).monitoring.series.get({
      $headers: bearer(token),
      $query: { ...range_days(30), time_zone },
    });
    expect(res.error).toBeNull();
    for (const start_at of res.data!.bucket_start_ats) {
      expect(local_time.format(new Date(start_at))).toBe('00:00');
    }
  });

  test('a zone ICU accepts but Postgres rejects is a 422, not a 500', async () => {
    const res = await group_workflow(workflow_id).monitoring.series.get({
      $headers: bearer(token),
      $query: { ...range_days(30), time_zone: '-0800' },
    });
    expect(res.error?.status as number).toBe(422);
  });

  test('a workflow with no telemetry has zero flows and unmeasured stocks', async () => {
    const { workflow_id: empty_id } = await create_workflow(token, 'Empty Series');
    const res = await group_workflow(empty_id).monitoring.series.get({
      $headers: bearer(token),
      $query: ONE_DAY_RANGE,
    });
    expect(res.error).toBeNull();

    const zeros = Array.from({ length: 24 }, () => 0);
    const nulls = Array.from({ length: 24 }, () => null);
    const flow = { values: zeros, average: 0, peak: 0, latest: 0, samples: 24 };
    const unmeasured = { values: nulls, average: null, peak: null, latest: null, samples: 0 };
    expect(res.data).toEqual({
      workflow_id: empty_id,
      ...ONE_DAY_RANGE,
      bucket_seconds: SECONDS_PER_HOUR,
      bucket_start_ats: res.data!.bucket_start_ats,
      series: [
        { signal: 'traffic', unit: 'requests', kind: 'flow', ...flow },
        { signal: 'errors', unit: 'requests', kind: 'flow', ...flow },
        { signal: 'latency', unit: 'ms', kind: 'stock', ...unmeasured },
        { signal: 'saturation', unit: 'percent', kind: 'stock', ...unmeasured },
      ],
    });
  });

  test('the foreign workflow sees only its own trace and reading', async () => {
    const res = await group_workflow(foreign_id).monitoring.series.get({
      $headers: bearer(token),
      $query: ONE_DAY_RANGE,
    });
    const by_signal = Object.fromEntries(res.data!.series.map((series) => [series.signal, series]));

    expect(by_signal.traffic!.peak).toBe(1);
    expect(by_signal.errors!.peak).toBe(1);
    expect(by_signal.latency!.peak).toBe(9000);
    expect(by_signal.saturation!.average).toBe(100);
  });

  test('a range whose from is not before its to is rejected by validation (422)', async () => {
    const res = await group_workflow(workflow_id).monitoring.series.get({
      $headers: bearer(token),
      $query: { from: ONE_DAY_RANGE.to, to: ONE_DAY_RANGE.from },
    });
    expect(res.error?.status as number).toBe(422);
  });
});

describe('GET /v1/workflow-groups/:workflow_group_id/workflows/:workflow_id/monitoring/logs', () => {
  let workflow_id: string;
  let foreign_id: string;

  const price_agent = { 'canyonos.agent.name': 'PriceAgent', 'canyonos.replica.id': 'price-0' };

  /**
   * Newest first: `hello` (1h), `boom` (2h, scoped only through its trace), `fatal` (3h),
   * `warn` (4h, no agent attributes), `bare` (5h, no agent and no service). The foreign workflow's
   * log, a log on the foreign trace, and a log from two days ago never show.
   */
  beforeAll(async () => {
    ({ workflow_id } = await create_workflow(token, 'Logs Workflow'));
    ({ workflow_id: foreign_id } = await create_workflow(token, 'Foreign Logs'));

    await write_span(workflow_id, {
      span_id: 'log-span',
      trace_id: 'log-trace',
      ms_ago: 2 * HOUR_MS,
      duration_ms: 100,
    });
    await write_span(foreign_id, {
      span_id: 'log-foreign-span',
      trace_id: 'log-foreign-trace',
      ms_ago: 2 * HOUR_MS,
      duration_ms: 100,
    });

    await write_log({
      workflow_id,
      ms_ago: HOUR_MS,
      body: 'hello',
      severity_text: 'INFO',
      severity_number: 9,
      service_name: 'price-svc',
      attributes: { ...price_agent, 'http.route': '/quote' },
    });
    await write_log({
      workflow_id: null,
      ms_ago: 2 * HOUR_MS,
      body: 'boom',
      severity_text: 'ERROR',
      severity_number: 17,
      trace_id: 'log-trace',
      span_id: 'log-span',
      attributes: {
        'canyonos.agent.name': 'RiskAgent',
        'canyonos.replica.id': 'risk-0',
        'exception.type': 'ValueError',
      },
    });
    await write_log({
      workflow_id,
      ms_ago: 3 * HOUR_MS,
      body: 'fatal',
      severity_text: 'FATAL',
      attributes: { 'canyonos.agent.name': 'PriceAgent', 'canyonos.replica.id': 'price-1' },
    });
    await write_log({
      workflow_id,
      ms_ago: 4 * HOUR_MS,
      body: 'warn',
      severity_text: 'WARN',
      severity_number: 13,
      service_name: 'svc-a',
    });
    await write_log({ workflow_id, ms_ago: 5 * HOUR_MS, body: 'bare' });

    await write_log({ workflow_id: foreign_id, ms_ago: HOUR_MS, body: 'foreign' });
    await write_log({
      workflow_id: null,
      ms_ago: 1.5 * HOUR_MS,
      body: 'foreign trace',
      trace_id: 'log-foreign-trace',
    });
    await write_log({ workflow_id, ms_ago: 2 * DAY_MS, body: 'too old' });
  });

  const read_logs = (query: Partial<MonitoringLogsQuery>, id = workflow_id) =>
    group_workflow(id).monitoring.logs.get({
      $headers: bearer(token),
      $query: { ...ONE_DAY_RANGE, limit: 200, errors_only: false, ...query },
    });

  test('every log of the workflow, newest first, with promoted keys out of attributes', async () => {
    const res = await read_logs({});
    expect(res.error).toBeNull();

    expect(res.data).toEqual({
      workflow_id,
      ...ONE_DAY_RANGE,
      logs: [
        {
          at: at_ago(HOUR_MS),
          severity: 'INFO',
          severity_number: 9,
          agent: 'PriceAgent',
          replica: 'price-0',
          body: 'hello',
          trace_id: null,
          span_id: null,
          attributes: { 'http.route': '/quote' },
        },
        {
          at: at_ago(2 * HOUR_MS),
          severity: 'ERROR',
          severity_number: 17,
          agent: 'RiskAgent',
          replica: 'risk-0',
          body: 'boom',
          trace_id: 'log-trace',
          span_id: 'log-span',
          attributes: { 'exception.type': 'ValueError' },
        },
        {
          at: at_ago(3 * HOUR_MS),
          severity: 'FATAL',
          severity_number: null,
          agent: 'PriceAgent',
          replica: 'price-1',
          body: 'fatal',
          trace_id: null,
          span_id: null,
          attributes: {},
        },
        {
          at: at_ago(4 * HOUR_MS),
          severity: 'WARN',
          severity_number: 13,
          agent: null,
          replica: 'svc-a',
          body: 'warn',
          trace_id: null,
          span_id: null,
          attributes: {},
        },
        {
          at: at_ago(5 * HOUR_MS),
          severity: null,
          severity_number: null,
          agent: null,
          replica: null,
          body: 'bare',
          trace_id: null,
          span_id: null,
          attributes: {},
        },
      ],
    });
  });

  test('limit keeps the newest records', async () => {
    const res = await read_logs({ limit: 2 });
    expect(res.data!.logs.map((log) => log.body)).toEqual(['hello', 'boom']);
  });

  test('errors_only keeps severity 17 and up or ERROR/FATAL text', async () => {
    const res = await read_logs({ errors_only: true });
    expect(res.data!.logs.map((log) => log.body)).toEqual(['boom', 'fatal']);
  });

  test('agent_id and replica filter on the resolved source, and an id of no source keeps none', async () => {
    const price_id = Bun.randomUUIDv5('PriceAgent', workflow_id);
    const by_agent = await read_logs({ agent_id: price_id });
    expect(by_agent.data!.logs.map((log) => log.body)).toEqual(['hello', 'fatal']);

    const by_replica = await read_logs({ agent_id: price_id, replica: 'price-1' });
    expect(by_replica.data!.logs.map((log) => log.body)).toEqual(['fatal']);

    const by_service = await read_logs({ agent_id: Bun.randomUUIDv5('svc-a', workflow_id) });
    expect(by_service.data!.logs.map((log) => log.body)).toEqual(['warn']);

    const unknown = await read_logs({ agent_id: Bun.randomUUIDv5('Ghost', workflow_id) });
    expect(unknown.error).toBeNull();
    expect(unknown.data!.logs).toEqual([]);
  });

  test('the window bounds the records', async () => {
    const res = await read_logs({ ...SEVEN_DAY_RANGE });
    expect(res.data!.logs.map((log) => log.body)).toEqual([
      'hello',
      'boom',
      'fatal',
      'warn',
      'bare',
      'too old',
    ]);
  });

  test('the foreign workflow reads only its own logs', async () => {
    const res = await read_logs({}, foreign_id);
    expect(res.data!.logs.map((log) => log.body)).toEqual(['foreign', 'foreign trace']);
  });

  test('a workflow with no logs returns an empty list', async () => {
    const { workflow_id: empty_id } = await create_workflow(token, 'Empty Logs');
    const res = await read_logs({}, empty_id);
    expect(res.data).toEqual({ workflow_id: empty_id, ...ONE_DAY_RANGE, logs: [] });
  });

  test('a limit outside 1..500 is rejected by validation (422)', async () => {
    expect((await read_logs({ limit: 501 })).error?.status as number).toBe(422);
    expect((await read_logs({ limit: 0 })).error?.status as number).toBe(422);
  });
});

describe('GET /v1/workflow-groups/:workflow_group_id/workflows/:workflow_id/monitoring/logs/sources', () => {
  test('agents with their ids and replicas, both sorted, scoped, with an unknown fallback', async () => {
    const { workflow_id } = await create_workflow(token, 'Sources Workflow');
    const { workflow_id: foreign_id } = await create_workflow(token, 'Foreign Sources');
    const agent = (name: string, id: string) => ({
      'canyonos.agent.name': name,
      'canyonos.replica.id': id,
    });

    await write_log({ workflow_id, ms_ago: HOUR_MS, body: 'a', attributes: agent('Risk', 'r-0') });
    await write_log({ workflow_id, ms_ago: HOUR_MS, body: 'b', attributes: agent('Price', 'p-1') });
    await write_log({ workflow_id, ms_ago: HOUR_MS, body: 'c', attributes: agent('Price', 'p-0') });
    await write_log({ workflow_id, ms_ago: HOUR_MS, body: 'd', attributes: agent('Price', 'p-0') });
    await write_log({
      workflow_id,
      ms_ago: HOUR_MS,
      body: 'e',
      attributes: { 'canyonos.replica.id': 'solo-0' },
    });
    await write_log({ workflow_id, ms_ago: HOUR_MS, body: 'f', service_name: 'svc-a' });
    await write_log({ workflow_id, ms_ago: HOUR_MS, body: 'g' });
    await write_log({
      workflow_id: foreign_id,
      ms_ago: HOUR_MS,
      body: 'x',
      attributes: agent('Foreign', 'f-0'),
    });

    const res = await group_workflow(workflow_id).monitoring.logs.sources.get({
      $headers: bearer(token),
      $query: ONE_DAY_RANGE,
    });
    expect(res.error).toBeNull();
    expect(res.data).toEqual({
      workflow_id,
      ...ONE_DAY_RANGE,
      sources: [
        { agent: 'Price', replicas: ['p-0', 'p-1'] },
        { agent: 'Risk', replicas: ['r-0'] },
        { agent: 'solo-0', replicas: ['solo-0'] },
        { agent: 'svc-a', replicas: ['svc-a'] },
        { agent: 'unknown', replicas: ['unknown'] },
      ].map((source) => ({ agent_id: Bun.randomUUIDv5(source.agent, workflow_id), ...source })),
    });
  });

  test('a workflow with no logs has no sources', async () => {
    const { workflow_id } = await create_workflow(token, 'Empty Sources');
    const res = await group_workflow(workflow_id).monitoring.logs.sources.get({
      $headers: bearer(token),
      $query: SEVEN_DAY_RANGE,
    });
    expect(res.data).toEqual({ workflow_id, ...SEVEN_DAY_RANGE, sources: [] });
  });
});

describe('GET /v1/workflow-groups/:workflow_group_id/workflows/:workflow_id/monitoring/llm', () => {
  let workflow_id: string;

  const first_call_attributes = {
    [GEN_AI.REQUEST_MODEL]: 'gpt-x',
    [RUNTIME_ATTRIBUTES.REPLICA_ID]: 'price-0',
    [GEN_AI.INPUT_TOKENS]: 100,
    [GEN_AI.OUTPUT_TOKENS]: 50,
    [GEN_AI.CACHE_READ_INPUT_TOKENS]: 50,
    [GEN_AI.USAGE_COST]: 0.002,
  };
  const second_call_attributes = { [GEN_AI.REQUEST_MODEL]: 'claude-y' };

  beforeAll(async () => {
    ({ workflow_id } = await create_workflow(token, 'LLM Workflow'));
    const { workflow_id: foreign_id } = await create_workflow(token, 'Foreign LLM');

    await write_span(workflow_id, {
      span_id: 'llm-1',
      trace_id: 'llm-trace-1',
      name: 'quote',
      ms_ago: HOUR_MS,
      duration_ms: 1500,
      attributes: first_call_attributes,
      input: 'price this',
      output: '42',
    });
    await write_span(workflow_id, {
      span_id: 'llm-2',
      trace_id: 'llm-trace-2',
      name: 'assess',
      ms_ago: 2 * HOUR_MS,
      duration_ms: 250,
      failed: true,
      status_message: 'rate limited',
      attributes: second_call_attributes,
    });
    await write_span(workflow_id, {
      span_id: 'llm-harness',
      trace_id: 'llm-trace-1',
      ms_ago: 0.5 * HOUR_MS,
      duration_ms: 10,
    });
    await write_span(foreign_id, {
      span_id: 'llm-foreign',
      trace_id: 'llm-foreign',
      ms_ago: HOUR_MS,
      duration_ms: 10,
      attributes: { [GEN_AI.REQUEST_MODEL]: 'gpt-x' },
    });
  });

  test('only model spans of the workflow, newest first, with usage mapped', async () => {
    const res = await group_workflow(workflow_id).monitoring.llm.get({
      $headers: bearer(token),
      $query: { ...ONE_DAY_RANGE, limit: 200 },
    });
    expect(res.error).toBeNull();
    expect(res.data).toEqual({
      workflow_id,
      ...ONE_DAY_RANGE,
      calls: [
        {
          at: at_ago(HOUR_MS),
          name: 'quote',
          model: 'gpt-x',
          provider: null,
          replica: 'price-0',
          duration_ms: 1500,
          input_tokens: 100,
          output_tokens: 50,
          cache_hit_ratio: 50 / 150,
          cost: 0.002,
          failed: false,
          status_message: null,
          trace_id: 'llm-trace-1',
          span_id: 'llm-1',
          input: 'price this',
          output: '42',
          attributes: { [WORKFLOW_ID_ATTRIBUTE]: workflow_id, ...first_call_attributes },
        },
        {
          at: at_ago(2 * HOUR_MS),
          name: 'assess',
          model: 'claude-y',
          provider: null,
          replica: null,
          duration_ms: 250,
          input_tokens: null,
          output_tokens: null,
          cache_hit_ratio: null,
          cost: null,
          failed: true,
          status_message: 'rate limited',
          trace_id: 'llm-trace-2',
          span_id: 'llm-2',
          input: null,
          output: null,
          attributes: { [WORKFLOW_ID_ATTRIBUTE]: workflow_id, ...second_call_attributes },
        },
      ],
    });
  });

  test('limit keeps the newest calls', async () => {
    const res = await group_workflow(workflow_id).monitoring.llm.get({
      $headers: bearer(token),
      $query: { ...ONE_DAY_RANGE, limit: 1 },
    });
    expect(res.data!.calls.map((call) => call.span_id)).toEqual(['llm-1']);
  });

  test('a workflow with no model spans returns no calls', async () => {
    const { workflow_id: empty_id } = await create_workflow(token, 'Empty LLM');
    const res = await group_workflow(empty_id).monitoring.llm.get({
      $headers: bearer(token),
      $query: { ...ONE_DAY_RANGE, limit: 200 },
    });
    expect(res.data).toEqual({ workflow_id: empty_id, ...ONE_DAY_RANGE, calls: [] });
  });
});

describe('GET /v1/workflow-groups/:workflow_group_id/workflows/:workflow_id/monitoring/traces', () => {
  let workflow_id: string;

  /**
   * `tr-a` (3h): root `handle` 4000ms with a failed `call-llm` at +1000ms and `fetch` at +2000ms.
   * `tr-c` (2h): one span. `tr-b` (1h): one span whose parent id is stored empty.
   */
  beforeAll(async () => {
    ({ workflow_id } = await create_workflow(token, 'Traces Workflow'));
    const { workflow_id: foreign_id } = await create_workflow(token, 'Foreign Traces');
    const replica = (id: string) => ({ [RUNTIME_ATTRIBUTES.REPLICA_ID]: id });
    const start = 3 * HOUR_MS;

    await write_span(workflow_id, {
      span_id: 'tr-a-root',
      trace_id: 'tr-a',
      name: 'handle',
      ms_ago: start,
      duration_ms: 4000,
      attributes: replica('price-0'),
    });
    await write_span(workflow_id, {
      span_id: 'tr-a-llm',
      trace_id: 'tr-a',
      parent_span_id: 'tr-a-root',
      name: 'call-llm',
      ms_ago: start - 1000,
      duration_ms: 1000,
      failed: true,
      status_message: 'llm down',
      attributes: replica('risk-0'),
    });
    await write_span(workflow_id, {
      span_id: 'tr-a-fetch',
      trace_id: 'tr-a',
      parent_span_id: 'tr-a-root',
      name: 'fetch',
      ms_ago: start - 2000,
      duration_ms: 500,
      attributes: replica('price-0'),
    });
    await write_span(workflow_id, {
      span_id: 'tr-c',
      trace_id: 'tr-c',
      name: 'third',
      ms_ago: 2 * HOUR_MS,
      duration_ms: 300,
      attributes: replica('advisor-0'),
    });
    await write_span(workflow_id, {
      span_id: 'tr-b',
      trace_id: 'tr-b',
      parent_span_id: '',
      name: 'other',
      ms_ago: HOUR_MS,
      duration_ms: 200,
    });
    await write_span(foreign_id, {
      span_id: 'tr-foreign',
      trace_id: 'tr-foreign',
      ms_ago: 0.5 * HOUR_MS,
      duration_ms: 100,
    });
  });

  test('traces newest first, each with its spans in start order', async () => {
    const res = await group_workflow(workflow_id).monitoring.traces.get({
      $headers: bearer(token),
      $query: { ...ONE_DAY_RANGE, limit: 200 },
    });
    expect(res.error).toBeNull();
    expect(res.data).toEqual({
      workflow_id,
      ...ONE_DAY_RANGE,
      traces: [
        {
          at: at_ago(HOUR_MS),
          trace_id: 'tr-b',
          name: 'other',
          replicas: [],
          span_count: 1,
          duration_ms: 200,
          failed: false,
          total_cost: null,
          spans: [
            {
              span_id: 'tr-b',
              parent_span_id: null,
              name: 'other',
              replica: null,
              offset_ms: 0,
              duration_ms: 200,
              failed: false,
              status_message: null,
              llm: null,
            },
          ],
        },
        {
          at: at_ago(2 * HOUR_MS),
          trace_id: 'tr-c',
          name: 'third',
          replicas: ['advisor-0'],
          span_count: 1,
          duration_ms: 300,
          failed: false,
          total_cost: null,
          spans: [
            {
              span_id: 'tr-c',
              parent_span_id: null,
              name: 'third',
              replica: 'advisor-0',
              offset_ms: 0,
              duration_ms: 300,
              failed: false,
              status_message: null,
              llm: null,
            },
          ],
        },
        {
          at: at_ago(3 * HOUR_MS),
          trace_id: 'tr-a',
          name: 'handle',
          replicas: ['price-0', 'risk-0'],
          span_count: 3,
          duration_ms: 4000,
          failed: true,
          total_cost: null,
          spans: [
            {
              span_id: 'tr-a-root',
              parent_span_id: null,
              name: 'handle',
              replica: 'price-0',
              offset_ms: 0,
              duration_ms: 4000,
              failed: false,
              status_message: null,
              llm: null,
            },
            {
              span_id: 'tr-a-llm',
              parent_span_id: 'tr-a-root',
              name: 'call-llm',
              replica: 'risk-0',
              offset_ms: 1000,
              duration_ms: 1000,
              failed: true,
              status_message: 'llm down',
              llm: null,
            },
            {
              span_id: 'tr-a-fetch',
              parent_span_id: 'tr-a-root',
              name: 'fetch',
              replica: 'price-0',
              offset_ms: 2000,
              duration_ms: 500,
              failed: false,
              status_message: null,
              llm: null,
            },
          ],
        },
      ],
    });
  });

  test('a model span carries its call details, any other span null, and the trace sums every cost', async () => {
    const { workflow_id: llm_id } = await create_workflow(token, 'Traces LLM');
    await write_span(llm_id, {
      span_id: 'tr-llm-root',
      trace_id: 'tr-llm',
      name: 'Workflow.run',
      ms_ago: HOUR_MS,
      duration_ms: 50,
      attributes: { [GEN_AI.USAGE_COST]: 0.05 },
    });
    await write_span(llm_id, {
      span_id: 'tr-llm-model',
      trace_id: 'tr-llm',
      parent_span_id: 'tr-llm-root',
      name: 'Planner.plan',
      ms_ago: HOUR_MS - 10,
      duration_ms: 30,
      attributes: {
        [GEN_AI.REQUEST_MODEL]: 'claude-test',
        [GEN_AI.PROVIDER_NAME]: 'Cohere',
        [GEN_AI.INPUT_TOKENS]: 120,
        [GEN_AI.OUTPUT_TOKENS]: 30,
        [GEN_AI.USAGE_COST]: 0.25,
      },
      input: 'plan the trip',
      output: 'here is the plan',
    });

    const res = await group_workflow(llm_id).monitoring.traces.get({
      $headers: bearer(token),
      $query: { ...ONE_DAY_RANGE, limit: 200 },
    });

    expect(res.error).toBeNull();
    expect(res.data!.traces[0]!.spans.map(({ name, llm }) => ({ name, llm }))).toEqual([
      { name: 'Workflow.run', llm: null },
      {
        name: 'Planner.plan',
        llm: {
          model: 'claude-test',
          provider: 'Cohere',
          input_tokens: 120,
          output_tokens: 30,
          cost: 0.25,
          input: 'plan the trip',
          output: 'here is the plan',
        },
      },
    ]);
    expect(res.data!.traces[0]!.total_cost).toBeCloseTo(0.3, 10);
  });

  test('a trace whose spans report zero cost totals 0, not null', async () => {
    const { workflow_id: free_id } = await create_workflow(token, 'Traces Zero Cost');
    await write_span(free_id, {
      span_id: 'tr-free',
      trace_id: 'tr-free',
      name: 'free',
      ms_ago: HOUR_MS,
      duration_ms: 10,
      attributes: { [GEN_AI.USAGE_COST]: 0 },
    });

    const res = await group_workflow(free_id).monitoring.traces.get({
      $headers: bearer(token),
      $query: { ...ONE_DAY_RANGE, limit: 200 },
    });

    expect(res.error).toBeNull();
    expect(res.data!.traces[0]!.total_cost).toBe(0);
  });

  test('limit counts traces, not spans', async () => {
    const res = await group_workflow(workflow_id).monitoring.traces.get({
      $headers: bearer(token),
      $query: { ...ONE_DAY_RANGE, limit: 1 },
    });
    expect(res.data!.traces.map((trace) => trace.trace_id)).toEqual(['tr-b']);

    const oldest = await group_workflow(workflow_id).monitoring.traces.get({
      $headers: bearer(token),
      $query: { ...ONE_DAY_RANGE, limit: 3 },
    });
    expect(oldest.data!.traces.at(-1)!.spans).toHaveLength(3);
  });

  test('a workflow with no spans returns no traces', async () => {
    const { workflow_id: empty_id } = await create_workflow(token, 'Empty Traces');
    const res = await group_workflow(empty_id).monitoring.traces.get({
      $headers: bearer(token),
      $query: { ...ONE_DAY_RANGE, limit: 200 },
    });
    expect(res.data).toEqual({ workflow_id: empty_id, ...ONE_DAY_RANGE, traces: [] });
  });
});

describe('GET /v1/workflow-groups/:workflow_group_id/workflows/:workflow_id/monitoring/errors/summary', () => {
  const error_log = (
    workflow_id: string | null,
    body: string,
    attributes: Record<string, unknown>,
    severity: Pick<LogFixture, 'severity_text' | 'severity_number'> = { severity_number: 17 }
  ) => write_log({ workflow_id, ms_ago: HOUR_MS, body, attributes, ...severity });

  test('error logs grouped by exception type and by agent, both sorted', async () => {
    const { workflow_id } = await create_workflow(token, 'Errors Workflow');
    const { workflow_id: foreign_id } = await create_workflow(token, 'Foreign Errors');
    const price = { 'canyonos.agent.name': 'PriceAgent' };
    const risk = { 'canyonos.replica.id': 'risk-0' };

    for (const body of ['v1', 'v2', 'v3']) {
      await error_log(workflow_id, body, { ...price, 'exception.type': 'ValueError' });
    }
    await error_log(workflow_id, 'k', { ...risk, 'exception.type': 'KeyError' });
    await error_log(
      workflow_id,
      't',
      { ...risk, 'exception.type': 'TimeoutError' },
      { severity_text: 'FATAL' }
    );
    await error_log(workflow_id, 'u', {});
    await error_log(workflow_id, 'info', { 'exception.type': 'Ignored' }, { severity_number: 9 });
    await error_log(foreign_id, 'foreign', { 'exception.type': 'ForeignError' });

    const res = await group_workflow(workflow_id).monitoring.errors.summary.get({
      $headers: bearer(token),
      $query: ONE_DAY_RANGE,
    });
    expect(res.error).toBeNull();
    expect(res.data).toEqual({
      workflow_id,
      ...ONE_DAY_RANGE,
      total: 6,
      by_type: [
        { key: 'ValueError', count: 3 },
        { key: 'KeyError', count: 1 },
        { key: 'TimeoutError', count: 1 },
        { key: 'Untyped', count: 1 },
      ],
      by_agent: [
        { key: 'PriceAgent', count: 3 },
        { key: 'risk-0', count: 2 },
        { key: 'unknown', count: 1 },
      ],
    });
  });

  test('each grouping is capped at ten groups while total counts every error', async () => {
    const { workflow_id } = await create_workflow(token, 'Many Errors');
    const types = Array.from({ length: 12 }, (_, i) => `E${String(i + 1).padStart(2, '0')}`);
    for (const type of types) await error_log(workflow_id, type, { 'exception.type': type });

    const res = await group_workflow(workflow_id).monitoring.errors.summary.get({
      $headers: bearer(token),
      $query: ONE_DAY_RANGE,
    });
    expect(res.data!.total).toBe(12);
    expect(res.data!.by_type).toEqual(types.slice(0, 10).map((key) => ({ key, count: 1 })));
    expect(res.data!.by_agent).toEqual([{ key: 'unknown', count: 12 }]);
  });

  test('a workflow with no errors returns an empty summary', async () => {
    const { workflow_id } = await create_workflow(token, 'No Errors');
    const res = await group_workflow(workflow_id).monitoring.errors.summary.get({
      $headers: bearer(token),
      $query: ONE_DAY_RANGE,
    });
    expect(res.data).toEqual({
      workflow_id,
      ...ONE_DAY_RANGE,
      total: 0,
      by_type: [],
      by_agent: [],
    });
  });
});

describe('GET /v1/workflow-groups/:workflow_group_id/workflows/:workflow_id/monitoring/resources', () => {
  /**
   * Machines: `host-b` CPU 80 (1.5h); `host-a` CPU 20 (3.5h) and 40 (1.5h), memory 70 (1.5h);
   * `svc-m` (no host name) disk 10 (1.5h). Agents from span CPU, keyed on the agent that names the
   * span: `Risk` 50 (1.5h); `Price` 25 (2.5h, replica price-0) and 35 (1.5h, replica price-1). The
   * earliest reading is 3.5h ago, so the grid opens there.
   */
  test('machines and agents with their stats on a grid trimmed to the first reading', async () => {
    const { workflow_id } = await create_workflow(token, 'Resources Workflow');
    const { workflow_id: foreign_id } = await create_workflow(token, 'Foreign Resources');
    const { cpu, memory, disk } = MACHINE_UTILIZATION_METRICS;
    const first = 3.5 * HOUR_MS;
    const recent = 1.5 * HOUR_MS;
    const middle = 2.5 * HOUR_MS;

    await write_metric(workflow_id, { metric_name: cpu, ms_ago: first, value: 20, host: 'host-a' });
    await write_metric(workflow_id, {
      metric_name: cpu,
      ms_ago: recent,
      value: 40,
      host: 'host-a',
    });
    await write_metric(workflow_id, {
      metric_name: memory,
      ms_ago: recent,
      value: 70,
      host: 'host-a',
    });
    await write_metric(workflow_id, {
      metric_name: cpu,
      ms_ago: recent,
      value: 80,
      host: 'host-b',
    });
    await write_metric(workflow_id, {
      metric_name: disk,
      ms_ago: recent,
      value: 10,
      service_name: 'svc-m',
    });
    await write_metric(workflow_id, {
      metric_name: 'canyonos.machine.network.utilization',
      ms_ago: recent,
      value: 5,
      host: 'host-a',
    });
    await write_metric(foreign_id, { metric_name: cpu, ms_ago: 5 * HOUR_MS, value: 99 });

    const cpu_span = (
      span_id: string,
      name: string,
      replica_id: string,
      ms_ago: number,
      value: number
    ) =>
      write_span(workflow_id, {
        span_id,
        trace_id: span_id,
        name,
        ms_ago,
        duration_ms: 10,
        attributes: {
          [RUNTIME_ATTRIBUTES.REPLICA_ID]: replica_id,
          [RUNTIME_ATTRIBUTES.CPU_PERCENT]: value,
        },
      });
    await cpu_span('res-price-1', 'Price.quote', 'price-0', middle, 25);
    await cpu_span('res-price-2', 'Price.requote', 'price-1', recent, 35);
    await cpu_span('res-risk-1', 'Risk.assess', 'risk-0', recent, 50);
    await write_span(workflow_id, {
      span_id: 'res-no-cpu',
      trace_id: 'res-no-cpu',
      ms_ago: 5 * HOUR_MS,
      duration_ms: 10,
      attributes: { [RUNTIME_ATTRIBUTES.REPLICA_ID]: 'idle-0' },
    });

    const res = await group_workflow(workflow_id).monitoring.resources.get({
      $headers: bearer(token),
      $query: ONE_DAY_RANGE,
    });
    expect(res.error).toBeNull();
    const grid = res.data!;
    const starts = grid.bucket_start_ats.map((start_at) => Date.parse(start_at));

    expect(bucket_of(grid, first)).toBe(0);
    expect(starts.at(-1)).toBe(Math.floor(Date.now() / HOUR_MS) * HOUR_MS);
    for (let i = 1; i < starts.length; i++) expect(starts[i]! - starts[i - 1]!).toBe(HOUR_MS);

    const series = (
      resource: 'cpu' | 'memory' | 'disk',
      points: [number, number][],
      stats: { average: number; peak: number; latest: number; samples: number }
    ) => ({ resource, values: grid_values(grid, null, points), ...stats });

    expect(res.data).toEqual({
      workflow_id,
      ...ONE_DAY_RANGE,
      bucket_seconds: SECONDS_PER_HOUR,
      bucket_start_ats: grid.bucket_start_ats,
      machines: [
        {
          key: 'host-b',
          series: [
            series('cpu', [[recent, 80]], { average: 80, peak: 80, latest: 80, samples: 1 }),
          ],
        },
        {
          key: 'host-a',
          series: [
            series(
              'cpu',
              [
                [first, 20],
                [recent, 40],
              ],
              { average: 30, peak: 40, latest: 40, samples: 2 }
            ),
            series('memory', [[recent, 70]], { average: 70, peak: 70, latest: 70, samples: 1 }),
          ],
        },
        {
          key: 'svc-m',
          series: [
            series('disk', [[recent, 10]], { average: 10, peak: 10, latest: 10, samples: 1 }),
          ],
        },
      ],
      agents: [
        {
          key: 'Risk',
          series: [
            series('cpu', [[recent, 50]], { average: 50, peak: 50, latest: 50, samples: 1 }),
          ],
        },
        {
          key: 'Price',
          series: [
            series(
              'cpu',
              [
                [middle, 25],
                [recent, 35],
              ],
              { average: 30, peak: 35, latest: 35, samples: 2 }
            ),
          ],
        },
      ],
    });
  });

  test('a workflow with no readings keeps the full grid', async () => {
    const { workflow_id } = await create_workflow(token, 'Empty Resources');
    for (const range of [ONE_DAY_RANGE, SEVEN_DAY_RANGE]) {
      const res = await group_workflow(workflow_id).monitoring.resources.get({
        $headers: bearer(token),
        $query: range,
      });
      expect(res.error).toBeNull();
      expect(res.data).toEqual({
        workflow_id,
        ...range,
        bucket_seconds: res.data!.bucket_seconds,
        bucket_start_ats: res.data!.bucket_start_ats,
        machines: [],
        agents: [],
      });
      expect(res.data!.bucket_start_ats.length).toBeGreaterThan(0);
    }
  });
});

interface ReplicaSample {
  readonly agent: string;
  readonly replica: string | null;
  readonly metric: string;
  readonly value: number;
  readonly ms_ago: number;
}

const sample = (
  agent: string,
  replica: string | null,
  metric: string,
  value: number,
  ms_ago: number
): ReplicaSample => ({ agent, replica, metric, value, ms_ago });

// Replica freshness is judged against now(), not the frozen BASE_MS the other fixtures share.
async function write_replica_samples(
  workflow_id: string,
  samples: readonly ReplicaSample[]
): Promise<void> {
  const now_ms = Date.now();
  await db.insert(otelMetrics).values(
    samples.map(({ agent, replica, metric, value, ms_ago }) => ({
      service_name: agent,
      resource_attributes: {
        [RESOURCE_WORKFLOW_ATTRIBUTE]: workflow_id,
        ...(replica === null ? {} : { 'service.instance.id': replica }),
      },
      metric_name: metric,
      metric_type: 'gauge' as const,
      time_unix_nano: BigInt(now_ms - ms_ago) * NANOS_PER_MS,
      value,
    }))
  );
}

describe('GET /v1/workflow-groups/:workflow_group_id/workflows/:workflow_id/monitoring/replicas', () => {
  test('lists identified replicas whose latest up sample is fresh and 1, with their load and drain state', async () => {
    const { workflow_id } = await create_workflow(token, 'Replicas Workflow');
    const { workflow_id: other_workflow_id } = await create_workflow(token, 'Foreign Replicas');
    const stale_ms = (REPLICA_UP_SECONDS + 30) * 1000;

    await write_replica_samples(workflow_id, [
      sample('Planner', 'planner-0', AGENT_UP_METRIC, 0, 10_000),
      sample('Planner', 'planner-0', AGENT_UP_METRIC, 1, 1_000),
      sample('Planner', 'planner-0', QUEUE_LENGTH_METRIC, 9, 8_000),
      sample('Planner', 'planner-0', QUEUE_LENGTH_METRIC, 3, 1_000),
      sample('Planner', 'planner-0', REQUESTS_STARTED_METRIC, 10, 1_000),
      sample('Planner', 'planner-0', REQUESTS_COMPLETED_METRIC, 7, 1_000),
      sample('Planner', 'planner-stale', AGENT_UP_METRIC, 1, stale_ms),
      sample('Planner', 'planner-down', AGENT_UP_METRIC, 1, 10_000),
      sample('Planner', 'planner-down', AGENT_UP_METRIC, 0, 1_000),
      sample('Planner', null, AGENT_UP_METRIC, 1, 1_000),
      sample('Planner', null, QUEUE_LENGTH_METRIC, 4, 1_000),
      sample('Worker', 'worker-0', AGENT_UP_METRIC, 1, 1_000),
      sample('Worker', 'worker-0', REQUESTS_STARTED_METRIC, 5, 1_000),
      sample('Worker', 'worker-1', AGENT_UP_METRIC, 1, 1_000),
      sample('Worker', 'worker-1', AGENT_DRAINING_METRIC, 0, 8_000),
      sample('Worker', 'worker-1', AGENT_DRAINING_METRIC, 1, 1_000),
    ]);
    await write_replica_samples(other_workflow_id, [
      sample('Planner', 'foreign-0', AGENT_UP_METRIC, 1, 1_000),
    ]);

    const res = await group_workflow(workflow_id).monitoring.replicas.get({
      $headers: bearer(token),
    });

    expect(res.error).toBeNull();
    expect(res.data).toEqual({
      workflow_id,
      replicas: [
        {
          agent: 'Planner',
          replica: 'planner-0',
          queue_length: 3,
          active_requests: 3,
          draining: false,
        },
        {
          agent: 'Worker',
          replica: 'worker-0',
          queue_length: null,
          active_requests: null,
          draining: false,
        },
        {
          agent: 'Worker',
          replica: 'worker-1',
          queue_length: null,
          active_requests: null,
          draining: true,
        },
      ],
    });
  });

  test('a workflow with no replica samples lists no replicas', async () => {
    const { workflow_id } = await create_workflow(token, 'Empty Replicas');

    const res = await group_workflow(workflow_id).monitoring.replicas.get({
      $headers: bearer(token),
    });

    expect(res.error).toBeNull();
    expect(res.data).toEqual({ workflow_id, replicas: [] });
  });
});

// Which index of a table wins depends on its statistics, which other tests' rows shift, so these
// pin only that the scan goes through an index bounded by the time range.
describe('monitoring metric reads use their indexes', () => {
  test('replicas reads otel_metrics through its index', async () => {
    const { workflow_id } = await create_workflow(token, 'Indexed Replicas');
    await write_replica_samples(workflow_id, [
      sample('Planner', 'planner-0', AGENT_UP_METRIC, 1, 1_000),
    ]);

    const plan = await explain_without_seqscan(replicas_sql(workflow_id));

    expect(table_scans(plan, 'otel_metrics')).toEqual([
      { index: expect.any(String), cond: expect.stringContaining('(time_unix_nano >=') },
    ]);
  });

  test('series and resources read rollups through their index', async () => {
    const { workflow_id } = await create_workflow(token, 'Indexed Rollups');

    for (const statement of [
      series_sql(workflow_id, ONE_DAY_RANGE),
      resource_utilization_sql(workflow_id, ONE_DAY_RANGE),
    ]) {
      const plan = await explain_without_seqscan(statement);

      expect(table_scans(plan, 'otel_metrics')).toEqual([]);
      expect(table_scans(plan, 'otel_metric_rollups')).toEqual([
        {
          index: expect.any(String),
          cond: expect.stringContaining('(bucket_start_unix_nano >='),
        },
      ]);
    }
  });

  test('series and resources on a one-minute grid read raw ticks through their index', async () => {
    const { workflow_id } = await create_workflow(token, 'Indexed Raw Reads');
    const range = {
      from: new Date(RANGE_END_MS - 15 * 60_000).toISOString(),
      to: new Date(RANGE_END_MS).toISOString(),
    };

    for (const statement of [
      series_sql(workflow_id, range),
      resource_utilization_sql(workflow_id, range),
    ]) {
      const plan = await explain_without_seqscan(statement);

      expect(table_scans(plan, 'otel_metric_rollups')).toEqual([]);
      expect(table_scans(plan, 'otel_metrics')).toEqual([
        { index: expect.any(String), cond: expect.stringContaining('(time_unix_nano >=') },
      ]);
    }
  });
});

describe('metric reads after raw retention', () => {
  const host = 'box-r';
  const rollup_ms = ROLLUP_SECONDS * 1000;
  const six_hours_ms = 6 * HOUR_MS;
  // Two days back, past the one day of raw ticks kept here, in one bucket of the 7-day grid: two
  // readings in one five-minute bucket and one in the next, so the rollup rows weigh differently
  // and the peak is not the latest reading.
  const bucket_ms = Math.floor((BASE_MS - 2 * DAY_MS) / six_hours_ms) * six_hours_ms + HOUR_MS;
  const readings: readonly [ms_ago: number, value: number][] = [
    [BASE_MS - (bucket_ms + 60_000), 60],
    [BASE_MS - (bucket_ms + 120_000), 40],
    [BASE_MS - (bucket_ms + rollup_ms + 60_000), 10],
  ];
  const first_ms_ago = readings[0]![0];
  const weighted_average = (60 + 40 + 10) / 3;

  let workflow_id: string;

  beforeAll(async () => {
    ({ workflow_id } = await create_workflow(token, 'Retained Monitoring'));
    for (const [ms_ago, value] of readings)
      await write_metric(workflow_id, { metric_name: SATURATION_METRIC, ms_ago, value, host });

    // What the retention prune does, scoped to this workflow: the shared database has other tests' ticks.
    const deleted = await db.execute(sql`
      delete from ${otelMetrics}
      where (resource_attributes ->> ${RESOURCE_WORKFLOW_ATTRIBUTE}) = ${workflow_id}
        and time_unix_nano < ${nanos_ago(DAY_MS)}
    `);
    expect(deleted.count).toBe(readings.length);
  });

  test('series and resources on a 7-day range still show the readings', async () => {
    const series = await group_workflow(workflow_id).monitoring.series.get({
      $headers: bearer(token),
      $query: SEVEN_DAY_RANGE,
    });
    expect(series.error).toBeNull();
    const saturation = series.data!.series.find((entry) => entry.signal === 'saturation')!;
    expect(saturation.values).toEqual(
      grid_values(series.data!, null, [[first_ms_ago, weighted_average]])
    );

    const resources = await group_workflow(workflow_id).monitoring.resources.get({
      $headers: bearer(token),
      $query: SEVEN_DAY_RANGE,
    });
    expect(resources.error).toBeNull();
    expect(resources.data!.machines).toEqual([
      {
        key: host,
        series: [
          {
            resource: 'cpu',
            values: grid_values(resources.data!, null, [[first_ms_ago, weighted_average]]),
            average: weighted_average,
            peak: 60,
            latest: 10,
            samples: 3,
          },
        ],
      },
    ]);
  });

  test('a 15-minute range over that period is empty', async () => {
    const range = {
      from: new Date(bucket_ms).toISOString(),
      to: new Date(bucket_ms + 15 * 60_000).toISOString(),
    };

    const series = await group_workflow(workflow_id).monitoring.series.get({
      $headers: bearer(token),
      $query: range,
    });
    expect(series.error).toBeNull();
    expect(series.data!.bucket_seconds).toBe(60);
    const saturation = series.data!.series.find((entry) => entry.signal === 'saturation')!;
    expect(saturation.values).toEqual(Array.from({ length: 15 }, () => null));

    const resources = await group_workflow(workflow_id).monitoring.resources.get({
      $headers: bearer(token),
      $query: range,
    });
    expect(resources.error).toBeNull();
    expect(resources.data!.machines).toEqual([]);
  });
});

test('an unaligned from counts the five-minute bucket that contains it', async () => {
  const { workflow_id } = await create_workflow(token, 'Unaligned Monitoring');
  const base_ms = ALIGNED_BASE_MS;
  const from_ms = base_ms + 150_000;
  const range = {
    from: new Date(from_ms).toISOString(),
    to: new Date(from_ms + 6 * HOUR_MS).toISOString(),
  };
  for (const [minute, value] of [
    [1, 20],
    [3, 40],
  ] as const) {
    await ingest_gauge({
      workflow_id,
      metric_name: SATURATION_METRIC,
      time_unix_nano: BigInt(base_ms + minute * 60_000) * NANOS_PER_MS,
      value,
      service_name: 'host',
      host: 'box-u',
    });
  }

  const series = await group_workflow(workflow_id).monitoring.series.get({
    $headers: bearer(token),
    $query: range,
  });
  expect(series.error).toBeNull();
  expect(series.data!.bucket_seconds).toBe(15 * 60);
  expect(Date.parse(series.data!.bucket_start_ats[0]!)).toBe(base_ms);
  const saturation = series.data!.series.find((entry) => entry.signal === 'saturation')!;
  expect(saturation.values[0]).toBe(30);

  const resources = await group_workflow(workflow_id).monitoring.resources.get({
    $headers: bearer(token),
    $query: range,
  });
  expect(resources.error).toBeNull();
  const cpu = resources.data!.machines[0]!.series[0]!;
  expect(cpu).toMatchObject({ resource: 'cpu', average: 30, samples: 2 });
  expect(cpu.values[0]).toBe(30);
});

// The grid's last bucket opens six hours after the base and `to` falls inside the rollup bucket
// that opens five minutes later, so a reading after `to` in that rollup bucket shares the last
// grid bucket with one before it.
test('an unaligned to counts the five-minute bucket that contains it', async () => {
  const { workflow_id } = await create_workflow(token, 'Unaligned To Monitoring');
  const base_ms = ALIGNED_BASE_MS;
  const to_ms = base_ms + 6 * HOUR_MS + 450_000;
  const range = {
    from: new Date(to_ms - 6 * HOUR_MS).toISOString(),
    to: new Date(to_ms).toISOString(),
  };
  for (const [minute, value] of [
    [363, 20],
    [368, 80],
  ] as const) {
    await ingest_gauge({
      workflow_id,
      metric_name: SATURATION_METRIC,
      time_unix_nano: BigInt(base_ms + minute * 60_000) * NANOS_PER_MS,
      value,
      service_name: 'host',
      host: 'box-t',
    });
  }

  const series = await group_workflow(workflow_id).monitoring.series.get({
    $headers: bearer(token),
    $query: range,
  });
  expect(series.error).toBeNull();
  expect(series.data!.bucket_seconds).toBe(15 * 60);
  expect(Date.parse(series.data!.bucket_start_ats.at(-1)!)).toBe(base_ms + 6 * HOUR_MS);
  const saturation = series.data!.series.find((entry) => entry.signal === 'saturation')!;
  expect(saturation.values.at(-1)).toBe(50);

  const resources = await group_workflow(workflow_id).monitoring.resources.get({
    $headers: bearer(token),
    $query: range,
  });
  expect(resources.error).toBeNull();
  const cpu = resources.data!.machines[0]!.series[0]!;
  expect(cpu).toMatchObject({ resource: 'cpu', average: 50, samples: 2 });
  expect(cpu.values.at(-1)).toBe(50);
});

describe('GET /v1/workflow-groups/:workflow_group_id/workflows/:workflow_id/monitoring/endpoint', () => {
  beforeEach(reset_controller);

  // The workflow's own route, and one of another workflow of its workflow group.
  const recorded_endpoint = (workflow_id: string) => ({
    routes: JSON.stringify([
      {
        workflow: 'app',
        workflow_id,
        agent: 'Workflow',
        method: 'main',
        arguments: ['query', 'language'],
      },
      {
        workflow: 'ops',
        workflow_id: crypto.randomUUID(),
        agent: 'Support',
        method: 'run',
        arguments: [],
      },
    ]),
  });

  test('a workflow the controller is not running is 404 registry.workflow_not_running', async () => {
    const { workflow_id } = await create_workflow(token, 'Idle Endpoint');

    const res = await group_workflow(workflow_id).monitoring.endpoint.get({
      $headers: bearer(token),
    });

    expect(res.error?.status as number).toBe(404);
    expect((res.error?.value as { error?: string })?.error).toBe('registry.workflow_not_running');
  });

  test("reports the workflow's routes and webhooks at this API's URL, with an example body per route", async () => {
    const { workflow_id } = await create_workflow(token, 'Endpoint Workflow');
    await seed_running_workflow(workflow_id, { prompts: {} });
    await seed_endpoint(recorded_endpoint(workflow_id));
    await seed_webhooks([
      {
        workflow: 'app',
        workflow_id,
        provider: 'github',
        agent: 'Workflow',
        method: 'on_push',
        events: [],
        secret: 'not reported',
      },
    ]);

    const res = await group_workflow(workflow_id).monitoring.endpoint.get({
      $headers: bearer(token),
    });

    const base = config.app.apiUrl;
    expect(res.error).toBeNull();
    expect(res.data).toEqual({
      workflow_id,
      endpoint: {
        status_url: `${base}/status`,
        routes: [
          {
            url: `${base}/${workflow_id}`,
            workflow: 'app',
            workflow_id: workflow_id,
            agent: 'Workflow',
            method: 'main',
            arguments: ['query', 'language'],
            example_body: { query: 'your query', language: 'your query' },
          },
        ],
        webhooks: [
          {
            url: `${base}/v1/workflow-groups/${workflow_id}/workflows/${workflow_id}/webhooks/github`,
            workflow: 'app',
            workflow_id,
            provider: 'github',
            agent: 'Workflow',
            method: 'on_push',
          },
        ],
      },
    });
  });

  test('a running controller with no endpoint has none', async () => {
    const { workflow_id } = await create_workflow(token, 'No Endpoint Workflow');
    await seed_running_workflow(workflow_id, { prompts: {} });

    const res = await group_workflow(workflow_id).monitoring.endpoint.get({
      $headers: bearer(token),
    });

    expect(res.error).toBeNull();
    expect(res.data).toEqual({ workflow_id, endpoint: null });
  });

  test('a partial or malformed endpoint record reads as no endpoint', async () => {
    const { workflow_id } = await create_workflow(token, 'Malformed Endpoint Workflow');
    await seed_running_workflow(workflow_id, { prompts: {} });
    await seed_endpoint({ ...recorded_endpoint(workflow_id), routes: 'not json' });

    const malformed = await group_workflow(workflow_id).monitoring.endpoint.get({
      $headers: bearer(token),
    });

    expect(malformed.error).toBeNull();
    expect(malformed.data).toEqual({ workflow_id, endpoint: null });

    await reset_controller();
    await seed_running_workflow(workflow_id, { prompts: {} });
    await seed_endpoint({ routes: '[]' });

    const partial = await group_workflow(workflow_id).monitoring.endpoint.get({
      $headers: bearer(token),
    });

    expect(partial.error).toBeNull();
    expect(partial.data).toEqual({ workflow_id, endpoint: null });
  });
});

describe('monitoring access', () => {
  test("every monitoring route rejects a caller without its workflow group's key, and an unknown workflow", async () => {
    const { workflow_id } = await create_workflow(token, 'Access Monitoring');
    const unknown = '00000000-0000-4000-8000-000000000000';
    const workflow_group_id = await create_test_workflow_group();
    const routes = (id: string, headers: Record<string, string> = {}) => {
      const monitoring = group_workflow(id, id === unknown ? workflow_group_id : id).monitoring;
      const read = { $headers: headers, $query: ONE_DAY_RANGE };
      const list = { ...read, $query: { ...read.$query, limit: 200 } };
      return Promise.all([
        monitoring.series.get(read),
        monitoring.logs.get({ ...list, $query: { ...list.$query, errors_only: false } }),
        monitoring.logs.sources.get(read),
        monitoring.llm.get(list),
        monitoring.traces.get(list),
        monitoring.errors.summary.get(read),
        monitoring.resources.get(read),
        monitoring.replicas.get({ $headers: headers }),
        monitoring.endpoint.get({ $headers: headers }),
      ]);
    };

    for (const res of await routes(workflow_id)) expect(res.error?.status as number).toBe(401);
    for (const res of await routes(unknown, bearer(token))) {
      expect(res.error?.status as number).toBe(404);
      expect((res.error?.value as { error?: string })?.error).toBe('workflows.not_found');
    }
  });
});

describe('monitoring endpoints read exactly [from, to)', () => {
  const start_ms = ALIGNED_BASE_MS;
  const minute_ms = 60_000;
  const range = {
    from: new Date(start_ms).toISOString(),
    to: new Date(start_ms + 60 * minute_ms).toISOString(),
  };
  const list_query = { ...range, limit: 200, errors_only: false };
  const nanos = (minutes: number): bigint => BigInt(start_ms + minutes * minute_ms) * NANOS_PER_MS;

  let workflow_id: string;

  const monitoring = () => group_workflow(workflow_id).monitoring;

  async function write_range_log(minutes: number, severity_text: string, body: string) {
    await db.insert(otelLogs).values({
      service_name: 'Researcher',
      resource_attributes: { [RESOURCE_WORKFLOW_ATTRIBUTE]: workflow_id },
      time_unix_nano: nanos(minutes),
      observed_time_unix_nano: nanos(minutes),
      severity_text,
      severity_number: severity_text === 'ERROR' ? 17 : 9,
      body,
      attributes: { 'canyonos.agent.name': 'Researcher' },
    });
  }

  async function write_range_cpu(minutes: number, value: number) {
    await ingest_gauge({
      workflow_id,
      metric_name: SATURATION_METRIC,
      time_unix_nano: nanos(minutes),
      value,
      service_name: 'host',
      host: 'box-1',
    });
  }

  beforeAll(async () => {
    ({ workflow_id } = await create_workflow(token, 'Ranged Monitoring'));

    await write_workflow_span(workflow_id, {
      span_id: 'range-in-llm',
      trace_id: 'range-trace-in',
      name: 'Researcher.answer',
      start_time_unix_nano: nanos(2),
      model: 'gpt-test',
      input_tokens: 10,
      output_tokens: 5,
    });
    await write_workflow_span(workflow_id, {
      span_id: 'range-in-failed',
      trace_id: 'range-trace-failed',
      name: 'Researcher.search',
      start_time_unix_nano: nanos(7),
      failed: true,
    });
    await write_workflow_span(workflow_id, {
      span_id: 'range-before',
      trace_id: 'range-trace-before',
      start_time_unix_nano: nanos(-1),
      model: 'gpt-test',
    });
    await write_workflow_span(workflow_id, {
      span_id: 'range-at-end',
      trace_id: 'range-trace-at-end',
      start_time_unix_nano: nanos(60),
      model: 'gpt-test',
    });

    await write_range_log(3, 'ERROR', 'inside error');
    await write_range_log(4, 'INFO', 'inside info');
    await write_range_log(60, 'ERROR', 'at the end');
    await write_range_cpu(2, 40);
    await write_range_cpu(60, 99);
  });

  test('series lays one grid of five-minute buckets from from', async () => {
    const res = await monitoring().series.get({ $headers: bearer(token), $query: range });
    expect(res.error).toBeNull();
    const data = res.data!;

    expect(data).toMatchObject({ ...range, bucket_seconds: 300 });
    expect(data.bucket_start_ats).toHaveLength(12);
    expect(Date.parse(data.bucket_start_ats[0]!)).toBe(start_ms);
    expect(Date.parse(data.bucket_start_ats[11]!)).toBe(start_ms + 55 * minute_ms);

    const values = (signal: string) => data.series.find((entry) => entry.signal === signal)!.values;
    expect(values('traffic').slice(0, 3)).toEqual([1, 1, 0]);
    expect(values('traffic').reduce((sum, value) => sum! + value!, 0)).toBe(2);
    expect(values('errors').slice(0, 3)).toEqual([0, 1, 0]);
    expect(values('saturation')[0]).toBe(40);
    expect(
      values('saturation')
        .slice(1)
        .every((value) => value === null)
    ).toBe(true);
  });

  test('traces and LLM calls leave out spans outside the range', async () => {
    const traces = await monitoring().traces.get({
      $headers: bearer(token),
      $query: list_query,
    });
    expect(traces.data!.traces.map((trace) => trace.trace_id).sort()).toEqual([
      'range-trace-failed',
      'range-trace-in',
    ]);

    const calls = await monitoring().llm.get({ $headers: bearer(token), $query: list_query });
    expect(calls.data!.calls.map((call) => call.span_id)).toEqual(['range-in-llm']);
  });

  test('logs, sources and errors leave out records outside the range', async () => {
    const logs = await monitoring().logs.get({ $headers: bearer(token), $query: list_query });
    expect(logs.data!.logs.map((log) => log.body)).toEqual(['inside info', 'inside error']);

    const errors_only = await monitoring().logs.get({
      $headers: bearer(token),
      $query: { ...list_query, errors_only: true },
    });
    expect(errors_only.data!.logs.map((log) => log.body)).toEqual(['inside error']);

    const sources = await monitoring().logs.sources.get({
      $headers: bearer(token),
      $query: range,
    });
    expect(sources.data!.sources.map((source) => source.agent)).toEqual(['Researcher']);

    const summary = await monitoring().errors.summary.get({
      $headers: bearer(token),
      $query: range,
    });
    expect(summary.data!.total).toBe(1);
  });

  test('resource utilization shares the same grid', async () => {
    const res = await monitoring().resources.get({ $headers: bearer(token), $query: range });
    expect(res.data!.bucket_seconds).toBe(300);
    expect(res.data!.bucket_start_ats).toHaveLength(12);
    const cpu = res.data!.machines[0]!.series.find((series) => series.resource === 'cpu')!;
    expect(cpu).toMatchObject({ average: 40, peak: 40, samples: 1 });
    expect(cpu.values[0]).toBe(40);
  });

  test('from greater than or equal to to is rejected with 422', async () => {
    const reversed = await monitoring().series.get({
      $headers: bearer(token),
      $query: { from: range.to, to: range.from },
    });
    expect(reversed.error?.status as number).toBe(422);

    const empty = await monitoring().series.get({
      $headers: bearer(token),
      $query: { from: range.from, to: range.from },
    });
    expect(empty.error?.status as number).toBe(422);
  });
});
