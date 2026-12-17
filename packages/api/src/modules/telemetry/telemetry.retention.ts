// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { and, lt, sql } from 'drizzle-orm';
import type { SQL } from 'drizzle-orm';
import type { PgColumn, PgTable } from 'drizzle-orm/pg-core';

import { db } from '@api/db/client';
import { config } from '@core/env';
import { LOG_DOMAINS, logger } from '@core/logger';

import { otelLogs, otelMetricRollups, otelMetrics } from './telemetry.schema';

// Small batches keep each delete's locks and WAL short, so ingest never waits on a prune.
const RETENTION_BATCH = 10_000;
const RETENTION_INTERVAL_MS = 60 * 60 * 1000;
const NANOS_PER_DAY = 86_400n * 1_000_000_000n;
// The OTel severity number of WARN. Logs at or above it are kept for the warning retention.
// idx_otel_logs_below_warn_time (telemetry.schema.ts) is built on it.
const WARN_SEVERITY_NUMBER = 13;

const retention_logger = logger.child({ domain: LOG_DOMAINS.DB });

const cutoff_unix_nano = (now: Date, days: number): bigint =>
  BigInt(now.getTime()) * 1_000_000n - BigInt(days) * NANOS_PER_DAY;

async function delete_older_than(
  table: PgTable,
  id: PgColumn,
  time: PgColumn,
  cutoff: bigint,
  filter?: SQL
): Promise<number> {
  const expired = filter ? and(lt(time, cutoff), filter) : lt(time, cutoff);
  let deleted = 0;
  for (;;) {
    const batch = await db.execute(
      sql`delete from ${table} where ${id} in (select ${id} from ${table} where ${expired} limit ${RETENTION_BATCH})`
    );
    if (batch.count === 0) return deleted;
    deleted += batch.count;
  }
}

/** Deletes raw ticks past the raw retention and rollups past the rollup retention, as of `now`. */
export async function prune_expired_metrics(
  now = new Date()
): Promise<{ raw_deleted: number; rollups_deleted: number }> {
  const raw_deleted = await delete_older_than(
    otelMetrics,
    otelMetrics.id,
    otelMetrics.time_unix_nano,
    cutoff_unix_nano(now, config.metrics.rawRetentionDays)
  );
  const rollups_deleted = await delete_older_than(
    otelMetricRollups,
    otelMetricRollups.id,
    otelMetricRollups.bucket_start_unix_nano,
    cutoff_unix_nano(now, config.metrics.rollupRetentionDays)
  );
  return { raw_deleted, rollups_deleted };
}

/** Prunes now, then hourly; a failed run is logged and the next one tries again. */
export function start_metrics_retention(): { stop(): void } {
  const run = () =>
    prune_expired_metrics()
      .then((deleted) => retention_logger.info('Pruned expired metrics', deleted))
      .catch((error: unknown) =>
        retention_logger.warn('Could not prune expired metrics', { error })
      );
  void run();
  const timer = setInterval(run, RETENTION_INTERVAL_MS);
  timer.unref();
  return { stop: () => clearInterval(timer) };
}

/** Deletes logs below WARN past the log retention, and every log past the warning
 * retention, as of `now`. */
export async function prune_expired_logs(
  now = new Date()
): Promise<{ logs_deleted: number; warnings_deleted: number }> {
  const logs_deleted = await delete_older_than(
    otelLogs,
    otelLogs.id,
    otelLogs.time_unix_nano,
    cutoff_unix_nano(now, config.logs.retentionDays),
    // The same condition as idx_otel_logs_below_warn_time, with WARN as a literal, not a
    // parameter, so Postgres can use that index.
    sql`(${otelLogs.severity_number} IS NULL OR ${otelLogs.severity_number} < ${sql.raw(String(WARN_SEVERITY_NUMBER))})`
  );
  const warnings_deleted = await delete_older_than(
    otelLogs,
    otelLogs.id,
    otelLogs.time_unix_nano,
    cutoff_unix_nano(now, config.logs.warningRetentionDays)
  );
  return { logs_deleted, warnings_deleted };
}

/** Prunes logs now, then hourly; a failed run is logged and the next one tries again. */
export function start_logs_retention(): { stop(): void } {
  const run = () =>
    prune_expired_logs()
      .then((deleted) => retention_logger.info('Pruned expired logs', deleted))
      .catch((error: unknown) => retention_logger.warn('Could not prune expired logs', { error }));
  void run();
  const timer = setInterval(run, RETENTION_INTERVAL_MS);
  timer.unref();
  return { stop: () => clearInterval(timer) };
}
