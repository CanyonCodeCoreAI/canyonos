// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { createHmac } from 'node:crypto';

import { afterAll, beforeAll, beforeEach, describe, expect, test } from 'bun:test';

import { MAX_INPUT_BYTES_KEY } from '@api/modules/registry/registry.contract';
import {
  COMPLETED_REQUESTS_KEY,
  future_key,
  OPEN_REQUESTS_KEY,
  REDIS_MEMORY_KEY,
  request_context_key,
  request_futures_key,
  request_locked_key,
  request_root_key,
  request_waiting_key,
} from '@api/modules/runtime/runtime.contract';
import { config } from '@core/env';

import { TEST_DEPLOY_KEY } from './api-key-test.utils';
import { setupE2ETests } from './e2e.setup';
import {
  reset_controller,
  seed_endpoint,
  seed_running_workflow,
  seed_webhooks,
  with_test_redis,
} from './redis-test.utils';
import {
  read_future,
  seed_endpoint_address,
  seed_questions,
  seed_replica_addresses,
  start_fake_runtime,
  write_future,
} from './runtime-test.utils';
import { bearer, create_test_workflow, TEST_API_KEY } from './workflow-test.utils';
import type { FakeRuntime } from './runtime-test.utils';

setupE2ETests();

let runtime: FakeRuntime;

beforeAll(async () => {
  runtime = await start_fake_runtime();
});

afterAll(async () => {
  await runtime.stop();
});

/** A workflow running in its own workflow group, keyed with TEST_API_KEY unless `api_key` says
 * otherwise, serving `Alpha.main(query)` at its root, with the fake runtime as Alpha's replica. */
async function running_workflow(api_key: string | null = TEST_API_KEY) {
  const { workflow_id, workflow_group_id } = await create_test_workflow({
    name: 'Calls',
    api_key,
  });
  await seed_running_workflow(workflow_id, { prompts: {} });
  await seed_endpoint({
    routes: JSON.stringify([
      { workflow: 'app', workflow_id, agent: 'Alpha', method: 'main', arguments: ['query'] },
    ]),
  });
  await seed_replica_addresses([runtime.address]);
  return { workflow_id, workflow_group_id };
}

const call = (path: string, init: RequestInit = {}) => fetch(`${config.app.apiUrl}${path}`, init);

/** POSTs `body` as JSON; a string is sent as it is. */
const post_json = (path: string, body: unknown, headers: Record<string, string> = {}) =>
  call(path, {
    method: 'POST',
    headers: { 'content-type': 'application/json', ...headers },
    body: typeof body === 'string' ? body : JSON.stringify(body),
  });

const keyed = bearer(TEST_API_KEY);

async function submit(workflow_id: string, body: unknown = { query: 'hi' }): Promise<string> {
  const response = await post_json(`/${workflow_id}`, body, keyed);
  expect(response.status).toBe(202);
  return ((await response.json()) as { request_id: string }).request_id;
}

const status_of = async (request_id: string, headers: Record<string, string> = keyed) => {
  const response = await call(`/status/${request_id}`, { headers });
  return { status: response.status, body: (await response.json()) as Record<string, unknown> };
};

beforeEach(async () => {
  await reset_controller();
  runtime.verdict = 'queued';
  delete runtime.before_failure;
  runtime.executed.length = 0;
  runtime.execute_texts.length = 0;
  runtime.written.length = 0;
});

