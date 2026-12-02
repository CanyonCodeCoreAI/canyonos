// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { createHash, createHmac, createPublicKey, timingSafeEqual, verify } from 'node:crypto';

// Each outside service's webhooks: how its signatures are checked, its setup challenge, and how
// its event id and type are read. Reading a field a delivery lacks throws; the caller answers
// that 400.

const SIGNATURE_MAX_AGE_SECONDS = 300;

/** One webhook delivery: header names lower-cased, the raw body, and the address the provider
 * was given, which some sign. */
export interface WebhookRequest {
  readonly headers: Readonly<Record<string, string>>;
  readonly body: Uint8Array;
  readonly url: string;
}

/** A reply sent back as is, such as the answer to a setup challenge. */
export interface WebhookReply {
  readonly status: number;
  readonly body?: string;
  readonly content_type?: string;
}

export interface WebhookProvider {
  verify(request: WebhookRequest, secret: string): boolean;
  challenge(request: WebhookRequest): WebhookReply | null;
  event_id(request: WebhookRequest): string;
  event_type(request: WebhookRequest): string;
  /** The reply once an event is queued, for a provider that needs a set one. */
  accepted?(request: WebhookRequest): WebhookReply;
}

const no_challenge = (): null => null;

/** Equal strings, compared in constant time for strings of one length. */
function same(expected: string | Buffer, sent: string): boolean {
  const a = typeof expected === 'string' ? Buffer.from(expected) : expected;
  const b = Buffer.from(sent);
  return a.length === b.length && timingSafeEqual(a, b);
}

const hmac = (
  algorithm: 'sha1' | 'sha256',
  key: string | Buffer,
  ...parts: (string | Uint8Array)[]
) => {
  const digest = createHmac(algorithm, key);
  for (const part of parts) digest.update(part);
  return digest;
};

/** Whether a Unix-seconds timestamp is within `max_age_seconds` of now; false when it is not a
 * whole number. */
function is_fresh(timestamp: string, max_age_seconds = SIGNATURE_MAX_AGE_SECONDS): boolean {
  if (!/^\s*[+-]?\d+\s*$/.test(timestamp)) return false;
  return Math.abs(Date.now() / 1000 - Number(timestamp)) <= max_age_seconds;
}

function header_value(request: WebhookRequest, name: string): string {
  const value = request.headers[name];
  if (value === undefined) throw new Error(`missing ${name} header`);
  return value;
}

const json_body = (request: WebhookRequest): unknown =>
  JSON.parse(new TextDecoder().decode(request.body));

const as_object = (value: unknown): Record<string, unknown> =>
  value !== null && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};

/** The string at `path` in the JSON body. */
function body_field(request: WebhookRequest, ...path: string[]): string {
  let value = json_body(request);
  for (const key of path) {
    const object = as_object(value);
    if (!(key in object)) throw new Error(`body has no ${path.join('.')}`);
    value = object[key];
  }
  if (typeof value !== 'string') throw new Error(`body ${path.join('.')} is not a string`);
  return value;
}

/** The body's SHA-256: the event id of a provider that sends none, so an identical resend is a
 * repeat. */
const body_digest = (request: WebhookRequest): string =>
  createHash('sha256').update(request.body).digest('hex');

/** Whether `header` is `prefix` and the hex HMAC-SHA256 of the body under the secret. */
const verify_body_hmac = (request: WebhookRequest, secret: string, header: string, prefix = '') =>
  same(prefix + hmac('sha256', secret, request.body).digest('hex'), request.headers[header] ?? '');

/** Whether any `<scheme>=` signature of a `t=<timestamp>,<scheme>=<hex>` header is the
 * HMAC-SHA256 of `<t>.<body>`, and t within `max_age_seconds` of now. */
