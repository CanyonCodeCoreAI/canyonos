// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { z } from 'zod';

import { parse_json } from '@core/json';

// The Redis keys a workflow group's Global Controller, reconciler and LLM gateway write, and
// the API reads or writes, in one place. The Python side owns them:
// packages/core/shared/canyonos_shared/endpoint.py (IDENTITY_KEY),
// packages/core/canyonos_core/endpoint/__init__.py (ADDRESS_KEY, WEBHOOKS_KEY),
// llm_gateway/budget.py (MAX_COST_PER_REQUEST_KEY),
// canyonos_shared/redis_keys.py (ON_MAX_COST_KEY, <file>:config but governance's,
// agent:<name>:instances, agent_instance:<id>),
// reconciler/state.py (LAUNCH_ERRORS_KEY, MACHINE_ERRORS_KEY, STOPPED_AGENTS_KEY, desired_key),
// controller/utils/config_specs.py (agents:active, agent:<name>:spec),
// controller/utils/redis_client.py (replica_failures:<name>),
// scaling/contract.py (agent:<name>:samples),
// canyonos_shared/routing.py (ROUTING_UP_KEY, ROUTING_REPLICAS_KEY),
// controller/governance.py (governance:config, governance:spend),
// controller/local_controller.py (REQUEST_EVENTS_CHANNEL) and
// controller/global_controller.py (prompts:yaml).
// `bun run copied-values:check` checks the constants in canyonos_shared against them.

export const CONTROLLER_IDENTITY_KEY = 'controller:identity';
/** The sha256 of the workflow group's API key, "" for none, as its Global Controller publishes
 * it (canyonos_core/auth.py API_KEY_HASH_KEY) for the endpoint to check requests against. */
export const API_KEY_HASH_KEY = 'auth:api_key_hash';
export const ENDPOINT_KEY = 'endpoint:address';
/** Every webhook, its secret included, as a JSON list (endpoint/__init__.py WEBHOOKS_KEY). */
export const ENDPOINT_WEBHOOKS_KEY = 'endpoint:webhooks';
export const ACTIVE_AGENTS_KEY = 'agents:active';
/** The agents stopped through the API; the Global Controller holds them at 0 replicas. */
export const STOPPED_AGENTS_KEY = 'agents:stopped';
export const LAUNCH_ERRORS_KEY = 'reconciler:launch_errors';
export const MACHINE_ERRORS_KEY = 'reconciler:machine_errors';
/** A Redis password rotation on Docker (core's reconciler/state.py): `requested` the API's,
 * the rest the reconciler's (reconciler/redis_rotation.py). */
export const REDIS_PASSWORD_ROTATION_KEY = 'reconciler:redis_password_rotation';
export const SCALING_CONFIG_KEY = 'scaling:config';
export const GOVERNANCE_CONFIG_KEY = 'governance:config';
export const GOVERNANCE_SPEND_KEY = 'governance:spend';
export const LLMS_CONFIG_KEY = 'llms:config';
/** Written by the reconciler (on Kubernetes, the operator) from replica health. */
export const UP_AGENTS_KEY = 'routing_table:up';
/** Each agent's replicas that still exist, draining ones too: their addresses as a JSON list by
 * agent name. */
export const ROUTING_REPLICAS_KEY = 'routing_table:replicas';
export const PROMPTS_CONFIG_KEY = 'prompts:config';
export const PROMPTS_YAML_KEY = 'prompts:yaml';
export const MAX_COST_PER_REQUEST_KEY = 'budget:max_cost_per_request';
export const ON_MAX_COST_KEY = 'budget:on_max_cost';
/** Each workflow's largest input of a call, in bytes, by workflow name, from its policy.yaml
 * `limits:` (controller/governance.py MAX_INPUT_BYTES_KEY). */
export const MAX_INPUT_BYTES_KEY = 'limits:max_input_bytes';
/** The channel each request waiting for approval is published on, by the Local Controller of
 * the replica that asked. */
export const REQUEST_EVENTS_CHANNEL = 'request:events';

export const agent_spec_key = (name: string): string => `agent:${name}:spec`;
export const desired_replicas_key = (name: string): string => `agent:${name}:desired_replicas`;
export const agent_samples_key = (name: string): string => `agent:${name}:samples`;
export const agent_replicas_key = (name: string): string => `agent:${name}:instances`;
export const replica_key = (replica_id: string): string => `agent_instance:${replica_id}`;
/** An agent's replica failures, newest first, as JSON `{at, replica_id, reason}` with `at` in
 * epoch seconds (controller/utils/redis_client.py replica_failures_key). */
export const replica_failures_key = (name: string): string => `replica_failures:${name}`;

/** A JSON string field of a Redis hash, parsed, then checked by `schema`. */
const json_field = <T extends z.ZodTypeAny>(schema: T, name: string) =>
  z
    .string()
    .transform((raw, ctx) => {
      const parsed = parse_json(raw);
      if (parsed === undefined) {
        ctx.addIssue({ code: z.ZodIssueCode.custom, message: `${name} is not JSON` });
        return z.NEVER;
      }
      return parsed;
    })
    .pipe(schema);

/** Each workflow's name by its workflow_id, as controller:identity's `workflows` holds them. */
export const IdentityWorkflowsSchema = z.record(z.string().uuid(), z.string());

/** The controller:identity hash: the workflow group the Global Controller on this Redis runs,
 * and its workflows. */
export const ControllerIdentitySchema = z.object({
  workflow_group_id: z.string().uuid(),
  workflows: json_field(IdentityWorkflowsSchema, 'workflows'),
});

/** One route of the endpoint:address hash: the agent method `POST /<workflow_id>` calls. A
 * route of a workflow group that gave its workflow none cannot be called through the API. */
export const EndpointRouteRecordSchema = z.object({
  workflow: z.string().min(1),
  workflow_id: z.string().nullable().default(null),
  agent: z.string().min(1),
  method: z.string().min(1),
  arguments: z.array(z.string()),
});

/** The endpoint:address hash as the Global Controller writes it while the workflow group runs:
 * the routes its workflows serve. */
export const EndpointAddressSchema = z.object({
  routes: json_field(z.array(EndpointRouteRecordSchema).min(1), 'routes'),
});

/** One webhook of the endpoint:webhooks list: the agent method an outside service's webhook
 * calls, the event types it takes (all when empty), the secret its signatures are checked with,
 * and the address the provider was given when the config sets one, which some providers sign. */
export const EndpointWebhookRecordSchema = z.object({
  workflow: z.string().min(1),
  workflow_id: z.string().nullable().default(null),
  provider: z.string().min(1),
  agent: z.string().min(1),
  method: z.string().min(1),
  events: z.array(z.string()).nullish(),
  secret: z.string(),
  url: z.string().nullish(),
});

export const EndpointWebhooksSchema = z.array(EndpointWebhookRecordSchema);

export type ControllerIdentity = z.infer<typeof ControllerIdentitySchema>;
export type EndpointAddress = z.infer<typeof EndpointAddressSchema>;
export type EndpointRouteRecord = z.infer<typeof EndpointRouteRecordSchema>;
export type EndpointWebhookRecord = z.infer<typeof EndpointWebhookRecordSchema>;