describe('POST /<workflow_id>', () => {
  test('a workflow this API does not know is 404', async () => {
    const response = await post_json(`/${crypto.randomUUID()}`, { query: 'hi' }, keyed);

    expect(response.status).toBe(404);
    expect(await response.json()).toMatchObject({ error_name: 'workflows.not_found' });
  });

  test("a body without one of the method's arguments is 400, naming it and those it takes", async () => {
    const { workflow_id } = await running_workflow();

    const response = await post_json(`/${workflow_id}`, { topic: 'hi' }, keyed);

    expect(response.status).toBe(400);
    expect(await response.json()).toEqual({
      error: `Missing argument(s) query; POST /${workflow_id} takes query`,
      error_name: 'requests.missing_arguments',
    });
    expect(runtime.executed).toEqual([]);
  });

  test("queues the call with a replica of its agent as core's Future does, and its status follows the call", async () => {
    const { workflow_id } = await running_workflow();

    const request_id = await submit(
      workflow_id,
      '{"query": "hi", "count": 12345678901234567890, "_context": {"user": "ada"}}'
    );

    expect(request_id).toMatch(/^[0-9a-f]{32}$/);
    expect(runtime.executed).toEqual([
      {
        future_id: expect.stringMatching(/^[0-9a-f]{16}$/),
        request_id,
        parent: '',
        service: 'app.Alpha',
        function: 'main',
        args: { query: 'hi', count: expect.any(Number) },
        future_args: [],
        future_refs: [],
        created_at: expect.stringMatching(/^\d+$/),
        baggage: { context: { user: 'ada' } },
      },
    ]);
    expect(runtime.execute_texts[0]).toContain(
      '"args":{"query":"hi","count":12345678901234567890}'
    );
    const future_id = String(runtime.executed[0]!.future_id);
    expect(await read_future(future_id)).toEqual({
      id: future_id,
      request_id,
      parent: '',
      service: 'app.Alpha',
      method: 'main',
      args: '{"query":"hi","count":12345678901234567890}',
      created_at: String(runtime.executed[0]!.created_at),
    });
    const stored = await with_test_redis(async (redis) => ({
      root: await redis.get(request_root_key(request_id)),
      futures: await redis.smembers(request_futures_key(request_id)),
      context: await redis.get(request_context_key(request_id)),
    }));
    expect(stored).toEqual({ root: future_id, futures: [future_id], context: '{"user":"ada"}' });

    expect(await status_of(request_id)).toEqual({
      status: 200,
      body: { request_id, status: 'pending' },
    });

    await write_future(future_id, { result: '{"answer": 42, "id": 820982911946154508}' });

    const done = await call(`/status/${request_id}`, { headers: keyed });
    expect(done.status).toBe(200);
    expect(await done.text()).toBe(
      `{"request_id":"${request_id}","status":"done","result":{"answer":42,"id":820982911946154508}}`
    );
  });

  test("takes the key of the workflow's group on the call and its status; an open group takes none", async () => {
    const { workflow_id } = await running_workflow();
    const request_id = await submit(workflow_id);

    const missing = await post_json(`/${workflow_id}`, { query: 'hi' });
    expect(missing.status).toBe(401);
    expect(missing.headers.get('www-authenticate')).toBe('Bearer');
    expect(await missing.json()).toMatchObject({ error_name: 'auth.missing_key' });
    const invalid = await post_json(`/${workflow_id}`, { query: 'hi' }, bearer('not-the-key'));
    expect(invalid.status).toBe(401);
    expect(await invalid.json()).toMatchObject({ error_name: 'auth.invalid_key' });
    expect((await status_of(request_id, {})).body).toMatchObject({
      error_name: 'auth.missing_key',
    });
    expect((await status_of(request_id, bearer('not-the-key'))).status).toBe(401);
    expect(runtime.executed).toHaveLength(1);

    const open = await running_workflow(null);
    const response = await post_json(`/${open.workflow_id}`, { query: 'hi' });
    expect(response.status).toBe(202);
    const { request_id: open_request } = (await response.json()) as { request_id: string };
    expect((await status_of(open_request, {})).status).toBe(200);
  });

  test("governance's refusal is 403 with its error name, and the status reports the error", async () => {
    const { workflow_id } = await running_workflow();
    runtime.verdict = { error_name: 'governance.budget_exceeded', error: 'Over budget' };

    const response = await post_json(`/${workflow_id}`, { query: 'hi' }, keyed);

    expect(response.status).toBe(403);
    const body = (await response.json()) as Record<string, unknown>;
    expect(body).toEqual({
      request_id: expect.stringMatching(/^[0-9a-f]{32}$/),
      error: 'Over budget',
      error_name: 'governance.budget_exceeded',
    });
    expect(await status_of(String(body.request_id))).toEqual({
      status: 200,
      body: { request_id: body.request_id, status: 'error', error: 'Over budget' },
    });
  });

  test('a replica that does not answer is 503; the call is marked unsent and its request complete', async () => {
    const { workflow_id } = await running_workflow();
    await seed_replica_addresses(['127.0.0.1:1']);

    const response = await post_json(`/${workflow_id}`, { query: 'hi' }, keyed);

    expect(response.status).toBe(503);
    const body = (await response.json()) as { request_id: string; error: string };
    expect(body).toMatchObject({ error_name: 'runtime.unreachable' });
    const future_id = await with_test_redis((redis) =>
      redis.get(request_root_key(body.request_id))
    );
    expect(await read_future(future_id!)).toMatchObject({
      failed: '1',
      error_name: 'SendFailed',
      error: body.error,
      finished_at: expect.stringMatching(/^\d+$/),
    });
    expect(
      await with_test_redis((redis) => redis.sismember(COMPLETED_REQUESTS_KEY, body.request_id))
    ).toBe(true);
    expect((await status_of(body.request_id)).body).toEqual({
      request_id: body.request_id,
      status: 'error',
      error: body.error,
    });
  });

  test('a late Execute failure cannot recreate a cleaned-up future or mark the request complete again', async () => {
    const { workflow_id } = await running_workflow();
    runtime.before_failure = async (method, payload) => {
      expect(method).toBe('Execute');
      const request_id = String(payload.request_id);
      await with_test_redis(async (redis) => {
        await redis.set(request_locked_key(request_id), '1', 'EX', 60);
        await redis.send('DEL', [
          future_key(String(payload.future_id)),
          request_root_key(request_id),
          request_futures_key(request_id),
        ]);
      });
    };

    const response = await post_json(`/${workflow_id}`, { query: 'hi' }, keyed);

    expect(response.status).toBe(503);
    const { request_id } = (await response.json()) as { request_id: string };
    expect(runtime.executed).toHaveLength(1);
    expect(await read_future(String(runtime.executed[0]!.future_id))).toEqual({});
    expect(
      await with_test_redis((redis) => redis.sismember(COMPLETED_REQUESTS_KEY, request_id))
    ).toBe(false);
  });

  test('an agent with no replica running is 503, and no request is recorded', async () => {
    const { workflow_id } = await running_workflow();
    await seed_replica_addresses(null);

    const response = await post_json(`/${workflow_id}`, { query: 'hi' }, keyed);

    expect(response.status).toBe(503);
    expect(await response.json()).toMatchObject({ error_name: 'runtime.not_running' });
    expect(runtime.executed).toEqual([]);
    expect(await with_test_redis((redis) => redis.zcard(OPEN_REQUESTS_KEY))).toBe(0);
  });

  test('a call a replica turns away unqueued, as while it drains, goes to another replica of its agent', async () => {
    const { workflow_id } = await running_workflow();
    const other = await start_fake_runtime();
    try {
      runtime.verdict = 'draining';
      await seed_replica_addresses([runtime.address, other.address]);

      const request_id = await submit(workflow_id);

      expect(other.executed).toEqual([expect.objectContaining({ request_id, parent: '' })]);
      expect(runtime.executed.length).toBeLessThanOrEqual(1);
    } finally {
      await other.stop();
    }
  });

  test('a call a replica could not record (ABORTED) goes to the same replica again', async () => {
    const { workflow_id } = await running_workflow();
    const other = await start_fake_runtime();
    try {
      runtime.verdict = 'aborted_once';
      other.verdict = 'aborted_once';
      await seed_replica_addresses([runtime.address, other.address]);

      const request_id = await submit(workflow_id);

      const sends = [runtime, other]
        .map((replica) => replica.executed.length)
        .sort((a, b) => a - b);
      expect(sends).toEqual([0, 2]);
      const [taker] = [runtime, other].filter((replica) => replica.executed.length === 2);
      expect(taker!.executed).toEqual([
        expect.objectContaining({ request_id }),
        expect.objectContaining({ request_id }),
      ]);
    } finally {
      await other.stop();
    }
  });

  test('a question the endpoint listed is answered at its consumers once the endpoint is gone', async () => {
    const { workflow_id, workflow_group_id } = await running_workflow();
    const request_id = await submit(workflow_id);
    const future_id = 'e4e4e4e4e4e4e4e4';
    await seed_questions(request_id, [
      { future_id, question: { question: 'Go?', input_schema: {} } },
    ]);
    await with_test_redis((redis) =>
      redis.sadd(`${future_key(future_id)}:consumers`, runtime.address)
    );

    const answered = await post_json(
      `/v1/workflow-groups/${workflow_group_id}/workflows/${workflow_id}/requests/${request_id}/answers`,
      { go: true },
      keyed
    );

    expect(answered.status).toBe(202);
    expect(runtime.written).toEqual([
      expect.objectContaining({ future_id, result: '{"go":true}' }),
    ]);
  });

  test('a workflow group deployed with an endpoint gets its calls and answers through it', async () => {
    const { workflow_id, workflow_group_id } = await running_workflow();
    const endpoint = await start_fake_runtime();
    try {
      await seed_endpoint_address(endpoint.address);

      const request_id = await submit(workflow_id);

      expect(endpoint.executed).toEqual([expect.objectContaining({ request_id })]);
      expect(runtime.executed).toEqual([]);

      // The endpoint listed its questions without the address of the replica that asked.
      await seed_questions(request_id, [
        { future_id: 'd3d3d3d3d3d3d3d3', question: { question: 'Go?', input_schema: {} } },
      ]);
      const answered = await post_json(
        `/v1/workflow-groups/${workflow_group_id}/workflows/${workflow_id}/requests/${request_id}/answers`,
        { go: true },
        keyed
      );

      expect(answered.status).toBe(202);
      expect(endpoint.written).toEqual([
        expect.objectContaining({ future_id: 'd3d3d3d3d3d3d3d3', result: '{"go":true}' }),
      ]);
      expect(runtime.written).toEqual([]);
    } finally {
      await seed_endpoint_address(null);
      await endpoint.stop();
    }
  });

  test("a Redis at 85% of its memory limit refuses a new call with 503 and counts it; a stale reading doesn't", async () => {
    const { workflow_id } = await running_workflow();
    const memory = (ratio: number, seconds_ago: number) =>
      with_test_redis((redis) =>
        redis.send('HSET', [
          REDIS_MEMORY_KEY,
          'ratio',
          String(ratio),
          'observed_at',
          String(Date.now() / 1000 - seconds_ago),
          'poll_interval',
          '5',
        ])
      );
    try {
      await memory(0.87, 1);
      const refused = await post_json(`/${workflow_id}`, { query: 'hi' }, keyed);
      expect(refused.status).toBe(503);
      expect(await refused.json()).toMatchObject({
        error_name: 'runtime.redis_full',
        error: 'Redis is 87% full. New calls are refused. Try again in a few minutes.',
      });
      expect(runtime.executed).toHaveLength(0);
      expect(await with_test_redis((redis) => redis.hget(REDIS_MEMORY_KEY, 'refused_calls'))).toBe(
        '1'
      );

      // Below the limit, or read more than 3 polls ago (a Global Controller that stopped).
      await memory(0.84, 1);
      await submit(workflow_id);
      await memory(0.95, 60);
      await submit(workflow_id);
      expect(runtime.executed).toHaveLength(2);
    } finally {
      await with_test_redis((redis) => redis.del(REDIS_MEMORY_KEY));
    }
  });
});

