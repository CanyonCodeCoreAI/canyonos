// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { afterAll, beforeAll, beforeEach, describe, expect, test } from 'bun:test';
import { eq } from 'drizzle-orm';

import { db } from '@api/db/client';
import { workflows } from '@api/db/schema';
import { request_context_key } from '@api/modules/runtime/runtime.contract';
import { config } from '@core/env';

import { REQUEST_EVENTS_CHANNEL } from '../modules/registry/registry.contract';
import { with_group_redis } from '../modules/registry/registry.source';
import { group_workflow, setupE2ETests } from './e2e.setup';
import {
  read_max_cost_per_request,
  read_on_max_cost,
  reset_controller,
  seed_endpoint,
  seed_request,
  seed_running_workflow,
  TEST_WORKFLOW,
  with_test_redis,
} from './redis-test.utils';
import { seed_replica_addresses, start_fake_runtime } from './runtime-test.utils';
import { bearer, create_test_workflow, TEST_API_KEY } from './workflow-test.utils';
import type { BudgetQuestion } from '../modules/budget/budget.types';
import type { FakeRuntime } from './runtime-test.utils';

setupE2ETests();

const headers = bearer(TEST_API_KEY);

const OVER_MAX_COST: BudgetQuestion = {
  reason: 'max_cost',
  agent: 'app.Reviewer',
  max_cost: 0.05,
  cost: 0.06,
  requested: 0.05,
};
const OVER_SPEND_CAP: BudgetQuestion = {
  reason: 'spend_cap',
  agent: 'app.Reviewer',
  cap_usd: 10,
  spent_usd: 12,
};

// The root call of a request sent to the test workflow.
const ROOT = { service: `${TEST_WORKFLOW}.Workflow` };

let runtime: FakeRuntime;

beforeAll(async () => {
  runtime = await start_fake_runtime();
});

afterAll(async () => {
  await runtime.stop();
});

/** Calls the workflow at its root with `body` and returns the request's id. */
async function submit(workflow_id: string, body: unknown): Promise<string> {
  const response = await fetch(`${config.app.apiUrl}/${workflow_id}`, {
    method: 'POST',
    headers,
    body: JSON.stringify(body),
  });
  return ((await response.json()) as { request_id: string }).request_id;
}

/** A running workflow serving `Workflow.main()` at its root, with the fake runtime as the
 * agent's replica. */
async function budget_workflow(): Promise<string> {
  const { workflow_id } = await create_test_workflow({ name: 'Budget Workflow' });
  await seed_running_workflow(workflow_id, { prompts: {} });
  await seed_endpoint({
    routes: JSON.stringify([
      { workflow: TEST_WORKFLOW, workflow_id, agent: 'Workflow', method: 'main', arguments: [] },
    ]),
  });
  await seed_replica_addresses([runtime.address], `${TEST_WORKFLOW}.Workflow`);
  return workflow_id;
}

