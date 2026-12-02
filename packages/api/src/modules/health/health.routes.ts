// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { Elysia } from 'elysia';

import { health, readiness } from './health.service';
import { HealthSchema, ReadinessSchema } from './health.types';

// Both answer without a key and without the database: /v1/healthz while the process serves
// (what a liveness probe asks), /v1/readyz once its database is ready (what traffic waits for).
export const healthRoutes = new Elysia({ prefix: '/v1', name: 'health.routes' })
  .get('/healthz', health, {
    response: { 200: HealthSchema },
    detail: {
      summary: 'Check that the API is running',
      description:
        'Returns 200 while the API process runs. Use it as a liveness probe. It needs no key ' +
        'and does not read the database.',
      tags: ['System'],
    },
  })
  .get(
    '/readyz',
    async ({ status }) => {
      const result = await readiness();
      return result.status === 'ready' ? result : status(503, result);
    },
    {
      response: { 200: ReadinessSchema, 503: ReadinessSchema },
      detail: {
        summary: 'Check that the API is ready',
        description:
          'Returns 200 when the database is migrated and reachable, and 503 until then. The ' +
          'response also reports whether the API can reach Docker. The Docker check does not ' +
          'change the readiness status. It needs no key.',
        tags: ['System'],
      },
    }
  );
