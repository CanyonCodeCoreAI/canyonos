// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { afterAll, beforeAll, describe, expect, test } from 'bun:test';

import { setupE2ETests } from './e2e.setup';
import { spawn_api } from './process-test.utils';
import { bearer, create_test_workflow, TEST_API_KEY } from './workflow-test.utils';
import type { SpawnedApi } from './process-test.utils';

setupE2ETests();

const LOG_TIMEOUT_MS = 3_000;

interface ErrorLine {
  readonly request_id?: string;
  readonly error_code?: string;
  readonly status?: number;
  readonly error?: Record<string, unknown>;
}

describe('the log line of a request the API refuses', () => {
  let api: SpawnedApi;
  let workflow_group_id: string;
  let workflow_id: string;

  beforeAll(async () => {
    ({ workflow_group_id, workflow_id } = await create_test_workflow({ name: 'Refused' }));
    api = await spawn_api({ LOG_LEVEL: 'info' });
  }, 40_000);

  afterAll(async () => {
    await api?.stop();
  });

  const error_line = (request_id: string): ErrorLine | undefined =>
    api
      .output()
      .split('\n')
      .filter((line) => line.startsWith('{') && line.endsWith('}'))
      .map((line) => JSON.parse(line) as ErrorLine)
      .find((line) => line.request_id === request_id && line.error_code !== undefined);

  /** The error line of request `request_id`, which can arrive after its answer. */
  async function logged(request_id: string): Promise<ErrorLine> {
    const deadline = Date.now() + LOG_TIMEOUT_MS;
    while (Date.now() < deadline) {
      const line = error_line(request_id);
      if (line) return line;
      await Bun.sleep(20);
    }
    throw new Error(`No error line for request ${request_id}:\n${api.output()}`);
  }

  async function refuse(
    path: string,
    init: Omit<RequestInit, 'headers'> & { headers: Record<string, string> }
  ) {
    const request_id = crypto.randomUUID();
    const response = await fetch(`${api.url}${path}`, {
      ...init,
      headers: { ...init.headers, 'x-request-id': request_id },
    });
    const { error } = (await response.json()) as { error: string };
    return { status: response.status, error, line: await logged(request_id) };
  }

  test('for a trace export it cannot decode does not say whether to retry', async () => {
    const { status, error, line } = await refuse(
      `/v1/workflow-groups/${workflow_group_id}/traces`,
      {
        method: 'POST',
        headers: { ...bearer(TEST_API_KEY), 'content-type': 'application/x-protobuf' },
        body: new TextEncoder().encode('not a protobuf export'),
      }
    );

    expect([status, error]).toEqual([400, 'telemetry.invalid_payload']);
    expect(line).toMatchObject({ status, error_code: error });
    expect(line.error).toHaveProperty('message');
    expect(line.error).not.toHaveProperty('retryable');
  });

  test('for a workflow that is not running does not say whether to retry', async () => {
    const { status, error, line } = await refuse(
      `/v1/workflow-groups/${workflow_group_id}/workflows/${workflow_id}/scaling`,
      {
        headers: bearer(TEST_API_KEY),
      }
    );

    expect([status, error]).toEqual([404, 'registry.workflow_not_running']);
    expect(line).toMatchObject({ status, error_code: error });
    expect(line.error).toHaveProperty('message');
    expect(line.error).not.toHaveProperty('retryable');
  });
});