describe('workflow budget', () => {
  beforeEach(reset_controller);

  test("reports the workflow's model calls whose cost was not fully recorded, and no other workflow's", async () => {
    const workflow_id = await budget_workflow();
    const empty = await group_workflow(workflow_id).budget.get({ $headers: headers });
    expect(empty.data!.cost_gaps).toEqual({
      no_usage: 0,
      no_price: 0,
      no_future_id: 0,
      no_future_id_cost: 0,
      late_calls: 0,
      late_cost: 0,
      lost_writes: 0,
      lost_cost: 0,
      unknown_host: 0,
      unknown_hosts: {},
    });
    // As the LLM gateway writes them (llm_gateway/ledger.py).
    const seeded: Record<string, Record<string, string>> = {
      [`request:cost_gaps:${TEST_WORKFLOW}`]: {
        no_usage: '2',
        no_price: '3',
        late_calls: '1',
        late_cost: '0.0125',
        unknown_host: '4',
      },
      [`request:cost_gaps:${TEST_WORKFLOW}:hosts`]: { 'api.example.com': '4' },
      'request:cost_gaps:other': { no_usage: '9' },
    };
    await with_test_redis(async (redis) => {
      for (const [key, fields] of Object.entries(seeded)) {
        for (const [field, value] of Object.entries(fields)) await redis.hset(key, field, value);
      }
    });

    const res = await group_workflow(workflow_id).budget.get({ $headers: headers });

    expect(res.error).toBeNull();
    expect(res.data!.cost_gaps).toEqual({
      no_usage: 2,
      no_price: 3,
      no_future_id: 0,
      no_future_id_cost: 0,
      late_calls: 1,
      late_cost: 0.0125,
      lost_writes: 0,
      lost_cost: 0,
      unknown_host: 4,
      unknown_hosts: { 'api.example.com': 4 },
    });
  });

  test("lists the workflow's requests with a max cost and those paused on a budget question, and no other workflow's", async () => {
    const workflow_id = await budget_workflow();
    await seed_request('paused', {
      max_cost: 0.05,
      cost: 0.06,
      waiting: [OVER_MAX_COST],
      future: ROOT,
    });
    await seed_request('capped', { waiting: [OVER_SPEND_CAP], future: ROOT });
    await seed_request('running', { max_cost: 1, cost: 0.2, future: ROOT });
    await seed_request('done', { max_cost: 1, cost: 0.4, future: { ...ROOT, result: '"ok"' } });
    await seed_request('failed', { max_cost: 1, future: ROOT, result: { failed: '1' } });
    await seed_request('asking', { waiting: [{ input: 'Which repo?' }], future: ROOT });
    await seed_request('other', {
      max_cost: 1,
      waiting: [OVER_MAX_COST],
      future: { service: 'other.Workflow' },
    });

    const res = await group_workflow(workflow_id).budget.get({ $headers: headers });

    expect(res.error).toBeNull();
    expect(res.data!.max_cost_per_request).toBeNull();
    const by_id = Object.fromEntries(
      res.data!.requests.map((request) => [request.request_id, request])
    );
    expect(by_id).toEqual({
      paused: {
        request_id: 'paused',
        max_cost: 0.05,
        cost: 0.06,
        question: OVER_MAX_COST,
      },
      capped: {
        request_id: 'capped',
        max_cost: null,
        cost: 0,
        question: OVER_SPEND_CAP,
      },
      running: { request_id: 'running', max_cost: 1, cost: 0.2, question: null },
      done: { request_id: 'done', max_cost: 1, cost: 0.4, question: null },
      failed: { request_id: 'failed', max_cost: 1, cost: 0, question: null },
    });
  });

  test('the max cost per request is set under the workflow name a call reads it by, and null clears it', async () => {
    const workflow_id = await budget_workflow();
    const budget = group_workflow(workflow_id).budget;

    const set = await budget['max-cost-per-request'].put(
      { max_cost_per_request: 0.25 },
      { headers }
    );

    expect(set.data?.max_cost_per_request).toBe(0.25);
    expect(await read_max_cost_per_request(TEST_WORKFLOW)).toBe('0.25');
    expect((await budget.get({ $headers: headers })).data?.max_cost_per_request).toBe(0.25);

    const cleared = await budget['max-cost-per-request'].put(
      { max_cost_per_request: null },
      { headers }
    );

    expect(cleared.data?.max_cost_per_request).toBeNull();
    expect(await read_max_cost_per_request(TEST_WORKFLOW)).toBeNull();
  });

  test('a max cost per request of 0 is 422 and nothing is stored', async () => {
    const workflow_id = await budget_workflow();

    const res = await group_workflow(workflow_id).budget['max-cost-per-request'].put(
      { max_cost_per_request: 0 },
      { headers }
    );

    expect(res.error?.status as number).toBe(422);
    expect(await read_max_cost_per_request(TEST_WORKFLOW)).toBeNull();
  });

  test('on_max_cost is ask until set, and is set under the workflow name the Local Controllers read', async () => {
    const workflow_id = await budget_workflow();
    const budget = group_workflow(workflow_id).budget;

    expect((await budget.get({ $headers: headers })).data?.on_max_cost).toEqual({ action: 'ask' });

    const set = await budget['on-max-cost'].put(
      { action: 'switch_model', model: 'gpt-4o-mini' },
      { headers }
    );

    expect(set.data?.on_max_cost).toEqual({ action: 'switch_model', model: 'gpt-4o-mini' });
    expect(await read_on_max_cost(TEST_WORKFLOW)).toBe(
      '{"action":"switch_model","model":"gpt-4o-mini"}'
    );

    const stop = await budget['on-max-cost'].put({ action: 'stop' }, { headers });

    expect(stop.data?.on_max_cost).toEqual({ action: 'stop' });
    expect(await read_on_max_cost(TEST_WORKFLOW)).toBe('{"action":"stop"}');

    const ask = await budget['on-max-cost'].put(
      { action: 'ask', approve_amount: 0.25 },
      { headers }
    );

    expect(ask.data?.on_max_cost).toEqual({ action: 'ask', approve_amount: 0.25 });
    expect(await read_on_max_cost(TEST_WORKFLOW)).toBe('{"action":"ask","approve_amount":0.25}');
  });

  test('ask with an approve_amount of 0 is 422 and nothing is stored', async () => {
    const workflow_id = await budget_workflow();

    const res = await group_workflow(workflow_id).budget['on-max-cost'].put(
      { action: 'ask', approve_amount: 0 },
      { headers }
    );

    expect(res.error?.status as number).toBe(422);
    expect(await read_on_max_cost(TEST_WORKFLOW)).toBeNull();
  });

  test('switch_model without a model is 422 and nothing is stored', async () => {
    const workflow_id = await budget_workflow();

    const res = await group_workflow(workflow_id).budget['on-max-cost'].put(
      { action: 'switch_model', model: '' },
      { headers }
    );

    expect(res.error?.status as number).toBe(422);
    expect(await read_on_max_cost(TEST_WORKFLOW)).toBeNull();
  });

  test("a call that sets no max cost gets its workflow's default, one that sets it keeps it, and either's is stored for the budget", async () => {
    const workflow_id = await budget_workflow();
    await group_workflow(workflow_id).budget['max-cost-per-request'].put(
      { max_cost_per_request: 0.25 },
      { headers }
    );
    const queued = async (body: unknown) => {
      const request_id = await submit(workflow_id, body);
      return with_test_redis(async (redis) => [
        JSON.parse((await redis.get(request_context_key(request_id)))!),
        await redis.get(`request:${request_id}:max_cost`),
      ]);
    };

    expect(await queued({})).toEqual([{ max_cost: 0.25 }, '0.25']);
    expect(await queued({ _context: { max_cost: 1 } })).toEqual([{ max_cost: 1 }, '1']);
  });

  test('a _context.max_cost that is not a positive number is 400 requests.invalid_context', async () => {
    const workflow_id = await budget_workflow();
    for (const max_cost of ['abc', null, 0, -1]) {
      const response = await fetch(`${config.app.apiUrl}/${workflow_id}`, {
        method: 'POST',
        headers,
        body: JSON.stringify({ _context: { max_cost } }),
      });
      expect(response.status).toBe(400);
      expect(await response.json()).toMatchObject({ error_name: 'requests.invalid_context' });
    }
  });

  test('/status is waiting_for_approval while the oldest question is a budget question, else input_required', async () => {
    const workflow_id = await budget_workflow();
    const status_with = async (waiting: unknown[]) => {
      const request_id = await submit(workflow_id, {});
      await seed_request(request_id, { waiting });
      const status = await fetch(`${config.app.apiUrl}/status/${request_id}`, { headers });
      return ((await status.json()) as { status: string }).status;
    };

    expect(await status_with([OVER_SPEND_CAP, { input: 'Which repo?' }])).toBe(
      'waiting_for_approval'
    );
    expect(await status_with([{ input: 'Which repo?' }, OVER_MAX_COST])).toBe('input_required');
  });

  test("an answer goes to the replica that asked the request's budget question", async () => {
    const workflow_id = await budget_workflow();
    await seed_request('paused', {
      max_cost: 0.05,
      cost: 0.06,
      waiting: [{ input: 'Which repo?' }, OVER_MAX_COST],
      asked_by: runtime.address,
      future: ROOT,
    });
    runtime.written.length = 0;

    const res = await group_workflow(workflow_id).budget.requests.paused!.answer.post(
      { approve: true },
      { headers }
    );

    expect(res.error).toBeNull();
    expect(runtime.written).toEqual([
      expect.objectContaining({ future_id: 'paused-1', result: JSON.stringify({ approve: true }) }),
    ]);
  });

  test('an answer for a request with no budget question waiting is 404 budget.no_question', async () => {
    const workflow_id = await budget_workflow();
    await seed_request('asking', { waiting: [{ input: 'Which repo?' }], future: ROOT });
    runtime.written.length = 0;

    const res = await group_workflow(workflow_id).budget.requests.asking!.answer.post(
      { approve: true },
      { headers }
    );

    expect(res.error?.status as number).toBe(404);
    expect(res.error?.value).toMatchObject({ error: 'budget.no_question' });
    expect(runtime.written).toEqual([]);
  });

  test("an answer through one workflow's budget for another workflow's request is 404 budget.no_question", async () => {
    const workflow_id = await budget_workflow();
    await seed_request('other', {
      waiting: [OVER_MAX_COST],
      future: { service: 'other.Workflow' },
    });
    runtime.written.length = 0;

    const res = await group_workflow(workflow_id).budget.requests.other!.answer.post(
      { approve: true },
      { headers }
    );

    expect(res.error?.status as number).toBe(404);
    expect(res.error?.value).toMatchObject({ error: 'budget.no_question' });
    expect(runtime.written).toEqual([]);
  });
});

