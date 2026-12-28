// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { expect, test } from '@playwright/test';
import type { Page, Route } from '@playwright/test';

import type { GovernanceAgent, GovernanceResponse } from '@canyonos/api/governance';
import type {
  MonitoringEndpointResponse,
  MonitoringErrorSummaryResponse,
  MonitoringReplica,
  MonitoringReplicasResponse,
} from '@canyonos/api/monitoring';
import type { WorkflowDeleted } from '@canyonos/api/workflows';

import { authenticate } from './helpers/auth';
import {
  expectPath,
  stubFleetSpend,
  stubWorkflowDashboard,
  stubWorkflowsList,
  WORKFLOW,
  WORKFLOW_API,
} from './helpers/session';
import { apiBaseUrl, failJson, fulfillJson } from './helpers/workflows';
import type { ApiErrorBody } from './helpers/workflows';

const apiOrigin = new URL(apiBaseUrl).origin;
const WORKFLOW_PATH = `/workflows/${WORKFLOW.id}`;
const STATUS_PATH = `${WORKFLOW_PATH}/status`;
const MONITORING_API = `${WORKFLOW_API}/monitoring`;
const PUBLIC_API_URL = 'https://canyonos.example.com';
const ENDPOINT_URL = `${PUBLIC_API_URL}/${WORKFLOW.id}`;
const STATUS_URL = `${PUBLIC_API_URL}/status`;
const WEBHOOK_URL = `${PUBLIC_API_URL}${WORKFLOW_API}/webhooks/github`;
const AUTHORIZATION_HEADER = '-H "Authorization: Bearer <your api key>"';
const RANGE = { from: '2026-10-07T00:00:00.000Z', to: '2026-10-08T00:00:00.000Z' };

const REPLICAS: MonitoringReplica[] = [
  {
    agent: 'fraud.fraud_workflow',
    replica: 'fraud.fraud_workflow-1',
    queue_length: 2,
    active_requests: 3,
    draining: false,
  },
  {
    agent: 'fraud.ScoringAgent',
    replica: 'fraud.ScoringAgent-1',
    queue_length: 4,
    active_requests: 5,
    draining: false,
  },
  {
    agent: 'fraud.ScoringAgent',
    replica: 'fraud.ScoringAgent-2',
    queue_length: null,
    active_requests: null,
    draining: false,
  },
  {
    agent: 'fraud.ScoringAgent',
    replica: 'fraud.ScoringAgent-3',
    queue_length: 1,
    active_requests: 1,
    draining: true,
  },
];

const ENDPOINT: MonitoringEndpointResponse = {
  workflow_id: WORKFLOW.id,
  endpoint: {
    status_url: STATUS_URL,
    routes: [
      {
        url: ENDPOINT_URL,
        workflow: 'fraud',
        workflow_id: WORKFLOW.id,
        agent: 'fraud_workflow',
        method: 'main',
        arguments: ['transaction'],
        example_body: { transaction: 'your query' },
      },
    ],
    webhooks: [
      {
        url: WEBHOOK_URL,
        workflow: 'fraud',
        workflow_id: WORKFLOW.id,
        provider: 'github',
        agent: 'fraud_workflow',
        method: 'on_push',
      },
    ],
  },
};

const ERROR_SUMMARY: MonitoringErrorSummaryResponse = {
  workflow_id: WORKFLOW.id,
  ...RANGE,
  total: 7,
  by_type: [],
  by_agent: [],
};

type Handler = (route: Route) => Promise<void>;

interface StatusStub {
  readonly endpoint?: Handler;
  readonly replicas?: Handler;
  readonly governance?: Handler;
}

