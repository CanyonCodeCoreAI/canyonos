// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { isIP } from 'node:net';
import { checkServerIdentity } from 'node:tls';

import * as grpc from '@grpc/grpc-js';
import { loadSync } from '@grpc/proto-loader';

import { config } from '@core/env';
import { LOG_DOMAINS, logger } from '@core/logger';

// The one place the API speaks gRPC: each replica of a workflow group runs a Local Controller,
// whose `LocalController` service (core's controller/proto/local_controller.proto, read from its
// one copy) takes and answers a JSON text. Nothing gRPC leaves this file.

export const LOCAL_CONTROLLER_PROTO = new URL(
  '../../../../core/canyonos_core/controller/proto/local_controller.proto',
  import.meta.url
).pathname;

/** How long one call may wait for its answer before it is sent again. */
const CALL_DEADLINE_MS = 10_000;
const FIRST_BACKOFF_MS = 500;
const MAX_BACKOFF_MS = 8_000;
/** The replicas the API keeps a connection to; past this, the one used least recently is
 * closed once its calls finish. */
const MAX_OPEN_CLIENTS = 1024;

// As core's GRPC_CHANNEL_OPTIONS, so an idle connection that died is noticed, and a call's
// input up to a workflow's largest `max_input_mb` fits in one message (core's MAX_MESSAGE_BYTES).
const MAX_MESSAGE_BYTES = 64 * 1024 * 1024;
const CHANNEL_OPTIONS: grpc.ChannelOptions = {
  'grpc.keepalive_time_ms': 30_000,
  'grpc.keepalive_timeout_ms': 10_000,
  'grpc.keepalive_permit_without_calls': 1,
  'grpc.http2.max_pings_without_data': 0,
  'grpc.max_receive_message_length': MAX_MESSAGE_BYTES,
  'grpc.max_send_message_length': MAX_MESSAGE_BYTES,
};

/** The codes a call is sent again on: the replica did not answer, as while it restarts, or
 * could not record that it took the call (ABORTED). Execute skips a call any replica already
 * took, so sending one again is safe. */
const RETRIED: ReadonlySet<grpc.status> = new Set([
  grpc.status.UNAVAILABLE,
  grpc.status.DEADLINE_EXCEEDED,
  grpc.status.ABORTED,
]);
/** The code of a call that never reached the replica, or that it turned away without taking
 * it, as while it drains: the call may go to another replica, as core's _on_forwarded does. A
 * call that timed out or was ABORTED may have been taken, so it goes to the same replica
 * again. */
const NEVER_TAKEN = grpc.status.UNAVAILABLE;

const runtime_logger = logger.child({ domain: LOG_DOMAINS.RUNTIME });

/** Where a replica's Local Controller listens, and the client certificate its workflow group's
 * CA signed, all PEM, when its internal traffic is mutual TLS. */
export interface RuntimeTarget {
  readonly address: string;
  readonly tls: { readonly ca: string; readonly cert: string; readonly key: string } | null;
}

/** A call no replica took: `unanswered` when none answered, after every attempt. */
export class RuntimeCallFailed extends Error {
  constructor(
    message: string,
    readonly unanswered: boolean,
    options?: ErrorOptions
  ) {
    super(message, options);
    this.name = 'RuntimeCallFailed';
  }
}

type JsonCall = (
  request: { response: string },
  options: grpc.CallOptions,
  callback: (error: grpc.ServiceError | null, reply?: { response?: string }) => void
) => void;

interface LocalControllerClient extends grpc.Client {
  Execute: JsonCall;
  WriteResult: JsonCall;
}

type LocalControllerConstructor = new (
  address: string,
  credentials: grpc.ChannelCredentials,
  options: grpc.ChannelOptions
) => LocalControllerClient;

let local_controller: LocalControllerConstructor | null = null;

function local_controller_class(): LocalControllerConstructor {
  if (!local_controller) {
    const loaded = grpc.loadPackageDefinition(
      loadSync(LOCAL_CONTROLLER_PROTO, { keepCase: true })
    ) as unknown as { local_controller: { LocalController: LocalControllerConstructor } };
    local_controller = loaded.local_controller.LocalController;
  }
  return local_controller;
}

/** A connection to one replica, with the calls it has in flight. One taken out of `clients`
 * closes once they finish. */
interface OpenClient {
  readonly client: LocalControllerClient;
  in_flight: number;
  retired: boolean;
}

/** By client_key, least recently used first: a Map keeps insert order, and each use moves its
 * entry to the end. */
const clients = new Map<string, OpenClient>();