describe('request events', () => {
  test("an event published in the workflow group's Redis arrives on its stream, and the stream unsubscribes once the caller goes", async () => {
    const { workflow_id } = await create_test_workflow({ name: 'Events Workflow' });
    await db
      .update(workflows)
      .set({ redis_port: config.canyonos.redisPort })
      .where(eq(workflows.id, workflow_id));
    const in_redis = <T>(operation: (redis: Bun.RedisClient) => Promise<T>) =>
      with_group_redis(workflow_id, operation);
    const until_subscribers = async (count: number) => {
      const numsub = (redis: Bun.RedisClient) =>
        redis.send('PUBSUB', ['NUMSUB', REQUEST_EVENTS_CHANNEL]) as Promise<[string, number]>;
      while ((await in_redis(numsub))?.[1] !== count) await Bun.sleep(20);
    };
    const event = {
      request_id: 'paused',
      status: 'waiting_for_approval',
      question: { id: 'future-1', question: OVER_MAX_COST },
    };

    const caller = new AbortController();
    const opened = fetch(`${config.app.apiUrl}/v1/workflow-groups/${workflow_id}/events`, {
      headers,
      signal: caller.signal,
    });
    await until_subscribers(1);
    await in_redis((redis) => redis.publish(REQUEST_EVENTS_CHANNEL, JSON.stringify(event)));
    const res = await opened;
    const { value } = await res.body!.getReader().read();

    expect(res.status).toBe(200);
    expect(res.headers.get('content-type')).toBe('text/event-stream');
    expect(new TextDecoder().decode(value)).toBe(`data: ${JSON.stringify(event)}\n\n`);
    caller.abort();
    await until_subscribers(0);
  });

  test("the stream ends when the API's Redis connection drops, so the caller can reconnect", async () => {
    const { workflow_id } = await create_test_workflow({ name: 'Dropped Events Workflow' });
    await db
      .update(workflows)
      .set({ redis_port: config.canyonos.redisPort })
      .where(eq(workflows.id, workflow_id));
    const opened = fetch(`${config.app.apiUrl}/v1/workflow-groups/${workflow_id}/events`, {
      headers,
    });
    const subscribers = (redis: Bun.RedisClient) =>
      redis.send('PUBSUB', ['NUMSUB', REQUEST_EVENTS_CHANNEL]) as Promise<[string, number]>;
    while ((await with_group_redis(workflow_id, subscribers))?.[1] !== 1) await Bun.sleep(20);

    await with_group_redis(workflow_id, (redis) =>
      redis.send('CLIENT', ['KILL', 'TYPE', 'pubsub'])
    );

    const { done } = await (await opened).body!.getReader().read();
    expect(done).toBe(true);
  });
});
