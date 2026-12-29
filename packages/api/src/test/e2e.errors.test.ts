// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { RedisClient } from 'bun';
import { afterEach, beforeEach, describe, expect, mock, spyOn, test } from 'bun:test';
import { DrizzleQueryError, eq } from 'drizzle-orm';

import { db } from '@api/db/client';
import { workflows } from '@api/db/schema';
import { workflow_groups_repo } from '@api/modules/workflow-groups/workflow-groups.repo';
import { config } from '@core/env';
import type { ApiError } from '@core/errors';

import { setupE2ETests } from './e2e.setup';
import { spawn_api } from './process-test.utils';
import {
  read_max_cost_per_request,
  reset_controller,
  seed_running_workflow,
  TEST_WORKFLOW,
  with_test_redis,
} from './redis-test.utils';
import { bearer, create_test_workflow, TEST_API_KEY, TEST_DEPLOY_KEY } from './workflow-test.utils';

setupE2ETests();

const GROUP = `/v1/workflow-groups/${crypto.randomUUID()}`;

async function refused(method: string, path: string, key: string, body?: string) {
  const res = await fetch(`${config.app.apiUrl}${path}`, {
    method,
    headers: { ...bearer(key), 'content-type': 'application/json', 'x-request-id': 'req-1' },
    body,
  });
  return { status: res.status, answer: (await res.json()) as ApiError };
}

describe('a mistake in the request is answered with what to fix, not as an error to report', () => {
  for (const path of [GROUP, `${GROUP}/registration`]) {
    test(`PUT ${path.replace(GROUP, '<group>')} with a body that is not JSON is 400`, async () => {
      expect(await refused('PUT', path, TEST_DEPLOY_KEY, '{bad')).toEqual({
        status: 400,
        answer: {
          error: 'bad_request',
          message: 'The request body is not valid JSON. Fix it and send it again.',
          request_id: 'req-1',
        },
      });
    });
  }

  for (const path of ['/v1/workflow-groups/%zz', '/v1/workflow-groups/%zz/workflows/a']) {
    test(`PUT ${path}, which is not valid percent-encoding, is 422`, async () => {
      const { status, answer } = await refused('PUT', path, TEST_DEPLOY_KEY, '{}');

      expect([status, answer.error]).toEqual([422, 'validation_error']);
      expect(answer.details?.map(({ path: field }) => field)).toContain('workflow_group_id');
    });
  }
});

describe('an unexpected error before the request reaches its route', () => {
  afterEach(() => {
    mock.restore();
  });

  test.each([
    ['the workflow group guard', GROUP],
    ['the API key guard', `${GROUP}/workflows/${crypto.randomUUID()}/requests`],
  ])('in %s is reported by its method', async (_guard, path) => {
    spyOn(workflow_groups_repo, 'api_key_hash').mockRejectedValueOnce(new Error('query failed'));

    const { status, answer } = await refused('GET', path, TEST_API_KEY);

    expect([status, answer.error]).toEqual([500, 'internal_error']);
    expect(answer.message.split('\n\n')[1]).toBe(
      "canyonos feedback 'CanyonOS API error on GET before it reached a route, request ID req-1'"
    );
  });
});

describe('the cause of an unexpected error', () => {
  beforeEach(async () => {
    await create_test_workflow({ name: 'Errors Workflow' });
    spyOn(workflow_groups_repo, 'list').mockRejectedValueOnce(
      new DrizzleQueryError(
        'select "name" from "workflow_groups" where "id" = $1',
        ['secret-param'],
        new TypeError('relation "workflow_groups" does not exist')
      )
    );
  });
  afterEach(() => {
    mock.restore();
  });

  test('is shown to the deploy key, without the query or its parameters', async () => {
    const { status, answer } = await refused('GET', '/v1/workflow-groups', TEST_DEPLOY_KEY);

    expect([status, answer.error]).toEqual([500, 'internal_error']);
    expect(answer.message).toStartWith(
      'The CanyonOS API hit an unexpected error (request ID req-1): ' +
        'TypeError: relation "workflow_groups" does not exist\nTry again.'
    );
    expect(answer.message).not.toContain('secret-param');
    expect(answer.message.split('\n\n')[1]).toBe(
      "canyonos feedback 'CanyonOS API error on GET /v1/workflow-groups, request ID req-1'"
    );
  });

  test('is not shown to the key of a workflow group', async () => {
    const { status, answer } = await refused('GET', '/v1/workflow-groups', TEST_API_KEY);

    expect([status, answer.error]).toEqual([500, 'internal_error']);
    expect(answer.message).not.toContain('does not exist');
    expect(answer.message).toContain("the API's log has the cause under that ID");
  });
});