const client_key = ({ address, tls }: RuntimeTarget): string => `${address}\n${tls?.cert ?? ''}`;

function retire(open: OpenClient): void {
  open.retired = true;
  if (open.in_flight === 0) open.client.close();
}

function client_of(target: RuntimeTarget): OpenClient {
  const { address, tls } = target;
  const key = client_key(target);
  const found = clients.get(key);
  if (found) {
    clients.delete(key);
    clients.set(key, found);
    return found;
  }
  const host = address.slice(0, address.lastIndexOf(':'));
  // Bun refuses an IP as the TLS server name (a venv replica's address), so send a name and check the IP.
  const by_ip = isIP(host) !== 0;
  const credentials = tls
    ? grpc.credentials.createSsl(
        Buffer.from(tls.ca),
        Buffer.from(tls.key),
        Buffer.from(tls.cert),
        by_ip ? { checkServerIdentity: (_name, cert) => checkServerIdentity(host, cert) } : {}
      )
    : grpc.credentials.createInsecure();
  const LocalController = local_controller_class();
  const open: OpenClient = {
    client: new LocalController(
      address,
      credentials,
      by_ip ? { ...CHANNEL_OPTIONS, 'grpc.ssl_target_name_override': 'localhost' } : CHANNEL_OPTIONS
    ),
    in_flight: 0,
    retired: false,
  };
  clients.set(key, open);
  if (clients.size > MAX_OPEN_CLIENTS) {
    const [oldest_key, oldest] = clients.entries().next().value!;
    clients.delete(oldest_key);
    retire(oldest);
  }
  return open;
}

/** Closes the connection to `target` once its calls finish: one that failed waits out a
 * growing backoff before it connects again, which would fail the next calls at once after the
 * replica is back. */
function forget_client(target: RuntimeTarget, open: OpenClient): void {
  const key = client_key(target);
  if (clients.get(key) === open) clients.delete(key);
  retire(open);
}

async function call_once(
  open: OpenClient,
  method: 'Execute' | 'WriteResult',
  text: string
): Promise<string> {
  open.in_flight += 1;
  try {
    return await new Promise((resolve, reject) => {
      open.client[method].call(
        open.client,
        { response: text },
        { deadline: Date.now() + CALL_DEADLINE_MS },
        (error, reply) => (error ? reject(error) : resolve(reply?.response ?? ''))
      );
    });
  } finally {
    open.in_flight -= 1;
    if (open.retired && open.in_flight === 0) open.client.close();
  }
}

const is_service_error = (error: unknown): error is grpc.ServiceError =>
  error instanceof Error && typeof (error as Partial<grpc.ServiceError>).code === 'number';

/** Sends `payload` as JSON with `method` until a replica answers, as core's call_with_retry
 * does; its answer's text, or RuntimeCallFailed. It goes to the first of `targets`, and to the
 * next one only when the last did not take it (NEVER_TAKEN). */
async function send(
  targets: readonly RuntimeTarget[],
  method: 'Execute' | 'WriteResult',
  payload: unknown
): Promise<string> {
  const text = JSON.stringify(payload);
  const attempts = config.runtime.callAttempts;
  let backoff_ms = FIRST_BACKOFF_MS;
  let index = 0;
  for (let attempt = 1; ; attempt += 1) {
    const target = targets[index % targets.length]!;
    const open = client_of(target);
    try {
      return await call_once(open, method, text);
    } catch (error) {
      forget_client(target, open);
      const retried = is_service_error(error) && RETRIED.has(error.code);
      if (!retried || attempt >= attempts) {
        const reason = is_service_error(error) ? error.details : String(error);
        throw new RuntimeCallFailed(reason, retried, { cause: error });
      }
      if (is_service_error(error) && error.code === NEVER_TAKEN) index += 1;
      runtime_logger.warn('A replica did not answer; sending the call again', {
        address: target.address,
        next_address: targets[index % targets.length]!.address,
        method,
        attempt,
        attempts,
        backoff_ms,
      });
      await Bun.sleep(backoff_ms);
      backoff_ms = Math.min(backoff_ms * 2, MAX_BACKOFF_MS);
    }
  }
}

/** Hands a call to the first of `targets` that takes it, each a replica of its agent, to
 * queue; its answer's text. */
export const execute = (targets: readonly RuntimeTarget[], payload: unknown): Promise<string> =>
  send(targets, 'Execute', payload);

/** Hands the replica at `target` a call's result, which it writes and passes on to the code
 * waiting for it. */
export const write_result = async (target: RuntimeTarget, payload: unknown): Promise<void> => {
  await send([target], 'WriteResult', payload);
};