function verify_timestamped_hmac(
  request: WebhookRequest,
  secret: string,
  header: string,
  scheme: string,
  max_age_seconds: number
): boolean {
  const entries = (request.headers[header] ?? '').split(',').map((entry) => {
    const at = entry.indexOf('=');
    return at === -1 ? [entry, ''] : [entry.slice(0, at), entry.slice(at + 1)];
  });
  const timestamp = entries.find(([key]) => key === 't')?.[1] ?? '';
  const expected = hmac('sha256', secret, `${timestamp}.`, request.body).digest('hex');
  return (
    is_fresh(timestamp, max_age_seconds) &&
    entries.some(([key, value]) => key === scheme && same(expected, value!))
  );
}

/** A provider that signs `<t>.<body>` in a `t=<timestamp>,<scheme>=<hex>` header, with no
 * setup challenge. */
const timestamped = (
  header: string,
  scheme: string,
  max_age_seconds: number,
  event_id: (request: WebhookRequest) => string,
  event_type: (request: WebhookRequest) => string
): WebhookProvider => ({
  verify: (request, secret) =>
    verify_timestamped_hmac(request, secret, header, scheme, max_age_seconds),
  challenge: no_challenge,
  event_id,
  event_type,
});

const attio: WebhookProvider = {
  verify: (request, secret) => verify_body_hmac(request, secret, 'attio-signature'),
  challenge: no_challenge,
  // Kept the same across retries.
  event_id: (request) => header_value(request, 'idempotency-key'),
  // One event per delivery.
  event_type: (request) => {
    const events = as_object(json_body(request)).events;
    const type = Array.isArray(events) ? as_object(events[0]).event_type : undefined;
    if (typeof type !== 'string') throw new Error('body has no events[0].event_type');
    return type;
  },
};

// Calendly's documented replay tolerance is 3 minutes; ElevenLabs' SDK takes 30.
const calendly = timestamped('calendly-webhook-signature', 'v1', 180, body_digest, (request) =>
  body_field(request, 'event')
);
const elevenlabs = timestamped('elevenlabs-signature', 'v0', 30 * 60, body_digest, (request) =>
  body_field(request, 'type')
);
const stripe = timestamped(
  'stripe-signature',
  'v1',
  SIGNATURE_MAX_AGE_SECONDS,
  (request) => body_field(request, 'id'),
  (request) => body_field(request, 'type')
);
// One body can carry several events: the first one's type.
const tailscale = timestamped(
  'tailscale-webhook-signature',
  'v1',
  SIGNATURE_MAX_AGE_SECONDS,
  body_digest,
  (request) => {
    const events = json_body(request);
    const type = Array.isArray(events) ? as_object(events[0]).type : undefined;
    if (typeof type !== 'string') throw new Error('body has no [0].type');
    return type;
  }
);

const DISCORD_RETRY_PERIOD_SECONDS = 10 * 60;
const DISCORD_INTERACTION_TYPES: Readonly<Record<number, string>> = {
  2: 'APPLICATION_COMMAND',
  3: 'MESSAGE_COMPONENT',
  4: 'APPLICATION_COMMAND_AUTOCOMPLETE',
  5: 'MODAL_SUBMIT',
};
/** The DER prefix of an Ed25519 public key, before its 32 raw bytes. */
const ED25519_SPKI_PREFIX = Buffer.from('302a300506032b6570032100', 'hex');
const HEX = /^(?:[0-9a-f]{2})*$/i;

const discord_body = (request: WebhookRequest) => as_object(json_body(request));

/** Discord interactions and Webhook Events: an Ed25519 signature of `<timestamp><body>`, checked
 * with the application's public key, the webhook's secret. */