describe('a failure the user can fix says how, not that it is unexpected', () => {
  beforeEach(reset_controller);
  afterEach(async () => {
    mock.restore();
    await with_test_redis((redis) => redis.send('CONFIG', ['SET', 'maxmemory', '0']));
  });

  async function save_max_cost() {
    const { workflow_id } = await create_test_workflow({ name: 'Errors Workflow' });
    await seed_running_workflow(workflow_id, { prompts: {} });
    return () =>
      refused(
        'PUT',
        `/v1/workflow-groups/${workflow_id}/workflows/${workflow_id}/budget/max-cost-per-request`,
        TEST_API_KEY,
        JSON.stringify({ max_cost_per_request: 0.25 })
      );
  }

  test("a write the workflow group's full Redis refuses", async () => {
    const save = await save_max_cost();
    await with_test_redis((redis) => redis.send('CONFIG', ['SET', 'maxmemory', '1']));

    expect(await save()).toEqual({
      status: 503,
      answer: {
        error: 'runtime.redis_full',
        message:
          "The workflow group's Redis is full, so it refused this change. CanyonOS removes the " +
          'data of finished calls from it: try again in a few minutes.',
        request_id: 'req-1',
      },
    });
    expect(await read_max_cost_per_request(TEST_WORKFLOW)).toBeNull();
  });

  test('a write Redis refuses because its disk is full', async () => {
    const save = await save_max_cost();
    spyOn(RedisClient.prototype, 'hset').mockRejectedValueOnce(
      new Error('MISCONF Errors writing to the AOF file: No space left on device')
    );

    expect(await save()).toEqual({
      status: 503,
      answer: {
        error: 'runtime.redis_disk_failed',
        message:
          "The workflow group's Redis can't write to its disk: Errors writing to the AOF file: No " +
          'space left on device. Check the free disk space of the machine it runs on, then try again.',
        request_id: 'req-1',
      },
    });
  });
});

describe('the log of a refused request', () => {
  const CLOSED_PORT = 1;
  const LOG_TIMEOUT_MS = 5_000;

  beforeEach(reset_controller);

  test('is an info line below 500, an error line from 500 up, and none for a 401', async () => {
    const { workflow_id: stopped } = await create_test_workflow({ name: 'Stopped' });
    const { workflow_id: unreachable } = await create_test_workflow({ name: 'Unreachable' });
    await db
      .update(workflows)
      .set({ redis_port: CLOSED_PORT })
      .where(eq(workflows.id, unreachable));
    const server = await spawn_api({ LOG_LEVEL: 'info' });
    const prompts_of = (workflow_id: string) =>
      `/v1/workflow-groups/${workflow_id}/workflows/${workflow_id}/prompts`;
    const status_of = async (path: string, key: string, request_id: string) => {
      const headers = { ...bearer(key), 'x-request-id': request_id };
      return (await fetch(`${server.url}${path}`, { headers })).status;
    };
    const logged = () =>
      server
        .output()
        .split('\n')
        .slice(0, -1)
        .filter((line) => line.includes('"request_id":"log-'))
        .map((line) => JSON.parse(line) as Record<string, unknown>)
        .filter(({ _metric }) => !_metric);
    try {
      expect(await status_of('/v1/auth/check', 'wrong-key', 'log-401')).toBe(401);
      expect(await status_of(prompts_of(stopped), TEST_API_KEY, 'log-404')).toBe(404);
      expect(await status_of(prompts_of(unreachable), TEST_API_KEY, 'log-502')).toBe(502);

      const deadline = Date.now() + LOG_TIMEOUT_MS;
      while (!logged().some(({ status }) => status === 502) && Date.now() < deadline) {
        await Bun.sleep(50);
      }
      expect(logged()).toMatchObject([
        {
          request_id: 'log-404',
          level: 'info',
          status: 404,
          error_code: 'registry.workflow_not_running',
        },
        {
          request_id: 'log-502',
          level: 'error',
          status: 502,
          error_code: 'registry.controller_unreachable',
        },
      ]);
    } finally {
      await server.stop();
    }
  }, 40_000);
});
