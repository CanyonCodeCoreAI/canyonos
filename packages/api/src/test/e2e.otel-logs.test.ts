// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { describe, expect, test } from 'bun:test';
import { eq } from 'drizzle-orm';

import { db } from '@api/db/client';
import { WORKFLOW_GROUP_ID_ATTRIBUTE } from '@api/modules/telemetry/telemetry.contract';
import { prune_expired_logs } from '@api/modules/telemetry/telemetry.retention';
import { otelLogs } from '@api/modules/telemetry/telemetry.schema';
import { config } from '@core/env';

import { setupE2ETests } from './e2e.setup';
import {
  attribute,
  encode_logs_export,
  logs_export,
  OTLP_CONTENT_TYPE,
  post_otlp,
} from './telemetry-test.utils';
import type { OtlpExportFixture } from './telemetry-test.utils';

setupE2ETests();

const SCOPE = 'canyonos.test.logs';
const WORKFLOW_GROUP_ID = crypto.randomUUID();

// `otel_logs` is an append-only log with no natural key, so each test reads back only its own rows
// through a service name no other test sends.
const CORRELATED_SERVICE = 'otlp-logs-correlated';
const STRUCTURED_SERVICE = 'otlp-logs-structured';
const OBSERVED_ONLY_SERVICE = 'otlp-logs-observed-only';
const UNCORRELATED_SERVICE = 'otlp-logs-uncorrelated';
const RESENT_SERVICE = 'otlp-logs-resent';
const FOREIGN_GROUP_SERVICE = 'otlp-logs-foreign-group';
const RETENTION_SERVICE = 'otlp-logs-retention';

// Now, so the prune the API runs as it starts (telemetry.retention.ts) keeps these logs.
const TIME_UNIX_NANO = BigInt(Date.now()) * 1_000_000n + 123_456n;
const TIME_TEXT = String(TIME_UNIX_NANO);
const OBSERVED_UNIX_NANO = TIME_UNIX_NANO + 864_198_765n;

const random_id = (bytes: number) => crypto.getRandomValues(new Uint8Array(bytes));
const hex = (bytes: Uint8Array) => Buffer.from(bytes).toString('hex');

const stored_logs = (service_name: string) =>
  db.select().from(otelLogs).where(eq(otelLogs.service_name, service_name));

