// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { Elysia } from 'elysia';

import { databasePlugin } from '@api/db/database';
import { TimeRangeQuerySchema } from '@core/time-range';

import { opened_by_key } from '../auth/auth.plugin';
import { get_fleet_overview } from './resources.service';
import { FleetOverviewSchema } from './resources.types';

// The key is checked before the request's query is, in `derive`.
export const resourcesRoutes = new Elysia({ prefix: '/v1/resources', name: 'resources.routes' })
  .use(databasePlugin)
  .derive(async ({ request }) => ({ opened: await opened_by_key(request) }))
  .get('/overview', ({ query, opened }) => get_fleet_overview(query, opened.ids), {
    query: TimeRangeQuerySchema,
    response: { 200: FleetOverviewSchema },
    detail: {
      tags: ['Resources'],
      security: [{ bearerAuth: [] }],
      summary: 'Get cost, requests and tokens for each workflow',
      description:
        'Returns the totals for each workflow your key can read in the time range. The ' +
        'workflows of open workflow groups are included.',
    },
  });
