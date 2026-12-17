// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import * as grpc from '@grpc/grpc-js';
import { loadSync } from '@grpc/proto-loader';

import { config } from '@core/env';
import { LOG_DOMAINS, logger } from '@core/logger';

// The one place the API speaks gRPC: a workflow group's runtime is a Local Controller, whose
// `LocalController` service (core's controller/proto/local_controller.proto, read from its one
// copy) takes and answers a JSON text. Nothing gRPC leaves this file.

export const LOCAL_CONTROLLER_PROTO = new URL(
  '../../../../core/canyonos_core/controller/proto/local_controller.proto',
  import.meta.url
).pathname;

/** How long one call may wait for its answer before it is sent again. */
const CALL_DEADLINE_MS = 10_000;
const FIRST_BACKOFF_MS = 500;
const MAX_BACKOFF_MS = 8_000;
/** The runtimes the API keeps a connection to; the oldest is closed past this. */
const MAX_OPEN_CLIENTS = 64;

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

/** The codes a call is sent again on: the runtime did not answer, as while it restarts. Its
 * Execute skips a call it already took, so sending one again is safe. */
const RETRIED: ReadonlySet<grpc.status> = new Set([
  grpc.status.UNAVAILABLE,
  grpc.status.DEADLINE_EXCEEDED,
]);

const runtime_logger = logger.child({ domain: LOG_DOMAINS.RUNTIME });

/** Where a workflow group's runtime listens, and the client certificate its CA signed, all
 * PEM, when its internal traffic is mutual TLS (Docker). */
export interface RuntimeTarget {
  readonly address: string;
  readonly tls: { readonly ca: string; readonly cert: string; readonly key: string } | null;
}

/** A call the runtime did not take: `unanswered` when it never answered, after every attempt. */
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

const clients = new Map<string, LocalControllerClient>();

const client_key = ({ address, tls }: RuntimeTarget): string => `${address}\n${tls?.cert ?? ''}`;

function client_of(target: RuntimeTarget): LocalControllerClient {
  const { address, tls } = target;
  const key = client_key(target);
  const open = clients.get(key);
  if (open) return open;
  const credentials = tls
    ? grpc.credentials.createSsl(Buffer.from(tls.ca), Buffer.from(tls.key), Buffer.from(tls.cert))
    : grpc.credentials.createInsecure();
  const LocalController = local_controller_class();
  const client = new LocalController(address, credentials, CHANNEL_OPTIONS);
  clients.set(key, client);
  if (clients.size > MAX_OPEN_CLIENTS) {
    const [oldest_key, oldest] = clients.entries().next().value!;
    clients.delete(oldest_key);
    oldest.close();
  }
  return client;
}

/** Closes the connection to `target`: one that failed waits out a growing backoff before it
 * connects again, which would fail the next calls at once after the runtime is back. */
function forget_client(target: RuntimeTarget): void {
  const key = client_key(target);
  clients.get(key)?.close();
  clients.delete(key);
}

function call_once(call: JsonCall, client: grpc.Client, text: string): Promise<string> {
  return new Promise((resolve, reject) => {
    call.call(
      client,
      { response: text },
      { deadline: Date.now() + CALL_DEADLINE_MS },
      (error, reply) => (error ? reject(error) : resolve(reply?.response ?? ''))
    );
  });
}

const is_service_error = (error: unknown): error is grpc.ServiceError =>
  error instanceof Error && typeof (error as Partial<grpc.ServiceError>).code === 'number';

/** Sends `payload` as JSON with `method` until the runtime answers, as core's call_with_retry
 * does; its answer's text, or RuntimeCallFailed. */
async function send(
  target: RuntimeTarget,
  method: 'Execute' | 'WriteResult',
  payload: unknown
): Promise<string> {
  const text = JSON.stringify(payload);
  const attempts = config.runtime.callAttempts;
  let backoff_ms = FIRST_BACKOFF_MS;
  for (let attempt = 1; ; attempt += 1) {
    const client = client_of(target);
    try {
      return await call_once(client[method], client, text);
    } catch (error) {
      forget_client(target);
      const retried = is_service_error(error) && RETRIED.has(error.code);
      if (!retried || attempt >= attempts) {
        const reason = is_service_error(error) ? error.details : String(error);
        throw new RuntimeCallFailed(reason, retried, { cause: error });
      }
      runtime_logger.warn('The runtime did not answer; sending the call again', {
        address: target.address,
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

/** Hands the runtime a call to queue; its answer's text. */
export const execute = (target: RuntimeTarget, payload: unknown): Promise<string> =>
  send(target, 'Execute', payload);

/** Hands the runtime a call's result, which it writes and passes on to whoever waits for it. */
export const write_result = async (target: RuntimeTarget, payload: unknown): Promise<void> => {
  await send(target, 'WriteResult', payload);
};