const discord: WebhookProvider = {
  verify: (request, secret) => {
    const timestamp = request.headers['x-signature-timestamp'] ?? '';
    const signature = request.headers['x-signature-ed25519'] ?? '';
    if (!HEX.test(secret) || !HEX.test(signature) || secret.length !== 64) return false;
    const key = createPublicKey({
      key: Buffer.concat([ED25519_SPKI_PREFIX, Buffer.from(secret, 'hex')]),
      format: 'der',
      type: 'spki',
    });
    const message = Buffer.concat([Buffer.from(timestamp), request.body]);
    return (
      verify(null, message, key, Buffer.from(signature, 'hex')) &&
      is_fresh(timestamp, DISCORD_RETRY_PERIOD_SECONDS)
    );
  },
  // A PING: a PONG for an interaction, an empty 204 for a webhook event. Interactions use type 1
  // for PING; webhook events use it for an event, which has `event`.
  challenge: (request) => {
    const body = discord_body(request);
    if (body.type === 0) return { status: 204 };
    if (body.type === 1 && !('event' in body)) {
      return { status: 200, body: '{"type": 1}', content_type: 'application/json' };
    }
    return null;
  },
  event_id: (request) =>
    'event' in discord_body(request) ? body_digest(request) : body_field(request, 'id'),
  event_type: (request) => {
    const body = discord_body(request);
    if ('event' in body) return body_field(request, 'event', 'type');
    const name = typeof body.type === 'number' ? DISCORD_INTERACTION_TYPES[body.type] : undefined;
    if (!name) throw new Error('body has no interaction type');
    return name;
  },
  // An empty 204 for a webhook event; a deferred response for an interaction, which the agent
  // then completes through Discord's API.
  accepted: (request) =>
    'event' in discord_body(request)
      ? { status: 204 }
      : { status: 200, body: '{"type": 5}', content_type: 'application/json' },
};

const firecrawl: WebhookProvider = {
  verify: (request, secret) =>
    verify_body_hmac(request, secret, 'x-firecrawl-signature', 'sha256='),
  challenge: no_challenge,
  // `id` is the job's, shared by all its events.
  event_id: (request) => body_field(request, 'webhookId'),
  event_type: (request) => body_field(request, 'type'),
};

const github: WebhookProvider = {
  verify: (request, secret) => verify_body_hmac(request, secret, 'x-hub-signature-256', 'sha256='),
  challenge: no_challenge,
  event_id: (request) => header_value(request, 'x-github-delivery'),
  // With the body's action when it has one: `pull_request.labeled`.
  event_type: (request) => {
    const event = header_value(request, 'x-github-event');
    const body = json_body(request);
    if (body === null || typeof body !== 'object') throw new Error('body is not an object');
    const action = as_object(body).action;
    return typeof action === 'string' && action !== '' ? `${event}.${action}` : event;
  },
};

/** GitLab sends the webhook's secret token as is. */
const gitlab: WebhookProvider = {
  verify: (request, secret) => same(secret, request.headers['x-gitlab-token'] ?? ''),
  challenge: no_challenge,
  event_id: (request) => header_value(request, 'idempotency-key'),
  event_type: (request) => body_field(request, 'object_kind'),
};

const linear: WebhookProvider = {
  verify: (request, secret) => {
    if (!verify_body_hmac(request, secret, 'linear-signature')) return false;
    const sent_at_ms = as_object(json_body(request)).webhookTimestamp;
    return typeof sent_at_ms === 'number' && is_fresh(String(Math.floor(sent_at_ms / 1000)));
  },
  challenge: no_challenge,
  event_id: (request) => header_value(request, 'linear-delivery'),
  event_type: (request) =>
    `${header_value(request, 'linear-event')}.${body_field(request, 'action')}`,
};

const shopify: WebhookProvider = {
  verify: (request, secret) =>
    same(
      hmac('sha256', secret, request.body).digest('base64'),
      request.headers['x-shopify-hmac-sha256'] ?? ''
    ),
  challenge: no_challenge,
  event_id: (request) => header_value(request, 'x-shopify-webhook-id'),
  event_type: (request) => header_value(request, 'x-shopify-topic'),
};

