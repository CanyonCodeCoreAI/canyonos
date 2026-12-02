// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import type { RedisClient } from 'bun';

import { config } from '@core/env';
import { parse_json } from '@core/json';

import {
  ENDPOINT_KEY,
  ENDPOINT_WEBHOOKS_KEY,
  EndpointAddressSchema,
  EndpointWebhooksSchema,
} from '../registry/registry.contract';
import type { EndpointRouteRecord, EndpointWebhookRecord } from '../registry/registry.contract';
import type { Endpoint } from '../workflow-groups/workflow-groups.types';

// What a workflow group serves through this API, as its Global Controller publishes it, and the
// URLs the API reports for it: each starts with the API's own public URL (API_URL).

/** The routes and webhooks a workflow group's Global Controller published. */
export interface EndpointRecord {
  readonly routes: readonly EndpointRouteRecord[];
  readonly webhooks: readonly EndpointWebhookRecord[];
}

export type EndpointRead =
  | { readonly published: false; readonly unreadable: boolean }
  | { readonly published: true; readonly record: EndpointRecord };

/** The workflow group's routes and webhooks; unpublished while it publishes no route, and
 * `unreadable` when what it published is not a record. A webhook list that cannot be read
 * serves none. */
export async function read_endpoint(redis: RedisClient): Promise<EndpointRead> {
  const address = await redis.hgetall(ENDPOINT_KEY);
  if (Object.keys(address).length === 0) return { published: false, unreadable: false };
  const routes = EndpointAddressSchema.safeParse(address);
  if (!routes.success) return { published: false, unreadable: true };
  const webhooks = EndpointWebhooksSchema.safeParse(
    parse_json(await redis.get(ENDPOINT_WEBHOOKS_KEY))
  );
  return {
    published: true,
    record: { routes: routes.data.routes, webhooks: webhooks.success ? webhooks.data : [] },
  };
}

const base_url = (): string => config.app.apiUrl.replace(/\/+$/, '');

/** Where a request's status is read: `<status_url>/<request_id>`. */
export const status_url = (): string => `${base_url()}/status`;

/** The path of the webhook route of `provider` on workflow `workflow_id`. */
export const webhook_path = (
  workflow_group_id: string,
  workflow_id: string,
  provider: string
): string =>
  `/v1/workflow-groups/${workflow_group_id}/workflows/${workflow_id}/webhooks/${provider}`;

/** The URL an outside service is given for `webhook`. */
export const webhook_url = (
  workflow_group_id: string,
  webhook: EndpointWebhookRecord & { workflow_id: string }
): string => base_url() + webhook_path(workflow_group_id, webhook.workflow_id, webhook.provider);

/** The URL a route is called at: its workflow's, naming its agent and method when the workflow
 * serves several routes. */
function route_url(route: EndpointRouteRecord & { workflow_id: string }, several: boolean) {
  const url = `${base_url()}/${route.workflow_id}`;
  if (!several) return url;
  return `${url}?${new URLSearchParams({ agent: route.agent, method: route.method })}`;
}

const has_workflow_id = <T extends { workflow_id: string | null }>(
  entry: T
): entry is T & { workflow_id: string } => entry.workflow_id !== null;

/** The record as the API reports it, each route and webhook with the URL it is called at; one
 * with no workflow id cannot be called through the API and is left out. */
export function reported_endpoint(workflow_group_id: string, record: EndpointRecord): Endpoint {
  const routes = record.routes.filter(has_workflow_id);
  const routes_per_workflow = new Map<string, number>();
  for (const { workflow_id } of routes) {
    routes_per_workflow.set(workflow_id, (routes_per_workflow.get(workflow_id) ?? 0) + 1);
  }
  return {
    routes: routes.map(({ workflow, workflow_id, agent, method, arguments: names }) => ({
      workflow,
      workflow_id,
      agent,
      method,
      arguments: names,
      url: route_url(
        { workflow, workflow_id, agent, method, arguments: names },
        (routes_per_workflow.get(workflow_id) ?? 0) > 1
      ),
    })),
    webhooks: record.webhooks.filter(has_workflow_id).map((webhook) => ({
      workflow: webhook.workflow,
      workflow_id: webhook.workflow_id,
      provider: webhook.provider,
      agent: webhook.agent,
      method: webhook.method,
      url: webhook_url(workflow_group_id, webhook),
    })),
    status_url: status_url(),
  };
}