describe('Redis memory stays bounded', () => {
  test('every key the call writes expires within a day, and the request is open until it ends', async () => {
    const { workflow_id } = await running_workflow();
    const request_id = await submit(workflow_id, { query: 'hi', _context: { user: 'ada' } });
    const future_id = String(runtime.executed[0]!.future_id);

    const stored = await with_test_redis(async (redis) => ({
      ttls: await Promise.all(
        [
          `future:${future_id}`,
          request_futures_key(request_id),
          request_root_key(request_id),
          request_context_key(request_id),
        ].map((key) => redis.ttl(key))
      ),
      open: await redis.send('ZSCORE', [OPEN_REQUESTS_KEY, request_id]),
    }));
    for (const ttl of stored.ttls) {
      expect(ttl).toBeGreaterThan(24 * 60 * 60 - 60);
      expect(ttl).toBeLessThanOrEqual(24 * 60 * 60);
    }
    expect(stored.open).not.toBeNull();
  });

  test("an input over the workflow's max input size is 413, recorded without the input, never sent", async () => {
    const { workflow_id } = await running_workflow();
    await with_test_redis((redis) => redis.hset(MAX_INPUT_BYTES_KEY, 'app', String(1024 * 1024)));

    const response = await post_json(`/${workflow_id}`, { query: 'x'.repeat(1100 * 1024) }, keyed);

    expect(response.status).toBe(413);
    const body = (await response.json()) as Record<string, string> & {
      request_id: string;
      error: string;
    };
    expect(body).toEqual({
      request_id: expect.stringMatching(/^[0-9a-f]{32}$/),
      error: 'The input is 1.1 MB. Workflow app accepts at most 1 MB.',
      error_name: 'InputTooLarge',
    });
    expect(runtime.executed).toEqual([]);
    const future_id = await with_test_redis((redis) =>
      redis.get(request_root_key(body.request_id))
    );
    const root = await read_future(future_id!);
    expect(root).toMatchObject({
      service: 'app.Alpha',
      method: 'main',
      failed: '1',
      error: body.error,
      error_name: 'InputTooLarge',
      input_bytes: expect.stringMatching(/^\d+$/),
      created_at: expect.stringMatching(/^\d+$/),
      finished_at: expect.stringMatching(/^\d+$/),
    });
    // HGET, not the HGETALL above: this client reads an all-digit field of HGETALL as an
    // object, not a string.
    const input_bytes = await with_test_redis((redis) =>
      redis.hget(future_key(future_id!), 'input_bytes')
    );
    expect(Number(input_bytes)).toBeGreaterThan(1024 * 1024);
    expect(root).not.toHaveProperty('args');
    expect(
      await with_test_redis((redis) => redis.sismember(COMPLETED_REQUESTS_KEY, body.request_id))
    ).toBe(true);
    expect((await status_of(body.request_id)).body).toEqual({
      request_id: body.request_id,
      status: 'error',
      error: body.error,
    });

    const small = await submit(workflow_id, { query: 'hi' });
    expect(small).toMatch(/^[0-9a-f]{32}$/);
  });

  test.each([
    [10_486, 20 * 1024, '20 KB', '10.2 KB'],
    [10_486, 10_487, '10.3 KB', '10.2 KB'],
    [105, 150, '150 B', '105 B'],
    [1_625_293, 1_625_294, '1.6 MB', '1.5 MB'],
  ])(
    'a limit of %i bytes refuses an input of %i with sizes that differ',
    async (limit_bytes, size_bytes, size, limit) => {
      const { workflow_id } = await running_workflow();
      await with_test_redis((redis) => redis.hset(MAX_INPUT_BYTES_KEY, 'app', String(limit_bytes)));
      const input_of = (query: string) => JSON.stringify({ query, _context: {} });
      const query = 'x'.repeat(size_bytes - input_of('').length);

      const response = await post_json(`/${workflow_id}`, { query }, keyed);

      expect(response.status).toBe(413);
      expect(await response.json()).toMatchObject({
        error: `The input is ${size}. Workflow app accepts at most ${limit}.`,
        error_name: 'InputTooLarge',
      });
    }
  );
});

