// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import * as grpc from '@grpc/grpc-js';
import { loadSync } from '@grpc/proto-loader';

import {
  future_key,
  request_waiting_key,
  ROUTING_ADDRESSES_KEY,
  RUNTIME_AGENT,
} from '@api/modules/runtime/runtime.contract';
import { LOCAL_CONTROLLER_PROTO } from '@api/modules/runtime/runtime.grpc';

import { TEST_WORKFLOW, with_test_redis } from './redis-test.utils';

/** What the fake runtime answers an Execute with: queued, refused by governance, turned away
 * unqueued, as a draining replica does, or ABORTED once, as a replica that could not record
 * that it took the call does, then queued. */
export type ExecuteVerdict =
  | 'queued'
  | 'draining'
  | 'aborted_once'
  | { error_name: string; error: string };

/** The agent the tests' workflows call, as the routing table names it. */
export const TEST_AGENT = `${TEST_WORKFLOW}.Alpha`;

/** A Local Controller that takes the API's calls as a replica of an agent does, and records
 * them: a refused call's future fails, as the real one's admission does. */
export interface FakeRuntime {
  readonly address: string;
  readonly executed: Record<string, unknown>[];
  /** Each Execute payload as its JSON text came, before JavaScript reads its numbers. */
  readonly execute_texts: string[];
  readonly written: Record<string, unknown>[];
  verdict: ExecuteVerdict;
  before_failure?: (
    method: 'Execute' | 'WriteResult',
    payload: Record<string, unknown>
  ) => Promise<void>;
  stop(): Promise<void>;
}

type Callback = (error: grpc.ServiceError | null, reply: { response: string }) => void;
type JsonCall = grpc.ServerUnaryCall<{ response: string }, { response: string }>;

export async function start_fake_runtime(): Promise<FakeRuntime> {
  const loaded = grpc.loadPackageDefinition(
    loadSync(LOCAL_CONTROLLER_PROTO, { keepCase: true })
  ) as unknown as {
    local_controller: { LocalController: { service: grpc.ServiceDefinition } };
  };
  const server = new grpc.Server();
  const runtime: Omit<FakeRuntime, 'address' | 'stop'> = {
    executed: [],
    execute_texts: [],
    written: [],
    verdict: 'queued',
  };
  const respond_with_failure = (before_failure: Promise<void>, callback: Callback) => {
    void before_failure.then(
      () =>
        callback(
          Object.assign(new Error('Simulated runtime failure'), {
            code: grpc.status.FAILED_PRECONDITION,
            details: 'Simulated runtime failure',
            metadata: new grpc.Metadata(),
          }),
          { response: '' }
        ),
      (error: grpc.ServiceError) => callback(error, { response: '' })
    );
  };
  server.addService(loaded.local_controller.LocalController.service, {
    Execute: (call: JsonCall, callback: Callback) => {
      const payload = JSON.parse(call.request.response) as Record<string, unknown>;
      runtime.executed.push(payload);
      runtime.execute_texts.push(call.request.response);
      if (runtime.before_failure) {
        respond_with_failure(runtime.before_failure('Execute', payload), callback);
        return;
      }
      const verdict = runtime.verdict;
      if (verdict === 'queued') {
        callback(null, { response: 'Request queued successfully' });
        return;
      }
      if (verdict === 'aborted_once') {
        runtime.verdict = 'queued';
        callback(
          Object.assign(new Error('Could not record the call. Send it again.'), {
            code: grpc.status.ABORTED,
            details: 'Could not record the call. Send it again.',
            metadata: new grpc.Metadata(),
          }),
          { response: '' }
        );
        return;
      }
      if (verdict === 'draining') {
        callback(
          Object.assign(new Error('Replica is draining'), {
            code: grpc.status.UNAVAILABLE,
            details: 'Replica is draining',
            metadata: new grpc.Metadata(),
          }),
          { response: '' }
        );
        return;
      }
      void fail_future(String(payload.future_id), verdict).then(() =>
        callback(null, { response: JSON.stringify({ refused: verdict }) })
      );
    },
    WriteResult: (call: JsonCall, callback: Callback) => {
      const payload = JSON.parse(call.request.response) as Record<string, unknown>;
      runtime.written.push(payload);
      if (runtime.before_failure) {
        respond_with_failure(runtime.before_failure('WriteResult', payload), callback);
        return;
      }
      callback(null, { response: 'Result written' });
    },
  });
  const port = await new Promise<number>((resolve, reject) =>
    server.bindAsync('127.0.0.1:0', grpc.ServerCredentials.createInsecure(), (error, bound) =>
      error ? reject(error) : resolve(bound)
    )
  );
  return Object.assign(runtime, {
    address: `127.0.0.1:${port}`,
    stop: () => new Promise<void>((resolve) => server.tryShutdown(() => resolve())),
  });
}

async function fail_future(future_id: string, refusal: { error_name: string; error: string }) {
  await with_test_redis((redis) =>
    redis.send('HSET', [future_key(future_id), 'failed', '1', ...Object.entries(refusal).flat()])
  );
}

/** Publishes `addresses` as the replicas of `agent`, the way the reconciler routes them; none
 * for null. */
export async function seed_replica_addresses(
  addresses: readonly string[] | null,
  agent: string = TEST_AGENT
): Promise<void> {
  await with_test_redis(async (redis) => {
    if (addresses === null) await redis.send('HDEL', [ROUTING_ADDRESSES_KEY, agent]);
    else await redis.hset(ROUTING_ADDRESSES_KEY, agent, JSON.stringify(addresses));
  });
}

/** Publishes `address` as the endpoint of a workflow group deployed before calls went straight
 * to its agents; none for null. */
export async function seed_endpoint_address(address: string | null): Promise<void> {
  await seed_replica_addresses(address === null ? null : [address], RUNTIME_AGENT);
}

/** Writes `fields` into the hash of call `future_id`, as a replica writes its outcome. */
export async function write_future(
  future_id: string,
  fields: Record<string, string>
): Promise<void> {
  await with_test_redis((redis) =>
    redis.send('HSET', [future_key(future_id), ...Object.entries(fields).flat()])
  );
}

export async function read_future(future_id: string): Promise<Record<string, string>> {
  return with_test_redis((redis) => redis.hgetall(future_key(future_id)));
}

/** Lists `questions`, oldest first, as waiting on request `request_id`, the way its Local
 * Controller does. */
export async function seed_questions(
  request_id: string,
  questions: readonly Record<string, unknown>[]
): Promise<void> {
  await with_test_redis(async (redis) => {
    for (const question of questions) {
      await redis.send('LPUSH', [request_waiting_key(request_id), JSON.stringify(question)]);
    }
  });
}