// Stubbed rather than seeded: the web e2e job runs the API with no controller Redis behind it.
async function openStatus(page: Page, stub: StatusStub = {}): Promise<void> {
  await authenticate(page);
  await stubWorkflowsList(page, [WORKFLOW]);
  await stubWorkflowDashboard(page, WORKFLOW);
  await stubFleetSpend(page);

  const handlers: Record<string, Handler> = {
    [`${MONITORING_API}/endpoint`]: stub.endpoint ?? ((route) => fulfillJson(route, ENDPOINT)),
    [`${MONITORING_API}/replicas`]:
      stub.replicas ??
      ((route) =>
        fulfillJson(route, {
          workflow_id: WORKFLOW.id,
          replicas: REPLICAS,
        } satisfies MonitoringReplicasResponse)),
    [`${MONITORING_API}/errors/summary`]: (route) => fulfillJson(route, ERROR_SUMMARY),
    [`${WORKFLOW_API}/governance`]: stub.governance ?? ((route) => failJson(route)),
  };
  await page.route(
    (url) => url.origin === apiOrigin && url.pathname in handlers,
    (route) => {
      if (route.request().method() !== 'GET') return route.continue();
      return handlers[new URL(route.request().url()).pathname]!(route);
    }
  );

  await page.goto(STATUS_PATH);
  await expect(page.getByTestId('status-screen')).toBeVisible();
}

const notRunning: Handler = (route) =>
  fulfillJson(
    route,
    {
      error: 'registry.workflow_not_running',
      message: 'No running controller',
    } satisfies ApiErrorBody,
    404
  );

const STILL_RUNNING = 'This workflow is still running. Stop each of its agents, then delete it.';

/** Answers the workflow's DELETE and records each one; reads fall through to the page stubs. */
async function stubDelete(page: Page, handler: Handler): Promise<string[]> {
  const deletes: string[] = [];
  await page.route(
    (url) => url.origin === apiOrigin && url.pathname === `${WORKFLOW_API}/history`,
    (route) => {
      if (route.request().method() !== 'DELETE') return route.fallback();
      deletes.push(route.request().url());
      return handler(route);
    }
  );
  return deletes;
}

test('a running workflow shows its endpoint, the summary tiles and the containers by agent', async ({
  page,
}) => {
  await openStatus(page);

  await expect(page.getByTestId('status-badge')).toHaveText('Running');
  await expect(page.getByTestId('status-badge')).toHaveAttribute('data-state', 'running');
  await expect(page.getByTestId('status-endpoint-url')).toHaveText(ENDPOINT_URL);
  const curl = page.getByTestId('status-endpoint-curl');
  await expect(curl).toContainText(`curl -X POST '${ENDPOINT_URL}'`);
  await expect(curl).toContainText(AUTHORIZATION_HEADER);
  await expect(curl).toContainText(`-d '{"transaction":"your query"}'`);
  const status_curl = page.getByTestId('status-endpoint-status-curl');
  await expect(status_curl).toContainText(`curl ${STATUS_URL}/<request_id>`);
  await expect(status_curl).toContainText(AUTHORIZATION_HEADER);
  await expect(page.getByTestId('status-endpoint-webhook-url')).toHaveText(WEBHOOK_URL);

  await expect(page.getByTestId('status-tile-replicas-value')).toHaveText('3');
  await expect(page.getByTestId('status-tile-agents-value')).toHaveText('2');
  // Only the endpoint agent's replicas count; the other agents serve those same requests.
  await expect(page.getByTestId('status-tile-active-value')).toHaveText('3');
  await expect(page.getByTestId('status-tile-errors-value')).toHaveText('7');

  // A draining replica is shown, but only serving ones are counted.
  await expect(page.getByTestId('metrics-containers-count')).toHaveText('3');
  await expect(page.getByTestId('metrics-containers-draining')).toHaveText('1 draining');
  const scoring = page.getByTestId('metrics-containers-agent-fraud.ScoringAgent');
  await expect(scoring.getByTestId('metrics-containers-agent-count-fraud.ScoringAgent')).toHaveText(
    '2'
  );
  await expect(scoring.getByTestId('metrics-containers-replica-fraud.ScoringAgent-1')).toHaveText(
    '4'
  );
  await expect(scoring.getByTestId('metrics-containers-replica-fraud.ScoringAgent-2')).toHaveText(
    '0'
  );
  await expect(
    scoring.getByTestId('metrics-containers-replica-fraud.ScoringAgent-3')
  ).toHaveAttribute('data-state', 'draining');
  const workflow = page.getByTestId('metrics-containers-agent-fraud.fraud_workflow');
  await expect(
    workflow.getByTestId('metrics-containers-replica-fraud.fraud_workflow-1')
  ).toHaveText('2');
});