describe('otlp log ingest', () => {
  test('stores a record with its severity, trace context and attributes', async () => {
    const trace_id = random_id(16);
    const span_id = random_id(8);

    const response = await post_otlp(
      WORKFLOW_GROUP_ID,
      'logs',
      encode_logs_export(
        logs_export(WORKFLOW_GROUP_ID, CORRELATED_SERVICE, SCOPE, [
          {
            timeUnixNano: TIME_TEXT,
            observedTimeUnixNano: String(OBSERVED_UNIX_NANO),
            severityNumber: 17,
            severityText: 'ERROR',
            body: { stringValue: 'the agent step failed' },
            traceId: trace_id,
            spanId: span_id,
            attributes: [attribute('step', 'plan'), attribute('attempt', 2)],
          },
        ])
      )
    );

    expect(response.status).toBe(200);

    const rows = await stored_logs(CORRELATED_SERVICE);
    expect(rows).toHaveLength(1);
    expect(rows[0]).toMatchObject({
      service_name: CORRELATED_SERVICE,
      scope_name: SCOPE,
      severity_number: 17,
      severity_text: 'ERROR',
      body: 'the agent step failed',
      trace_id: hex(trace_id),
      span_id: hex(span_id),
      resource_attributes: { 'service.name': CORRELATED_SERVICE },
      attributes: { step: 'plan', attempt: 2 },
    });
    expect(rows[0]?.time_unix_nano).toBe(TIME_UNIX_NANO);
    expect(rows[0]?.observed_time_unix_nano).toBe(OBSERVED_UNIX_NANO);
  });

  test('a structured body is stored as its JSON encoding', async () => {
    const response = await post_otlp(
      WORKFLOW_GROUP_ID,
      'logs',
      encode_logs_export(
        logs_export(WORKFLOW_GROUP_ID, STRUCTURED_SERVICE, SCOPE, [
          {
            timeUnixNano: TIME_TEXT,
            body: {
              kvlistValue: { values: [attribute('code', 500), attribute('why', 'timeout')] },
            },
          },
        ])
      )
    );

    expect(response.status).toBe(200);

    const rows = await stored_logs(STRUCTURED_SERVICE);
    expect(rows).toHaveLength(1);
    expect(rows[0]?.body).toBe(JSON.stringify({ code: 500, why: 'timeout' }));
  });

  test('a record with only an observed time is stamped with it', async () => {
    const response = await post_otlp(
      WORKFLOW_GROUP_ID,
      'logs',
      encode_logs_export(
        logs_export(WORKFLOW_GROUP_ID, OBSERVED_ONLY_SERVICE, SCOPE, [
          {
            observedTimeUnixNano: String(OBSERVED_UNIX_NANO),
            body: { stringValue: 'collected late' },
          },
        ])
      )
    );

    expect(response.status).toBe(200);

    const rows = await stored_logs(OBSERVED_ONLY_SERVICE);
    expect(rows).toHaveLength(1);
    expect(rows[0]?.time_unix_nano).toBe(OBSERVED_UNIX_NANO);
    expect(rows[0]?.observed_time_unix_nano).toBe(OBSERVED_UNIX_NANO);
  });

  test('a record outside any span keeps null trace and span ids, zero-filled or absent', async () => {
    const response = await post_otlp(
      WORKFLOW_GROUP_ID,
      'logs',
      encode_logs_export(
        logs_export(WORKFLOW_GROUP_ID, UNCORRELATED_SERVICE, SCOPE, [
          { timeUnixNano: TIME_TEXT, body: { stringValue: 'agent level' } },
          {
            timeUnixNano: TIME_TEXT,
            body: { stringValue: 'zero ids' },
            traceId: new Uint8Array(16),
            spanId: new Uint8Array(8),
          },
        ])
      )
    );

    expect(response.status).toBe(200);

    const rows = await stored_logs(UNCORRELATED_SERVICE);
    expect(rows).toHaveLength(2);
    for (const row of rows) {
      expect(row).toMatchObject({
        trace_id: null,
        span_id: null,
        severity_number: null,
        severity_text: null,
        attributes: {},
      });
    }
  });

  test('a record sent twice with the same log id is stored once', async () => {
    const log_id = hex(random_id(16));
    const payload = encode_logs_export(
      logs_export(WORKFLOW_GROUP_ID, RESENT_SERVICE, SCOPE, [
        {
          timeUnixNano: TIME_TEXT,
          body: { stringValue: 'sent again' },
          attributes: [attribute('step', 'plan'), attribute('canyonos.log.id', log_id)],
        },
      ])
    );

    expect((await post_otlp(WORKFLOW_GROUP_ID, 'logs', payload)).status).toBe(200);
    expect((await post_otlp(WORKFLOW_GROUP_ID, 'logs', payload)).status).toBe(200);

    const rows = await stored_logs(RESENT_SERVICE);
    expect(rows).toHaveLength(1);
    expect(rows[0]).toMatchObject({ log_id, attributes: { step: 'plan' } });
    expect(rows[0]?.attributes).not.toHaveProperty('canyonos.log.id');
  });

  test("a resource with another workflow group's id, or none, is skipped and the answer is still empty", async () => {
    const resource = (body: string, attributes: readonly OtlpExportFixture[]) => ({
      resource: { attributes: [attribute('service.name', FOREIGN_GROUP_SERVICE), ...attributes] },
      scopeLogs: [
        {
          scope: { name: SCOPE },
          logRecords: [{ timeUnixNano: TIME_TEXT, body: { stringValue: body } }],
        },
      ],
    });
    const response = await post_otlp(
      WORKFLOW_GROUP_ID,
      'logs',
      encode_logs_export({
        resourceLogs: [
          resource('other group', [attribute(WORKFLOW_GROUP_ID_ATTRIBUTE, crypto.randomUUID())]),
          resource('no group', []),
          resource('kept', [attribute(WORKFLOW_GROUP_ID_ATTRIBUTE, WORKFLOW_GROUP_ID)]),
        ],
      })
    );

    expect(response.status).toBe(200);
    expect((await response.arrayBuffer()).byteLength).toBe(0);
    expect((await stored_logs(FOREIGN_GROUP_SERVICE)).map((row) => row.body)).toEqual(['kept']);
  });

  test('an empty export is accepted with a zero-length protobuf body', async () => {
    const response = await post_otlp(WORKFLOW_GROUP_ID, 'logs', encode_logs_export({}));

    expect(response.status).toBe(200);
    expect(response.headers.get('content-type')).toBe(OTLP_CONTENT_TYPE);
    expect((await response.arrayBuffer()).byteLength).toBe(0);
  });

  test('a payload that is not protobuf is rejected', async () => {
    const response = await post_otlp(
      WORKFLOW_GROUP_ID,
      'logs',
      new TextEncoder().encode('not a protobuf export')
    );

    expect(response.status).toBe(400);
    expect(await response.json()).toMatchObject({ error: 'telemetry.invalid_payload' });
  });
});

describe('log retention', () => {
  // A `now` long before every other test's logs, so this prune deletes only its own rows.
  const now = new Date('2001-01-01T00:00:00Z');
  const NANOS_PER_DAY = 86_400n * 1_000_000_000n;
  const days_ago = (days: number) =>
    BigInt(now.getTime()) * 1_000_000n - BigInt(days) * NANOS_PER_DAY;
  const recent = days_ago(1);
  const past_logs = days_ago(config.logs.retentionDays + 1);
  const past_warnings = days_ago(config.logs.warningRetentionDays + 1);

  const record = (time: bigint, severityNumber: number | undefined, body: string) => ({
    timeUnixNano: String(time),
    ...(severityNumber === undefined ? {} : { severityNumber }),
    body: { stringValue: body },
  });

  test('drops logs below WARN past the log retention, and every log past the warning retention', async () => {
    const response = await post_otlp(
      WORKFLOW_GROUP_ID,
      'logs',
      encode_logs_export(
        logs_export(WORKFLOW_GROUP_ID, RETENTION_SERVICE, SCOPE, [
          record(recent, 9, 'recent info'),
          record(recent, 17, 'recent error'),
          record(past_logs, 9, 'old info'),
          record(past_logs, undefined, 'old unset'),
          record(past_logs, 13, 'old warning'),
          record(past_logs, 17, 'old error'),
          record(past_warnings, 17, 'older error'),
        ])
      )
    );
    expect(response.status).toBe(200);

    const result = await prune_expired_logs(now);

    const bodies = (await stored_logs(RETENTION_SERVICE))
      .map((row) => String(row.body))
      .sort((a, b) => a.localeCompare(b));
    expect(bodies).toEqual(['old error', 'old warning', 'recent error', 'recent info']);
    expect(result).toEqual({ logs_deleted: 2, warnings_deleted: 1 });
    expect(await prune_expired_logs(now)).toEqual({ logs_deleted: 0, warnings_deleted: 0 });
  });
});