describe('POST .../requests/<request_id>/answers', () => {
  test.each([false, true])(
    'a failed answer restores the question only before cleanup (locked: %s)',
    async (locked) => {
      const { workflow_id, workflow_group_id } = await running_workflow();
      const request_id = await submit(workflow_id);
      const question = {
        future_id: 'b1b1b1b1b1b1b1b1',
        question: { question: 'Approve?', input_schema: { approve: 'bool' } },
        address: runtime.address,
      };
      await seed_questions(request_id, [question]);
      runtime.before_failure = async (method) => {
        expect(method).toBe('WriteResult');
        if (locked) {
          await with_test_redis((redis) =>
            redis.set(request_locked_key(request_id), '1', 'EX', 60)
          );
        }
      };

      const response = await post_json(
        `/v1/workflow-groups/${workflow_group_id}/workflows/${workflow_id}/requests/${request_id}/answers`,
        { approve: true },
        keyed
      );

      expect(response.status).toBe(503);
      expect(runtime.written).toHaveLength(1);
      const waiting = await with_test_redis((redis) =>
        redis.send('LRANGE', [request_waiting_key(request_id), '0', '-1'])
      );
      expect(waiting).toEqual(locked ? [] : [JSON.stringify(question)]);
    }
  );

  test('answers the oldest live question at the replica that asked it; a question taken or expired is 409', async () => {
    const { workflow_id, workflow_group_id } = await running_workflow();
    const request_id = await submit(workflow_id);
    const now = Date.now();
    const asked = (future_id: string, asked_at: number, expires_at?: number) => ({
      future_id,
      question: { question: `Approve ${future_id}?`, input_schema: { approve: 'bool' } },
      asked_at,
      ...(expires_at === undefined ? {} : { expires_at }),
      agent: 'app.Alpha',
      address: runtime.address,
    });
    // What a review gate asks (core's human_input.review): an object, not a text.
    const review = {
      question: {
        kind: 'review',
        agent: 'app.Alpha',
        method: 'main',
        arguments: { query: '"hi"' },
        reviewers: 'finance',
      },
      input_schema: { approve: 'bool', message: 'str | None' },
    };
    await seed_questions(request_id, [
      asked('a0a0a0a0a0a0a0a0', now - 3000, now - 1000),
      asked('b1b1b1b1b1b1b1b1', now - 2000),
      { ...asked('c2c2c2c2c2c2c2c2', now - 1000, now + 60_000), question: review },
    ]);
    const answers = (question?: string) =>
      `/v1/workflow-groups/${workflow_group_id}/workflows/${workflow_id}/requests/${request_id}/answers` +
      (question ? `?question=${question}` : '');

    const answered = await post_json(answers(), { approve: true }, keyed);

    expect(answered.status).toBe(202);
    expect(await answered.json()).toEqual({ request_id });
    expect(runtime.written).toEqual([
      {
        future_id: 'b1b1b1b1b1b1b1b1',
        request_id,
        result: '{"approve":true}',
        finished_at: expect.stringMatching(/^\d+$/),
      },
    ]);
    const again = await post_json(answers('b1b1b1b1b1b1b1b1'), { approve: true }, keyed);
    expect(again.status).toBe(409);
    expect(await again.json()).toMatchObject({ error: 'requests.not_waiting' });
    const expired = await post_json(answers('a0a0a0a0a0a0a0a0'), { approve: true }, keyed);
    expect(expired.status).toBe(409);
    expect(runtime.written).toHaveLength(1);

    const waiting = {
      id: 'c2c2c2c2c2c2c2c2',
      ...review,
      asked_at: now - 1000,
      expires_at: now + 60_000,
      agent: 'app.Alpha',
    };
    expect((await status_of(request_id)).body).toEqual({
      request_id,
      status: 'input_required',
      question: review,
      questions: [waiting],
    });
    const listed = await call(
      `/v1/workflow-groups/${workflow_group_id}/workflows/${workflow_id}/questions`,
      { headers: keyed }
    );
    expect(await listed.json()).toEqual({ questions: [{ request_id, ...waiting }] });
  });
});