test('a workflow with no running controller says so and still counts what reports up', async ({
  page,
}) => {
  await openStatus(page, { endpoint: notRunning });

  await expect(page.getByTestId('status-badge')).toHaveText('Not running');
  await expect(page.getByTestId('status-endpoint-message')).toHaveText('No running controller');
  await expect(page.getByTestId('status-endpoint-url')).toHaveCount(0);
  await expect(page.getByTestId('status-endpoint-webhook-url')).toHaveCount(0);
  await expect(page.getByTestId('status-tile-replicas-value')).toHaveText('3');
  await expect(page.getByTestId('status-tile-agents-value')).toHaveText('2');
  await expect(page.getByTestId('status-tile-active-value')).toHaveText('0');
});

test('an endpoint read that fails for another reason does not claim the workflow is down', async ({
  page,
}) => {
  await openStatus(page, { endpoint: (route) => failJson(route) });

  await expect(page.getByTestId('status-badge')).toHaveText('Status unknown');
  await expect(page.getByTestId('status-endpoint-message')).toHaveText(
    'Could not read the endpoint.'
  );
});

test('a failed replicas read shows the containers error, not the empty state', async ({ page }) => {
  await openStatus(page, { replicas: (route) => failJson(route) });

  await expect(page.getByTestId('metrics-containers-error')).toContainText(
    'Could not load containers.'
  );
  await expect(page.getByTestId('metrics-containers-empty')).toHaveCount(0);
  await expect(page.getByTestId('status-tile-replicas')).toHaveAttribute(
    'data-state',
    'unavailable'
  );
});

test('no replicas up shows the empty containers state', async ({ page }) => {
  await openStatus(page, {
    replicas: (route) =>
      fulfillJson(route, {
        workflow_id: WORKFLOW.id,
        replicas: [],
      } satisfies MonitoringReplicasResponse),
  });

  await expect(page.getByTestId('metrics-containers-empty')).toContainText('No containers up.');
  await expect(page.getByTestId('metrics-containers-error')).toHaveCount(0);
  await expect(page.getByTestId('status-tile-replicas-value')).toHaveText('0');
  await expect(page.getByTestId('status-tile-agents-value')).toHaveText('0');
});

test('a running workflow cannot be deleted; the dialog says to stop it first', async ({ page }) => {
  await openStatus(page);
  const deletes = await stubDelete(page, (route) =>
    fulfillJson(route, { workflow_id: WORKFLOW.id } satisfies WorkflowDeleted)
  );
  await expect(page.getByTestId('status-badge')).toHaveText('Running');

  await page.getByTestId('status-delete-workflow').click();
  const dialog = page.getByTestId('status-delete-dialog');
  await expect(dialog).toContainText(`${WORKFLOW.name} is still running`);
  await expect(page.getByTestId('status-delete-confirm')).toHaveCount(0);

  await dialog.getByRole('button', { name: 'Close' }).click();
  await expect(dialog).toBeHidden();
  expect(deletes).toEqual([]);
});

test('deleting a stopped workflow removes it and returns to the workflows list', async ({
  page,
}) => {
  await openStatus(page, { endpoint: notRunning });
  const deletes = await stubDelete(page, (route) =>
    fulfillJson(route, { workflow_id: WORKFLOW.id } satisfies WorkflowDeleted)
  );
  await expect(page.getByTestId('status-badge')).toHaveText('Not running');

  await page.getByTestId('status-delete-workflow').click();
  await expect(page.getByTestId('status-delete-dialog')).toContainText(`Delete ${WORKFLOW.name}?`);
  await page.getByTestId('status-delete-confirm').click();

  await expect(page.getByTestId('app-toast')).toContainText('Workflow deleted.');
  await expectPath(page, '/workflows');
  expect(deletes).toHaveLength(1);
});

test('a delete the API refuses keeps the dialog open with the reason', async ({ page }) => {
  await openStatus(page, { endpoint: notRunning });
  await stubDelete(page, (route) =>
    fulfillJson(
      route,
      { error: 'workflows.running', message: STILL_RUNNING } satisfies ApiErrorBody,
      409
    )
  );
  await expect(page.getByTestId('status-badge')).toHaveText('Not running');

  await page.getByTestId('status-delete-workflow').click();
  await page.getByTestId('status-delete-confirm').click();

  const dialog = page.getByTestId('status-delete-dialog');
  await expect(dialog.getByTestId('status-delete-error')).toHaveText(STILL_RUNNING);
  await expect(page.getByTestId('status-delete-confirm')).toBeEnabled();
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(dialog).toBeHidden();
  await expectPath(page, STATUS_PATH);
});

