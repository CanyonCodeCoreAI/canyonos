// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { RedisClient } from 'bun';
import { afterEach, beforeEach, describe, expect, mock, spyOn, test } from 'bun:test';

import { config } from '@core/env';

import { setupE2ETests } from './e2e.setup';
import { reconcile_prompts_now, reset_controller, seed_running_workflow } from './redis-test.utils';
import { bearer, create_test_workflow, TEST_API_KEY } from './workflow-test.utils';

setupE2ETests();

const CRASH = 'e2e crash detail';

/** The answer to a request that hits an error the API doesn't know. */
async function crash() {
  const { workflow_id } = await create_test_workflow({ name: 'Crash Workflow' });
  await seed_running_workflow(workflow_id, {
    prompts: {
      'app.greet': [
        { version: 'app-greet-00000001-v1', content: 'Hi', updated_at: '2026-09-20T00:00:00.000Z' },
      ],
    },
  });
  await reconcile_prompts_now(workflow_id);

  spyOn(RedisClient.prototype, 'set').mockRejectedValueOnce(new Error(CRASH));
  const path = `/v1/workflow-groups/${workflow_id}/workflows/${workflow_id}/prompts/app.greet/versions`;
  const response = await fetch(new URL(path, config.app.apiUrl), {
    method: 'POST',
    headers: { ...bearer(TEST_API_KEY), 'content-type': 'application/json' },
    body: JSON.stringify({ content: 'Hello' }),
  });
  const body = (await response.json()) as { error: string; message: string; request_id: string };
  expect(response.status).toBe(500);
  expect(body.error).toBe('internal_error');
  expect(body.request_id).toBeTruthy();
  expect(body.request_id).toBe(response.headers.get('x-request-id')!);
  expect(JSON.stringify(body)).not.toContain(CRASH);
  return body;
}

describe('an unexpected error in the API', () => {
  beforeEach(reset_controller);
  afterEach(() => mock.restore());

  test('answers with a message that names the request ID and a next step', async () => {
    const { message, request_id } = await crash();

    expect(message).toContain(request_id);
    expect(message).toMatch(/try again|retry|report|canyonos feedback/i);
  });

  test('answers with a feedback command to copy that names the request ID', async () => {
    const body = await crash();

    const command = Object.values(body)
      .map((text) => /canyonos feedback [^\n]*/.exec(String(text))?.[0])
      .find(Boolean);
    expect(command).toBeDefined();
    expect(command).toContain(body.request_id);
  });
});