/** Slack's Events API: `v0=` and the HMAC-SHA256 of `v0:<timestamp>:<body>`. */
const slack: WebhookProvider = {
  verify: (request, secret) => {
    const timestamp = request.headers['x-slack-request-timestamp'] ?? '';
    const expected = `v0=${hmac('sha256', secret, `v0:${timestamp}:`, request.body).digest('hex')}`;
    return is_fresh(timestamp) && same(expected, request.headers['x-slack-signature'] ?? '');
  },
  challenge: (request) => {
    const body = as_object(json_body(request));
    if (body.type !== 'url_verification') return null;
    return { status: 200, body: body_field(request, 'challenge') };
  },
  event_id: (request) => body_field(request, 'event_id'),
  event_type: (request) => body_field(request, 'event', 'type'),
};

const RETRY_DAY_SECONDS = 24 * 60 * 60;

/** Square signs the address it was given and the body, base64; it retries for a day. */
const square: WebhookProvider = {
  verify: (request, secret) => {
    const expected = hmac('sha256', secret, request.url, request.body).digest('base64');
    if (!same(expected, request.headers['x-square-hmacsha256-signature'] ?? '')) return false;
    const created_at_ms = Date.parse(body_field(request, 'created_at'));
    return (
      !Number.isNaN(created_at_ms) &&
      is_fresh(String(Math.floor(created_at_ms / 1000)), RETRY_DAY_SECONDS)
    );
  },
  challenge: no_challenge,
  event_id: (request) => body_field(request, 'event_id'),
  event_type: (request) => body_field(request, 'type'),
};

/** Standard Webhooks (standardwebhooks.com), as OpenAI sends them: webhook-id,
 * webhook-timestamp and webhook-signature headers. Svix, which Resend and Clerk send through,
 * names them svix-*. */
const header_prefix = (request: WebhookRequest) =>
  'svix-id' in request.headers ? 'svix-' : 'webhook-';

const standard: WebhookProvider = {
  verify: (request, secret) => {
    const prefix = header_prefix(request);
    const timestamp = request.headers[`${prefix}timestamp`] ?? '';
    const id = request.headers[`${prefix}id`] ?? '';
    const key = Buffer.from(secret.replace(/^whsec_/, ''), 'base64');
    const expected = hmac('sha256', key, `${id}.${timestamp}.`, request.body).digest('base64');
    const signatures = (request.headers[`${prefix}signature`] ?? '')
      .split(/\s+/)
      .filter(Boolean)
      .map((entry) => {
        const at = entry.indexOf(',');
        return at === -1 ? [entry, ''] : [entry.slice(0, at), entry.slice(at + 1)];
      });
    return (
      is_fresh(timestamp) &&
      signatures.some(([version, signature]) => version === 'v1' && same(expected, signature!))
    );
  },
  challenge: no_challenge,
  event_id: (request) => header_value(request, `${header_prefix(request)}id`),
  event_type: (request) => body_field(request, 'type'),
};

/** Vercel: the hex HMAC-SHA1 of the body; it retries for a day. */
const vercel: WebhookProvider = {
  verify: (request, secret) => {
    const expected = hmac('sha1', secret, request.body).digest('hex');
    if (!same(expected, request.headers['x-vercel-signature'] ?? '')) return false;
    const created_at_ms = as_object(json_body(request)).createdAt;
    return (
      typeof created_at_ms === 'number' &&
      is_fresh(String(Math.floor(created_at_ms / 1000)), RETRY_DAY_SECONDS)
    );
  },
  challenge: no_challenge,
  event_id: (request) => body_field(request, 'id'),
  event_type: (request) => body_field(request, 'type'),
};

/** Each provider a webhook may name in `workflow_config.yaml`. */
export const WEBHOOK_PROVIDERS: Readonly<Record<string, WebhookProvider>> = {
  attio,
  calendly,
  clerk: standard,
  discord,
  elevenlabs,
  firecrawl,
  github,
  gitlab,
  linear,
  openai: standard,
  resend: standard,
  shopify,
  slack,
  square,
  standard,
  stripe,
  tailscale,
  vercel,
};
