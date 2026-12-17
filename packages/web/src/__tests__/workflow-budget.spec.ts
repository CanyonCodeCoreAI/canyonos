// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';

import type { BudgetResponse } from '@canyonos/api/budget';

import { authenticate } from './helpers/auth';
import {
  expectPath,
  stubFleetSpend,
  stubWorkflowDashboard,
  stubWorkflowsList,
  WORKFLOW,
  WORKFLOW_API,
} from './helpers/session';
import { apiBaseUrl, fulfillJson } from './helpers/workflows';

const apiOrigin = new URL(apiBaseUrl).origin;
const BUDGET_PATH = `/workflows/${WORKFLOW.id}/budget`;
const BUDGET_API = `${WORKFLOW_API}/budget`;
const ANSWER_API = `${BUDGET_API}/requests/paused/answer`;
const MAX_COST_API = `${BUDGET_API}/max-cost-per-request`;
const ON_MAX_COST_API = `${BUDGET_API}/on-max-cost`;

const BUDGET: BudgetResponse = {
  max_cost_per_request: null,
  on_max_cost: { action: 'ask' },
  requests: [
    {
      request_id: 'paused',
      max_cost: 0.05,
      cost: 0.06,
      question: {
        reason: 'max_cost',
        agent: 'app.Reviewer',
        max_cost: 0.05,
        cost: 0.06,
        requested: 0.05,
      },
    },
    { request_id: 'done', max_cost: 1, cost: 0.4, question: null },
  ],
  cost_gaps: {
    no_usage: 0,
    no_price: 2,
    no_future_id: 0,
    no_future_id_cost: 0,
    late_calls: 1,
    late_cost: 0.25,
    lost_writes: 0,
    lost_cost: 0,
    unknown_host: 3,
    unknown_hosts: { 'api.example.com': 3 },
  },
};

const ANSWERED: BudgetResponse = {
  ...BUDGET,
  requests: [{ ...BUDGET.requests[0]!, question: null }, BUDGET.requests[1]!],
};

// Stubbed: the web e2e job runs the API with no controller Redis behind it.
async function openBudget(page: Page): Promise<unknown[]> {
  const answers: unknown[] = [];
  await authenticate(page);
  await stubWorkflowsList(page, [WORKFLOW]);
  await stubWorkflowDashboard(page, WORKFLOW);
  await stubFleetSpend(page);
  await page.route(
    (url) => url.origin === apiOrigin && url.pathname === BUDGET_API,
    (route) => fulfillJson(route, answers.length === 0 ? BUDGET : ANSWERED)
  );
  await page.route(
    (url) => url.origin === apiOrigin && url.pathname === ANSWER_API,
    (route) => {
      answers.push(route.request().postDataJSON());
      return fulfillJson(route, ANSWERED);
    }
  );
  return answers;
}

const row = (page: Page, request_id: string) =>
  page.locator(`[data-testid="budget-request"][data-request-id="${request_id}"]`);

test('the Budget row under Configuration opens the budget screen', async ({ page }) => {
  await openBudget(page);
  const nav = page.getByTestId(`nav-workflow-budget-${WORKFLOW.id}`);

  await page.goto('/workflows');
  await page.getByTestId(`nav-workflow-toggle-${WORKFLOW.id}`).click();
  await page.getByRole('button', { name: 'Configuration' }).click();
  await nav.click();

  await expectPath(page, BUDGET_PATH);
  await expect(page.getByRole('heading', { name: 'Budget', level: 1 })).toBeVisible();
});

test('a paused request shows what it waits on, and Approve sends a yes', async ({ page }) => {
  const answers = await openBudget(page);
  await page.goto(BUDGET_PATH);

  const paused = row(page, 'paused');
  await expect(paused.getByTestId('budget-question')).toHaveText(
    'app.Reviewer reached the max cost: $0.06 of $0.05'
  );
  await expect(row(page, 'done').getByTestId('budget-approve')).toHaveCount(0);

  await paused.getByRole('button', { name: 'Approve +$0.05' }).click();

  await expect(paused.getByTestId('budget-question')).toHaveCount(0);
  expect(answers).toEqual([{ approve: true }]);
});

