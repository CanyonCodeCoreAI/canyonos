// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { afterAll, beforeAll, beforeEach, describe, expect, test } from 'bun:test';
import { eq } from 'drizzle-orm';

import { db } from '@api/db/client';
import { workflows } from '@api/db/schema';

import { spawn_api } from './process-test.utils';
import { reset_controller, seed_running_workflow } from './redis-test.utils';
import { bearer, create_test_workflow, TEST_API_KEY, TEST_DEPLOY_KEY } from './workflow-test.utils';
import type { SpawnedApi } from './process-test.utils';

const CLOSED_PORT = 1;
const LOG_TIMEOUT_MS = 5_000;

interface LogLine {
  readonly level: string;
  readonly request_id?: string;
  readonly error_code?: string;
  readonly status?: number;
  readonly error?: { readonly message?: string };
}

let server: SpawnedApi;

const workflow_path = (workflow_id: string) =>
  `/v1/workflow-groups/${workflow_id}/workflows/${workflow_id}`;

/** The status and error code `path` answers, to a GET unless `body` is given to PUT, with the ID
 * its log lines carry. */
async function refused(path: string, key: string, body?: object) {
  const request_id = crypto.randomUUID();
  const response = await fetch(`${server.url}${path}`, {
    method: body ? 'PUT' : 'GET',
    headers: { ...bearer(key), 'content-type': 'application/json', 'x-request-id': request_id },
    body: body && JSON.stringify(body),
  });
  const { error, message } = (await response.json()) as { error: string; message: string };
  return { request_id, answer: [response.status, error], message };
}

/** The lines the API has logged for request `request_id`. */
const lines_of = (request_id: string): LogLine[] =>
  server
    .output()
    .split('\n')
    .slice(0, -1)
    .filter((line) => line.startsWith('{"level"'))
    .map((line) => JSON.parse(line) as LogLine)
    .filter((line) => line.request_id === request_id);

const refusals_of = (request_id: string) => lines_of(request_id).filter((line) => line.error_code);

/** Resolves once the API has logged the refusal of `request_id`, and so every one before it. */
async function until_logged(request_id: string): Promise<void> {
  const deadline = Date.now() + LOG_TIMEOUT_MS;
  while (refusals_of(request_id).length === 0) {
    if (Date.now() > deadline) throw new Error(`No refusal was logged:\n${server.output()}`);
    await Bun.sleep(20);
  }
}

describe("the API's log level for an error answer", () => {
  beforeAll(async () => {
    server = await spawn_api({ NODE_ENV: 'test', LOG_LEVEL: 'info' });
  }, 35_000);
  afterAll(async () => {
    await server?.stop();
  });
  beforeEach(reset_controller);

  test('the 404 of a stopped workflow is an info line, and a 502 is still an error line', async () => {
    const stopped = await create_test_workflow({ name: 'Stopped Workflow' });
    const not_running = await refused(
      `${workflow_path(stopped.workflow_id)}/monitoring/endpoint`,
      TEST_API_KEY
    );
    expect(not_running.answer).toEqual([404, 'registry.workflow_not_running']);

    const { workflow_id } = await create_test_workflow({ name: 'Unreachable Workflow' });
    await seed_running_workflow(workflow_id, { prompts: {} });
    await db
      .update(workflows)
      .set({ redis_port: CLOSED_PORT })
      .where(eq(workflows.id, workflow_id));
    const unreachable = await refused(`${workflow_path(workflow_id)}/prompts`, TEST_API_KEY);
    expect(unreachable.answer).toEqual([502, 'registry.controller_unreachable']);

    await until_logged(unreachable.request_id);
    expect(refusals_of(unreachable.request_id)).toMatchObject([
      {
        level: 'error',
        status: 502,
        error_code: 'registry.controller_unreachable',
        error: { message: expect.stringContaining(unreachable.message) },
      },
    ]);
    expect(lines_of(not_running.request_id).map(({ level }) => level)).not.toContain('error');
    expect(refusals_of(not_running.request_id)).toMatchObject([
      {
        level: 'info',
        status: 404,
        error_code: 'registry.workflow_not_running',
        error: { message: not_running.message },
      },
    ]);
  });

  test('a 422 is an info line, a 401 is not logged and a 503 is an error line', async () => {
    const { workflow_id } = await create_test_workflow({ name: 'Refused Workflow' });
    await seed_running_workflow(workflow_id, { prompts: {} });
    const unauthorized = await refused('/v1/auth/check', 'not-the-key');
    expect(unauthorized.answer[0]).toBe(401);
    const unprocessable = await refused(
      `${workflow_path(workflow_id)}/governance/agents/${crypto.randomUUID()}/stopped`,
      TEST_API_KEY,
      { stopped: true }
    );
    expect(unprocessable.answer).toEqual([422, 'governance.unknown_agent']);
    const unavailable = await refused('/v1/workflow-groups', TEST_DEPLOY_KEY);
    expect(unavailable.answer).toEqual([503, 'docker.disabled']);

    await until_logged(unavailable.request_id);
    const levels = [unauthorized, unprocessable, unavailable].map(({ request_id }) =>
      refusals_of(request_id).map(({ level }) => level)
    );
    expect(levels).toEqual([[], ['info'], ['error']]);
  });
});
