// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { config } from '@core/env';
import { LOG_DOMAINS, logger } from '@core/logger';

import { runtime_repo } from './runtime.repo';

const RETENTION_INTERVAL_MS = 60 * 60 * 1000;
const MS_PER_DAY = 86_400_000;

const retention_logger = logger.child({ domain: LOG_DOMAINS.DB });

/** Deletes the recorded workflow calls older than the metrics' rollup retention, as of `now`:
 * a workflow's requests go with its metrics. */
export function prune_expired_requests(now = new Date()): Promise<number> {
  const cutoff = new Date(now.getTime() - config.metrics.rollupRetentionDays * MS_PER_DAY);
  return runtime_repo.prune_requests(cutoff);
}

/** Prunes now, then hourly; a failed run is logged and the next one tries again. */
export function start_requests_retention(): { stop(): void } {
  const run = () =>
    prune_expired_requests()
      .then((deleted) => retention_logger.info('Pruned expired workflow calls', { deleted }))
      .catch((error: unknown) =>
        retention_logger.warn('Could not prune expired workflow calls', { error })
      );
  void run();
  const timer = setInterval(run, RETENTION_INTERVAL_MS);
  timer.unref();
  return { stop: () => clearInterval(timer) };
}