test('the max cost per request shows the default, and Save and Clear set it', async ({ page }) => {
  await openBudget(page);
  const saved: unknown[] = [];
  let reading = BUDGET;
  await page.route(
    (url) => url.origin === apiOrigin && url.pathname === BUDGET_API,
    (route) => fulfillJson(route, reading)
  );
  await page.route(
    (url) => url.origin === apiOrigin && url.pathname === MAX_COST_API,
    (route) => {
      const body = route.request().postDataJSON() as Pick<BudgetResponse, 'max_cost_per_request'>;
      saved.push(body);
      reading = { ...BUDGET, ...body };
      return fulfillJson(route, reading);
    }
  );
  await page.goto(BUDGET_PATH);
  const current = page.getByTestId('budget-max-cost-current');
  await expect(current).toHaveText('none');

  await page.getByLabel('Max cost per request in USD').fill('0.25');
  await page
    .getByRole('form', { name: 'Max cost per request' })
    .getByRole('button', { name: 'Save' })
    .click();
  await expect(current).toHaveText('$0.25');

  await page.getByRole('button', { name: 'Clear' }).click();
  await expect(current).toHaveText('none');
  expect(saved).toEqual([{ max_cost_per_request: 0.25 }, { max_cost_per_request: null }]);
});

test('Switch model asks for a model, Ask for an optional amount, and Save sends what happens at the max cost', async ({
  page,
}) => {
  await openBudget(page);
  const saved: unknown[] = [];
  await page.route(
    (url) => url.origin === apiOrigin && url.pathname === ON_MAX_COST_API,
    (route) => {
      const on_max_cost = route.request().postDataJSON() as BudgetResponse['on_max_cost'];
      saved.push(on_max_cost);
      return fulfillJson(route, { ...BUDGET, on_max_cost });
    }
  );
  await page.goto(BUDGET_PATH);
  const form = page.getByRole('form', { name: 'When a request reaches its max cost' });
  await expect(form.getByRole('radio', { name: 'Ask' })).toBeChecked();
  await expect(form.getByLabel('Model to switch to')).toHaveCount(0);
  await expect(form.getByLabel('Each Approve adds')).toHaveAttribute(
    'placeholder',
    "Request's max cost"
  );
  await form.getByRole('button', { name: 'Save' }).click();

  await form.getByRole('radio', { name: 'Switch model' }).click();
  await expect(form.getByLabel('Each Approve adds')).toHaveCount(0);
  await form.getByLabel('Model to switch to').fill('gpt-4o-mini');
  await form.getByRole('button', { name: 'Save' }).click();
  await form.getByRole('radio', { name: 'Stop' }).click();
  await expect(form.getByLabel('Model to switch to')).toHaveCount(0);
  await form.getByRole('button', { name: 'Save' }).click();
  await form.getByRole('radio', { name: 'Ask' }).click();
  await form.getByLabel('Each Approve adds').fill('0.25');
  await form.getByRole('button', { name: 'Save' }).click();

  await expect
    .poll(() => saved)
    .toEqual([
      { action: 'ask' },
      { action: 'switch_model', model: 'gpt-4o-mini' },
      { action: 'stop' },
      { action: 'ask', approve_amount: 0.25 },
    ]);
});

test('the budget screen lists model calls whose cost was not fully recorded', async ({ page }) => {
  await openBudget(page);
  await page.goto(BUDGET_PATH);

  const gaps = page.getByTestId('budget-cost-gaps');
  await expect(gaps).toContainText('The model has no price');
  await expect(gaps).toContainText('Ended after the request finished');
  await expect(gaps).toContainText('api.example.com (3)');
  await expect(gaps).not.toContainText('No token usage');
});
