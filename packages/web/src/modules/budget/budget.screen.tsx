// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { useQuery } from '@tanstack/react-query';
import { CheckIcon, InfoIcon, XIcon } from 'lucide-react';
import { useState } from 'react';
import type { UseQueryResult } from '@tanstack/react-query';

import type {
  BudgetQuestion,
  BudgetRequest,
  BudgetResponse,
  CostGaps as CostGapsData,
  OnMaxCost,
} from '@canyonos/api/budget';

import { Meter } from '@repo/ui/components/meter';
import { Button } from '@repo/ui/shadcn/button';
import { Card } from '@repo/ui/shadcn/card';
import { Input } from '@repo/ui/shadcn/input';
import { Skeleton } from '@repo/ui/shadcn/skeleton';
import { ToggleGroup, ToggleGroupItem } from '@repo/ui/shadcn/toggle-group';
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@repo/ui/shadcn/tooltip';
import {
  budgetQueryOptions,
  useAnswerRequest,
  useSetMaxCostPerRequest,
  useSetOnMaxCost,
} from '@/modules/budget/budget.queries';
import { EmptyState } from '@/modules/core/components/EmptyState';
import { QueryError } from '@/modules/core/components/QueryError';
import { UsdInput } from '@/modules/core/components/UsdInput';
import { formatMoneyValue, shortRequestId } from '@/modules/workflows/workflows.format';

// A paused request is still running: it waits on a person before its next LLM call.
const COLUMNS = ['Request', 'Cost', 'Waiting on'];

const SUGGESTED_SWITCH_MODEL = 'claude-haiku-5-5';

const ON_MAX_COST_HELP: Record<OnMaxCost['action'], string> = {
  stop: 'The request fails at its next LLM call.',
  ask: "The request pauses until someone approves more spend or stops it, here or through the API. Each Approve adds the amount you set, or the request's own max cost when blank.",
  switch_model: 'The rest of the request runs on the model you name, with no further cap.',
};

const ON_MAX_COST_LABELS: Record<OnMaxCost['action'], string> = {
  stop: 'Stop',
  ask: 'Ask',
  switch_model: 'Switch model',
};

/** One bullet per choice: what it does to a request at its max cost. */
function OnMaxCostHelp() {
  return (
    <ul className="list-disc space-y-1 pl-4">
      {(Object.keys(ON_MAX_COST_LABELS) as OnMaxCost['action'][]).map((action) => (
        <li key={action}>
          <span className="font-semibold">{ON_MAX_COST_LABELS[action]}:</span>{' '}
          {ON_MAX_COST_HELP[action]}
        </li>
      ))}
    </ul>
  );
}

export function BudgetScreen({ workflow_id }: { readonly workflow_id: string }) {
  const query = useQuery(budgetQueryOptions(workflow_id));

  return (
    <main
      className="scroll-area flex min-h-0 flex-1 flex-col gap-5 overflow-y-auto p-7"
      data-testid="budget-screen"
      data-workflow-id={workflow_id}
    >
      <header className="flex flex-col gap-1.5">
        <h1 className="text-foreground text-[1.5rem] leading-none font-bold tracking-tight text-balance">
          Budget
        </h1>
        <p className="text-muted-foreground max-w-prose text-sm text-pretty">
          Requests sent with a max cost, and those waiting for a yes to go on past it or past an
          agent&apos;s spend cap.
        </p>
      </header>
      {query.data ? (
        <MaxCostPerRequest
          workflow_id={workflow_id}
          max_cost_per_request={query.data.max_cost_per_request}
          on_max_cost={query.data.on_max_cost}
        />
      ) : null}
      <BudgetBody workflow_id={workflow_id} query={query} />
      {query.data ? <CostGaps cost_gaps={query.data.cost_gaps} /> : null}
    </main>
  );
}

// The most hosts listed for connections the gateway does not check.
const LISTED_HOSTS = 5;

const COST_GAP_COLUMNS = ['Missing cost', 'Count', 'Cost'];