describe('POST .../webhooks/<provider>', () => {
  const GITHUB_SECRET = 'github-secret';
  const SLACK_SECRET = 'slack-secret';

  async function webhook_workflow() {
    const workflow = await running_workflow();
    const webhook = (provider: string, secret: string) => ({
      workflow: 'app',
      workflow_id: workflow.workflow_id,
      provider,
      agent: 'Alpha',
      method: 'on_event',
      events: [],
      secret,
    });
    await seed_webhooks([webhook('github', GITHUB_SECRET), webhook('slack', SLACK_SECRET)]);
    const path = (provider: string) =>
      `/v1/workflow-groups/${workflow.workflow_group_id}/workflows/${workflow.workflow_id}/webhooks/${provider}`;
    return { ...workflow, path };
  }

  const hex_hmac = (secret: string, payload: string) =>
    createHmac('sha256', secret).update(payload).digest('hex');

  test('a signed GitHub delivery queues its event once, with no key; a bad signature is 401', async () => {
    const { path } = await webhook_workflow();
    const delivery = crypto.randomUUID();
    const body = JSON.stringify({ action: 'opened', number: 7 });
    const deliver = (signature: string) =>
      call(path('github'), {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          'x-github-event': 'pull_request',
          'x-github-delivery': delivery,
          'x-hub-signature-256': signature,
        },
        body,
      });

    const forged = await deliver(`sha256=${hex_hmac('not-the-secret', body)}`);
    expect(forged.status).toBe(401);
    expect(await forged.json()).toMatchObject({ error: 'webhooks.invalid_signature' });
    expect(runtime.executed).toEqual([]);

    const queued = await deliver(`sha256=${hex_hmac(GITHUB_SECRET, body)}`);
    expect(queued.status).toBe(202);
    const { request_id } = (await queued.json()) as { request_id: string };
    expect(runtime.executed).toEqual([
      expect.objectContaining({
        request_id,
        service: 'app.Alpha',
        function: 'on_event',
        args: {
          event: {
            provider: 'github',
            type: 'pull_request.opened',
            id: delivery,
            data: { action: 'opened', number: 7 },
          },
        },
      }),
    ]);

    const repeated = await deliver(`sha256=${hex_hmac(GITHUB_SECRET, body)}`);
    expect(repeated.status).toBe(200);
    expect(await repeated.json()).toEqual({ status: 'already received' });
    expect(runtime.executed).toHaveLength(1);
  });

  test("answers Slack's url_verification challenge", async () => {
    const { path } = await webhook_workflow();
    const body = JSON.stringify({ type: 'url_verification', challenge: 'the-challenge' });
    const timestamp = String(Math.floor(Date.now() / 1000));

    const response = await call(path('slack'), {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        'x-slack-request-timestamp': timestamp,
        'x-slack-signature': `v0=${hex_hmac(SLACK_SECRET, `v0:${timestamp}:${body}`)}`,
      },
      body,
    });

    expect(response.status).toBe(200);
    expect(await response.text()).toBe('the-challenge');
    expect(runtime.executed).toEqual([]);
  });
});