/** A controller running two agents that takes the page's stops and starts; the API says the
 * workflow isn't running once both are stopped and `replicas_left` is false. */
async function openStoppable(page: Page) {
  const agents = new Map(['fraud.fraud_workflow', 'fraud.ScoringAgent'].map((n) => [n, false]));
  const controller = { replicas_left: true, writes: [] as string[], refuse: false };
  const governance = () =>
    ({
      agents: [...agents].map(
        ([name, stopped]): GovernanceAgent => ({
          agent_id: `id-${name}`,
          name,
          replicas_running: 1,
          replicas_expected: 1,
          desired_replicas: 1,
          status: stopped ? 'stopped' : 'up',
          unmet_requires: [],
          models: [],
          rules: { requires: [], spend: null, review: null },
          spend: null,
        })
      ),
      edges: [],
    }) satisfies GovernanceResponse;

  await openStatus(page, {
    governance: (route) => fulfillJson(route, governance()),
    endpoint: (route) =>
      [...agents.values()].every(Boolean) && !controller.replicas_left
        ? notRunning(route)
        : fulfillJson(route, ENDPOINT),
  });
  await page.route(`${apiOrigin}${WORKFLOW_API}/governance/agents/*/stopped`, (route) => {
    if (route.request().method() !== 'PUT') return route.fallback();
    if (controller.refuse) return failJson(route);
    const name = new URL(route.request().url()).pathname.split('/').at(-2)!.slice('id-'.length);
    const { stopped } = route.request().postDataJSON() as { stopped: boolean };
    agents.set(name, stopped);
    controller.writes.push(`${name} ${stopped}`);
    return fulfillJson(route, governance());
  });
  return controller;
}

test('Stop workflow stops each of its agents, and Start workflow starts them again', async ({
  page,
}) => {
  const controller = await openStoppable(page);
  const badge = page.getByTestId('status-badge');
  const button = page.getByTestId('status-stop-workflow');

  controller.refuse = true;
  await button.click();
  await expect(page.getByTestId('app-toast')).toHaveAttribute('data-type', 'error');
  await expect(button).toHaveText('Stop workflow');
  controller.refuse = false;

  await button.click();
  await expect(button).toHaveText('Stopping…');
  await expect(button).toBeDisabled();
  await expect(badge).toHaveText('Running');
  expect(controller.writes.splice(0).sort()).toEqual([
    'fraud.ScoringAgent true',
    'fraud.fraud_workflow true',
  ]);

  controller.replicas_left = false;
  await expect(badge).toHaveText('Not running');
  await expect(page.getByTestId('status-endpoint-url')).toHaveCount(0);

  await button.click();
  await expect(badge).toHaveText('Running');
  await expect(page.getByTestId('status-endpoint-url')).toHaveText(ENDPOINT_URL);
  await expect(button).toHaveText('Stop workflow');
  expect(controller.writes.sort()).toEqual([
    'fraud.ScoringAgent false',
    'fraud.fraud_workflow false',
  ]);
});

test('the delete dialog of a running workflow stops it, then deletes it', async ({ page }) => {
  const controller = await openStoppable(page);
  const deletes = await stubDelete(page, (route) =>
    fulfillJson(route, { workflow_id: WORKFLOW.id } satisfies WorkflowDeleted)
  );

  await page.getByTestId('status-delete-workflow').click();
  const dialog = page.getByTestId('status-delete-dialog');
  await expect(dialog).toContainText(`${WORKFLOW.name} is still running`);
  await dialog.getByTestId('status-stop-workflow').click();
  await expect(dialog.getByTestId('status-stop-workflow')).toHaveText('Stopping…');

  controller.replicas_left = false;
  await expect(dialog).toContainText(`Delete ${WORKFLOW.name}?`);
  await page.getByTestId('status-delete-confirm').click();
  await expectPath(page, '/workflows');
  expect(deletes).toHaveLength(1);
});