/** One row per kind of model call whose cost was not fully recorded; nothing when none was. */
function CostGaps({ cost_gaps }: { readonly cost_gaps: CostGapsData }) {
  const hosts = Object.entries(cost_gaps.unknown_hosts)
    .sort(([, a], [, b]) => b - a)
    .slice(0, LISTED_HOSTS)
    .map(([host, count]) => `${host} (${count})`)
    .join(', ');
  const rows: [string, number, number | null][] = [
    ['No token usage in the response. Recorded with 0 tokens.', cost_gaps.no_usage, null],
    ['The model has no price. Counted as $0.', cost_gaps.no_price, null],
    [
      'Sent without a call ID. The cost is not shown on any call.',
      cost_gaps.no_future_id,
      cost_gaps.no_future_id_cost,
    ],
    [
      "Ended after the request finished. Not in the request's cost.",
      cost_gaps.late_calls,
      cost_gaps.late_cost,
    ],
    ['Not recorded. Redis did not accept the write.', cost_gaps.lost_writes, cost_gaps.lost_cost],
    [
      hosts
        ? `Encrypted connections to hosts not checked for model calls: ${hosts}.`
        : 'Encrypted connections to hosts not checked for model calls.',
      cost_gaps.unknown_host,
      null,
    ],
  ];
  const shown = rows.filter(([, count]) => count > 0);
  if (shown.length === 0) return null;
  return (
    <Card className="max-w-5xl overflow-hidden">
      <table className="w-full text-sm" data-testid="budget-cost-gaps">
        <thead>
          <tr className="text-muted-foreground border-border/60 border-b text-left text-[0.6875rem] font-semibold tracking-wide uppercase">
            {COST_GAP_COLUMNS.map((label) => (
              <th key={label} scope="col" className="px-4 py-2.5 font-semibold">
                {label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {shown.map(([label, count, cost]) => (
            <tr key={label} className="border-border/50 border-b last:border-b-0">
              <td className="text-foreground px-4 py-2.5 text-xs text-pretty">{label}</td>
              <td className="px-4 py-2.5 font-mono text-xs tabular-nums">{count}</td>
              <td className="px-4 py-2.5 font-mono text-xs tabular-nums">
                {cost === null ? '' : formatMoneyValue(cost)}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </Card>
  );
}

function MaxCostPerRequest({
  workflow_id,
  max_cost_per_request,
  on_max_cost,
}: {
  readonly workflow_id: string;
  readonly max_cost_per_request: number | null;
  readonly on_max_cost: OnMaxCost;
}) {
  const save = useSetMaxCostPerRequest(workflow_id);
  const [usd, setUsd] = useState('');
  return (
    <Card className="max-w-5xl gap-4 p-4" data-testid="budget-max-cost">
      <form
        className="flex flex-col gap-3"
        aria-label="Max cost per request"
        onSubmit={(event) => {
          event.preventDefault();
          save.mutate(Number(usd), { onSuccess: () => setUsd('') });
        }}
      >
        <h2 className="text-foreground text-[0.8125rem] font-semibold">Max cost per request</h2>
        <p className="text-muted-foreground text-xs text-pretty">
          Default:{' '}
          <span
            className="text-foreground font-mono tabular-nums"
            data-testid="budget-max-cost-current"
          >
            {max_cost_per_request === null ? 'none' : formatMoneyValue(max_cost_per_request)}
          </span>
          . A request&apos;s own <code>_context.max_cost</code> overrides it.
        </p>
        <div className="flex flex-wrap items-center gap-2">
          <UsdInput
            required
            className="w-28"
            aria-label="Max cost per request in USD"
            value={usd}
            onChange={(event) => setUsd(event.target.value)}
          />
          <Button type="submit" size="sm" disabled={save.isPending}>
            Save
          </Button>
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={save.isPending || max_cost_per_request === null}
            onClick={() => save.mutate(null)}
          >
            Clear
          </Button>
        </div>
        {save.error ? (
          <p className="text-destructive text-xs" role="alert" data-testid="budget-max-cost-error">
            {save.error.message}
          </p>
        ) : null}
      </form>
      <OnMaxCostForm workflow_id={workflow_id} on_max_cost={on_max_cost} />
    </Card>
  );
}

function OnMaxCostForm({
  workflow_id,
  on_max_cost,
}: {
  readonly workflow_id: string;
  readonly on_max_cost: OnMaxCost;
}) {
  const save = useSetOnMaxCost(workflow_id);
  const [action, setAction] = useState(on_max_cost.action);
  const [model, setModel] = useState(
    on_max_cost.action === 'switch_model' ? on_max_cost.model : SUGGESTED_SWITCH_MODEL
  );
  const [approve_amount, setApproveAmount] = useState(
    on_max_cost.action === 'ask' ? String(on_max_cost.approve_amount ?? '') : ''
  );
  return (
    <form
      className="flex flex-col gap-3"
      aria-label="When a request reaches its max cost"
      onSubmit={(event) => {
        event.preventDefault();
        save.mutate(
          action === 'switch_model'
            ? { action, model }
            : action === 'ask' && approve_amount
              ? { action, approve_amount: Number(approve_amount) }
              : { action }
        );
      }}
    >
      <div className="flex items-center gap-1.5">
        <h3 className="text-foreground text-[0.8125rem] font-semibold">
          When a request reaches its max cost
        </h3>
        <TooltipProvider delayDuration={150}>
          <Tooltip>
            <TooltipTrigger asChild>
              <button
                type="button"
                aria-label="What each choice does"
                // Radix tooltips never open on tap, so the description also lives in the hidden span.
                aria-describedby="on-max-cost-help"
                className="text-muted-foreground hover:text-foreground focus-visible:ring-ring rounded-full focus-visible:ring-2 focus-visible:outline-none"
              >
                <InfoIcon className="size-3.5" />
              </button>
            </TooltipTrigger>
            <TooltipContent side="right" className="max-w-xs">
              <OnMaxCostHelp />
            </TooltipContent>
          </Tooltip>
        </TooltipProvider>
        <div id="on-max-cost-help" className="sr-only">
          <OnMaxCostHelp />
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <ToggleGroup
          type="single"
          size="sm"
          aria-label="Action"
          value={action}
          onValueChange={(next) => {
            if (next) setAction(next as OnMaxCost['action']);
          }}
        >
          {Object.entries(ON_MAX_COST_LABELS).map(([value, label]) => (
            <ToggleGroupItem key={value} value={value}>
              {label}
            </ToggleGroupItem>
          ))}
        </ToggleGroup>
        {action === 'switch_model' ? (
          <Input
            required
            className="text-foreground w-64"
            aria-label="Model to switch to"
            placeholder="Model id"
            value={model}
            onChange={(event) => setModel(event.target.value)}
          />
        ) : null}
        {action === 'ask' ? (
          <label className="text-muted-foreground flex items-center gap-2 text-xs">
            Each Approve adds
            <UsdInput
              className="w-40"
              placeholder="Request's max cost"
              value={approve_amount}
              onChange={(event) => setApproveAmount(event.target.value)}
            />
          </label>
        ) : null}
        <Button type="submit" size="sm" disabled={save.isPending}>
          Save
        </Button>
      </div>
      {save.error ? (
        <p className="text-destructive text-xs" role="alert" data-testid="budget-on-max-cost-error">
          {save.error.message}
        </p>
      ) : null}
    </form>
  );
}

function BudgetBody({
  workflow_id,
  query,
}: {
  readonly workflow_id: string;
  readonly query: UseQueryResult<BudgetResponse, Error>;
}) {
  if (query.data === undefined && query.isError && !query.isFetching) {
    return (
      <QueryError
        className="max-w-3xl"
        message={query.error.message || 'Could not load the requests.'}
        onRetry={() => void query.refetch()}
        test_id="budget-error"
        retry_test_id="budget-retry"
      />
    );
  }
  if (query.data === undefined) {
    return (
      <Skeleton
        className="h-40 w-full max-w-5xl rounded-lg"
        aria-busy="true"
        data-testid="budget-loading"
      />
    );
  }
  if (query.data.requests.length === 0) {
    return (
      <EmptyState size="section" test_id="budget-empty">
        No request has a max cost or is waiting on a budget.
      </EmptyState>
    );
  }
  return (
    <Card className="max-w-5xl overflow-hidden">
      <table className="w-full text-sm" data-testid="budget-table">
        <thead>
          <tr className="text-muted-foreground border-border/60 border-b text-left text-[0.6875rem] font-semibold tracking-wide uppercase">
            {COLUMNS.map((label) => (
              <th key={label} scope="col" className="px-4 py-2.5 font-semibold">
                {label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {query.data.requests.map((request) => (
            <RequestRow key={request.request_id} workflow_id={workflow_id} request={request} />
          ))}
        </tbody>
      </table>
    </Card>
  );
}

function RequestRow({
  workflow_id,
  request,
}: {
  readonly workflow_id: string;
  readonly request: BudgetRequest;
}) {
  return (
    <tr
      className="border-border/50 border-b align-top last:border-b-0"
      data-testid="budget-request"
      data-request-id={request.request_id}
    >
      <th
        scope="row"
        className="text-foreground px-4 py-2.5 text-left font-mono text-xs font-semibold"
        title={request.request_id}
      >
        {shortRequestId(request.request_id)}
      </th>
      <td className="px-4 py-2.5">
        <CostBar cost={request.cost} max_cost={request.max_cost} />
      </td>
      <td className="px-4 py-2.5">
        {request.question ? (
          <Waiting
            workflow_id={workflow_id}
            request_id={request.request_id}
            question={request.question}
          />
        ) : null}
      </td>
    </tr>
  );
}

function CostBar({ cost, max_cost }: { readonly cost: number; readonly max_cost: number | null }) {
  if (max_cost === null) {
    return <span className="font-mono text-xs tabular-nums">{formatMoneyValue(cost)}</span>;
  }
  const spent = `${formatMoneyValue(cost)} of ${formatMoneyValue(max_cost)}`;
  return (
    <div className="flex min-w-40 flex-col gap-1.5">
      <span className="font-mono text-xs tabular-nums">{spent}</span>
      {/* A max cost of 0 is reached before the first call. */}
      <Meter
        value={max_cost > 0 ? (cost / max_cost) * 100 : 100}
        color="var(--primary)"
        label="Cost against the max cost"
        valueText={spent}
      />
    </div>
  );
}

function Waiting({
  workflow_id,
  request_id,
  question,
}: {
  readonly workflow_id: string;
  readonly request_id: string;
  readonly question: BudgetQuestion;
}) {
  const answer = useAnswerRequest(workflow_id, request_id);
  const over_max_cost = question.reason === 'max_cost';
  return (
    <div className="flex flex-col gap-2">
      <p className="text-foreground text-xs text-pretty" data-testid="budget-question">
        {over_max_cost
          ? `${question.agent} reached the max cost: ${formatMoneyValue(question.cost)} of ${formatMoneyValue(question.max_cost)}`
          : `${question.agent} is over its spend cap: ${formatMoneyValue(question.spent_usd)} of ${formatMoneyValue(question.cap_usd)}`}
      </p>
      <div className="flex gap-2">
        <Button
          type="button"
          size="sm"
          disabled={answer.isPending}
          onClick={() => answer.mutate(true)}
          data-testid="budget-approve"
        >
          <CheckIcon aria-hidden />
          {over_max_cost ? `Approve +${formatMoneyValue(question.requested)}` : 'Approve'}
        </Button>
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={answer.isPending}
          onClick={() => answer.mutate(false)}
          data-testid="budget-stop"
        >
          <XIcon aria-hidden />
          Stop
        </Button>
      </div>
      {answer.error ? (
        <p className="text-destructive text-xs" role="alert" data-testid="budget-answer-error">
          {answer.error.message}
        </p>
      ) : null}
    </div>
  );
}