describe('a finishing workflow group', () => {
  const finishing_path = (workflow_group_id: string) =>
    `/v1/workflow-groups/${workflow_group_id}/finishing`;
  const set_finishing = (workflow_group_id: string, finishing: boolean, key = TEST_DEPLOY_KEY) =>
    call(finishing_path(workflow_group_id), {
      method: 'PUT',
      headers: { 'content-type': 'application/json', ...bearer(key) },
      body: JSON.stringify({ finishing }),
    });

  test('refuses new calls with 409 and keeps serving the requests it has, until it ends', async () => {
    const { workflow_id, workflow_group_id } = await running_workflow();
    const open_request = await submit(workflow_id);

    const started = await set_finishing(workflow_group_id, true);
    expect(started.status).toBe(200);
    const first = (await started.json()) as { finishing: boolean; since: string };
    expect(first).toMatchObject({ finishing: true });
    expect(Date.parse(first.since)).not.toBeNaN();
    // Starting again keeps the first time.
    expect(await (await set_finishing(workflow_group_id, true)).json()).toEqual(first);
    const read = await call(finishing_path(workflow_group_id), {
      headers: bearer(TEST_DEPLOY_KEY),
    });
    expect(await read.json()).toEqual(first);

    const refused = await post_json(`/${workflow_id}`, { query: 'hi' }, keyed);
    expect(refused.status).toBe(409);
    expect(await refused.json()).toMatchObject({ error_name: 'requests.finishing' });
    expect(runtime.executed).toHaveLength(1);
    expect((await status_of(open_request)).status).toBe(200);
    const questions = await call(
      `/v1/workflow-groups/${workflow_group_id}/workflows/${workflow_id}/questions`,
      { headers: keyed }
    );
    expect(questions.status).toBe(200);

    const ended = await set_finishing(workflow_group_id, false);
    expect(await ended.json()).toEqual({ finishing: false, since: null });
    await submit(workflow_id);
    expect(runtime.executed).toHaveLength(2);
  });

  test("takes a group's own key on Docker, not another key", async () => {
    const other_key = 'another-groups-key';
    const other = await running_workflow(other_key);
    const { workflow_group_id } = await running_workflow();
    const read_finishing = (group_id: string, key: string) =>
      call(finishing_path(group_id), { headers: bearer(key) });

    expect((await read_finishing(other.workflow_group_id, other_key)).status).toBe(200);
    expect((await set_finishing(workflow_group_id, true, other_key)).status).toBe(401);
    expect((await set_finishing(workflow_group_id, true, TEST_API_KEY)).status).toBe(200);
    expect((await set_finishing(workflow_group_id, true, 'not-a-key')).status).toBe(401);
  });

  test('answers a webhook event 503 and keeps none of it, so a provider that retries can send it again', async () => {
    const workflow = await running_workflow();
    await seed_webhooks([
      {
        workflow: 'app',
        workflow_id: workflow.workflow_id,
        provider: 'github',
        agent: 'Alpha',
        method: 'on_event',
        events: [],
        secret: 'github-secret',
      },
    ]);
    await set_finishing(workflow.workflow_group_id, true);
    const body = JSON.stringify({ action: 'opened' });
    const deliver = () =>
      call(
        `/v1/workflow-groups/${workflow.workflow_group_id}/workflows/${workflow.workflow_id}/webhooks/github`,
        {
          method: 'POST',
          headers: {
            'content-type': 'application/json',
            'x-github-event': 'pull_request',
            'x-github-delivery': 'delivery-1',
            'x-hub-signature-256': `sha256=${createHmac('sha256', 'github-secret').update(body).digest('hex')}`,
          },
          body,
        }
      );

    const refused = await deliver();
    expect(refused.status).toBe(503);
    expect(await refused.json()).toMatchObject({ error: 'webhooks.finishing' });
    expect(runtime.executed).toEqual([]);

    // Not remembered as received: once finishing ends, the provider's retry is queued.
    await set_finishing(workflow.workflow_group_id, false);
    expect((await deliver()).status).toBe(202);
  });

  test("still answers a provider's url_verification challenge", async () => {
    const workflow = await running_workflow();
    await seed_webhooks([
      {
        workflow: 'app',
        workflow_id: workflow.workflow_id,
        provider: 'slack',
        agent: 'Alpha',
        method: 'on_event',
        events: [],
        secret: 'slack-secret',
      },
    ]);
    await set_finishing(workflow.workflow_group_id, true);
    const body = JSON.stringify({ type: 'url_verification', challenge: 'the-challenge' });
    const timestamp = String(Math.floor(Date.now() / 1000));
    const signature = createHmac('sha256', 'slack-secret')
      .update(`v0:${timestamp}:${body}`)
      .digest('hex');

    const response = await call(
      `/v1/workflow-groups/${workflow.workflow_group_id}/workflows/${workflow.workflow_id}/webhooks/slack`,
      {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          'x-slack-request-timestamp': timestamp,
          'x-slack-signature': `v0=${signature}`,
        },
        body,
      }
    );

    expect(response.status).toBe(200);
    expect(await response.text()).toBe('the-challenge');
    expect(runtime.executed).toEqual([]);
    await set_finishing(workflow.workflow_group_id, false);
  });
});
