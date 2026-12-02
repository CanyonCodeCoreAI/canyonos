// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { Elysia } from 'elysia';

import { api_key_required, opened_by_key } from './auth.plugin';
import { AuthCheckSchema, AuthStatusSchema } from './auth.types';

// `/v1/auth/check` takes a workflow group's key, checked in `derive` before anything else of the
// request; `/v1/auth/status` takes none and reads no database when it is down.
const checkRoute = new Elysia({ name: 'auth.check.routes' })
  .derive(async ({ request }) => ({ opened: await opened_by_key(request) }))
  .get('/check', () => ({ ok: true as const }), {
    response: { 200: AuthCheckSchema },
    detail: {
      tags: ['Auth'],
      security: [{ bearerAuth: [] }],
      summary: 'Check an API key',
      description:
        'Returns 200 when the key opens a workflow group. Returns 200 without a key when no ' +
        'workflow group has a key. Otherwise returns 401 `auth.missing_key` or ' +
        '`auth.invalid_key`. The dashboard sign-in uses this route to test a key.',
    },
  });

export const authRoutes = new Elysia({ prefix: '/v1/auth', name: 'auth.routes' })
  .get('/status', async () => ({ api_key_required: await api_key_required() }), {
    response: { 200: AuthStatusSchema },
    detail: {
      tags: ['Auth'],
      summary: 'Find out whether an API key is required',
      description:
        'Returns `api_key_required: true` when at least one workflow group has a key. Call this ' +
        'route before sign-in. It needs no key. It returns `true` while the database is not ' +
        'ready.',
    },
  })
  .use(checkRoute);
