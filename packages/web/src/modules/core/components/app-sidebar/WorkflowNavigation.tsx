// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { useQuery } from '@tanstack/react-query';
import { Link, useMatchRoute, useParams } from '@tanstack/react-router';
import {
  ActivityIcon,
  ChartColumnIcon,
  ChevronRightIcon,
  FileTextIcon,
  FolderIcon,
  PiggyBankIcon,
  ScalingIcon,
  ScrollTextIcon,
  ShieldIcon,
  TriangleAlertIcon,
  WalletIcon,
  WaypointsIcon,
} from 'lucide-react';
import { useEffect, useReducer } from 'react';
import type { LucideIcon } from 'lucide-react';

import type { WorkflowSummary } from '@canyonos/api/workflows';

import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@repo/ui/shadcn/collapsible';
import { useSidebar } from '@repo/ui/shadcn/sidebar';
import { cn } from '@repo/ui/utils';
import { apiCall, canyonosAuthApi } from '@/api';
import { PALETTE } from '@/modules/core/navigation/navigation';
import {
  createWorkflowExpansionState,
  reduceWorkflowExpansion,
} from '@/modules/core/navigation/workflow-expansion';
import { workflowQueryKeys } from '@/modules/workflows/workflows.query-cache';

const WORKFLOW_COLORS = Object.values(PALETTE);

function workflowColor(workflow_id: string): string {
  let total = 0;
  for (let index = 0; index < workflow_id.length; index += 1) {
    total += workflow_id.charCodeAt(index);
  }
  return WORKFLOW_COLORS[total % WORKFLOW_COLORS.length] ?? PALETTE.emerald;
}

function ChildQueryError({
  message,
  on_retry,
}: {
  readonly message: string;
  readonly on_retry: () => void;
}) {
  return (
    <div className="flex items-center justify-between gap-2 px-3 py-1.5" role="alert">
      <span className="text-destructive truncate text-[0.6875rem]">{message}</span>
      <button
        type="button"
        onClick={on_retry}
        className="text-foreground hover:bg-foreground/[0.06] rounded-sm px-1.5 py-0.5 text-[0.6875rem] font-semibold"
      >
        Retry
      </button>
    </div>
  );
}

const ROUTE_ROW_CLASS =
  'hover:bg-foreground/[0.03] flex items-center gap-[0.4375rem] rounded-md py-[0.3125rem] pr-2.5 transition-colors';

const WORKFLOW_ROUTE_GROUPS = [
  {
    label: 'Monitoring',
    rows: [
      {
        to: '/workflows/$workflow_id',
        test_slug: 'manage',
        label: 'Costs',
        Icon: WalletIcon,
      },
      {
        to: '/workflows/$workflow_id/monitoring',
        test_slug: 'monitoring',
        label: 'Traces',
        Icon: WaypointsIcon,
      },
      {
        to: '/workflows/$workflow_id/errors',
        test_slug: 'errors',
        label: 'Errors',
        Icon: TriangleAlertIcon,
      },
      {
        to: '/workflows/$workflow_id/metrics',
        test_slug: 'metrics',
        label: 'Metrics',
        Icon: ChartColumnIcon,
      },
      {
        to: '/workflows/$workflow_id/logs',
        test_slug: 'logs',
        label: 'Logs',
        Icon: ScrollTextIcon,
      },
    ],
  },
  {
    label: 'Configuration',
    rows: [
      {
        to: '/workflows/$workflow_id/prompts',
        test_slug: 'prompts',
        label: 'Prompts',
        Icon: FileTextIcon,
      },
      {
        to: '/workflows/$workflow_id/scaling',
        test_slug: 'scaling',
        label: 'Scaling',
        Icon: ScalingIcon,
      },
      {
        to: '/workflows/$workflow_id/governance',
        test_slug: 'governance',
        label: 'Governance',
        Icon: ShieldIcon,
      },
      {
        to: '/workflows/$workflow_id/budget',
        test_slug: 'budget',
        label: 'Budget',
        Icon: PiggyBankIcon,
      },
    ],
  },
] as const;

type WorkflowRoute =
  | '/workflows/$workflow_id/status'
  | (typeof WORKFLOW_ROUTE_GROUPS)[number]['rows'][number]['to'];

function WorkflowRouteRow({
  workflow_id,
  to,
  label,
  Icon,
  test_id,
}: {
  readonly workflow_id: string;
  readonly to: WorkflowRoute;
  readonly label: string;
  readonly Icon: LucideIcon;
  readonly test_id: string;
}) {
  return (
    <Link
      to={to}
      params={{ workflow_id }}
      // The router marks a prefix match active, which would keep Costs current on /prompts, and
      // compares search params, which would unmark a row once the window lands in the URL.
      activeOptions={{ exact: true, includeSearch: false }}
      data-testid={test_id}
      className={cn(
        ROUTE_ROW_CLASS,
        'group/route data-[status=active]:bg-sidebar-accent pl-[1.875rem] data-[status=active]:shadow-sm'
      )}
    >
      <Icon
        className="text-muted-foreground group-data-[status=active]/route:text-primary size-[0.8125rem] shrink-0"
        strokeWidth={1.9}
      />
      <span className="text-sidebar-foreground group-data-[status=active]/route:text-primary min-w-0 flex-1 truncate font-mono text-[0.75rem] font-semibold">
        {label}
      </span>
    </Link>
  );
}

function WorkflowRow({ workflow }: { readonly workflow: WorkflowSummary }) {
  const params = useParams({ strict: false });
  const matchRoute = useMatchRoute();
  const is_active = params.workflow_id === workflow.id;
  const [expansion, dispatchExpansion] = useReducer(
    reduceWorkflowExpansion,
    is_active,
    createWorkflowExpansionState
  );
  const open = expansion.is_open;
  const color = workflowColor(workflow.id);
  const { state: sidebar_state, isMobile: is_mobile } = useSidebar();
  // In icon-collapsed mode the collapsible content is hidden, so the chevron has nothing to reveal
  // and is dropped — the row link is the whole row (mobile uses the full sheet).
  const is_icon_collapsed = sidebar_state === 'collapsed' && !is_mobile;

  useEffect(() => {
    dispatchExpansion({ type: 'activation_changed', is_active });
  }, [is_active]);

  const row_content = (
    <>
      <FolderIcon
        className="size-3.5 shrink-0"
        strokeWidth={1.8}
        style={{ color, fill: color, fillOpacity: 0.18 }}
      />
      <span
        className={cn(
          'app-sidebar-hide-when-collapsed text-foreground min-w-0 flex-1 truncate text-[0.84375rem] font-semibold',
          is_active && 'font-bold'
        )}
      >
        {workflow.name}
      </span>
    </>
  );

  return (
    <Collapsible
      open={open}
      onOpenChange={(is_open) => dispatchExpansion({ type: 'open_changed', is_open })}
      className="group/proj flex flex-col gap-[0.1875rem]"
    >
      <div className="app-sidebar-row app-sidebar-collapse-to-icon gap-2 px-2.5 py-[0.5625rem]">
        {is_icon_collapsed ? null : (
          <CollapsibleTrigger asChild>
            <button
              type="button"
              aria-label={`Toggle ${workflow.name} sources`}
              aria-expanded={open}
              data-testid={`nav-workflow-toggle-${workflow.id}`}
              className="app-sidebar-hide-when-collapsed text-muted-foreground hover:bg-foreground/[0.06] -ml-1 flex size-4 shrink-0 items-center justify-center rounded-sm transition-colors"
            >
              <ChevronRightIcon
                className={cn('size-3.5 transition-transform duration-150', open && 'rotate-90')}
                strokeWidth={2.2}
                aria-hidden
              />
            </button>
          </CollapsibleTrigger>
        )}
        {/* The row opens the workflow overview; reaching it should never cost a second click. The
            sources underneath are a detail of that workflow, so arriving also expands them — the
            chevron is what closes them again. */}
        <Link
          to="/workflows/$workflow_id/status"
          params={{ workflow_id: workflow.id }}
          onClick={() => dispatchExpansion({ type: 'open_changed', is_open: true })}
          data-testid={`nav-workflow-${workflow.id}`}
          aria-label={workflow.name}
          title={workflow.name}
          className="app-sidebar-collapse-to-icon flex min-w-0 flex-1 items-center gap-2 text-left"
        >
          {row_content}
        </Link>
      </div>

      <CollapsibleContent className="app-sidebar-hide-when-collapsed data-[state=closed]:animate-collapsible-up data-[state=open]:animate-collapsible-down overflow-hidden">
        <div className="flex flex-col gap-[0.1875rem]">
          <WorkflowRouteRow
            workflow_id={workflow.id}
            to="/workflows/$workflow_id/status"
            label="Status"
            Icon={ActivityIcon}
            test_id={`nav-workflow-status-${workflow.id}`}
          />
          {WORKFLOW_ROUTE_GROUPS.map((group) => (
            <Collapsible
              key={group.label}
              defaultOpen={group.rows.some((route) =>
                Boolean(matchRoute({ to: route.to, params: { workflow_id: workflow.id } }))
              )}
              role="group"
              aria-label={group.label}
              className="group/section flex flex-col gap-[0.1875rem]"
            >
              <CollapsibleTrigger asChild>
                <button
                  type="button"
                  className="text-muted-foreground hover:text-foreground flex items-center gap-1.5 pt-2.5 pb-1 pl-[1.25rem] text-left font-mono text-[0.75rem] font-semibold transition-colors"
                >
                  <ChevronRightIcon
                    className="size-3.5 shrink-0 transition-transform duration-150 group-data-[state=open]/section:rotate-90"
                    strokeWidth={2.2}
                    aria-hidden
                  />
                  {group.label}
                </button>
              </CollapsibleTrigger>
              <CollapsibleContent className="data-[state=closed]:animate-collapsible-up data-[state=open]:animate-collapsible-down flex flex-col gap-[0.1875rem] overflow-hidden">
                {group.rows.map((route) => (
                  <WorkflowRouteRow
                    key={route.to}
                    workflow_id={workflow.id}
                    to={route.to}
                    label={route.label}
                    Icon={route.Icon}
                    test_id={`nav-workflow-${route.test_slug}-${workflow.id}`}
                  />
                ))}
              </CollapsibleContent>
            </Collapsible>
          ))}
        </div>
      </CollapsibleContent>
    </Collapsible>
  );
}

export function WorkflowNavigation() {
  const workflows_query = useQuery({
    queryKey: workflowQueryKeys.all,
    queryFn: () => apiCall<WorkflowSummary[]>(() => canyonosAuthApi.v1.workflows.get()),
    retry: false,
  });

  return (
    <section aria-label="Workflows" className="app-sidebar-section">
      <div className="app-sidebar-hide-when-collapsed flex items-center gap-2 px-2.5 pt-1.75 pb-1.5">
        <span className="text-muted-foreground text-[0.6875rem] font-bold tracking-[0.07em] uppercase">
          Workflows
        </span>
        {workflows_query.data ? (
          <span className="text-muted-foreground font-mono text-[0.6875rem] font-semibold">
            {workflows_query.data.length}
          </span>
        ) : null}
      </div>

      {workflows_query.isPending ? (
        <span
          className="app-sidebar-hide-when-collapsed text-muted-foreground px-2.5 py-2 text-[0.75rem]"
          data-testid="workflows-loading"
        >
          Loading workflows…
        </span>
      ) : workflows_query.error ? (
        <div className="app-sidebar-hide-when-collapsed px-1" data-testid="workflows-error">
          <ChildQueryError
            message="Workflows unavailable"
            on_retry={() => void workflows_query.refetch()}
          />
        </div>
      ) : workflows_query.data.length === 0 ? (
        <WorkflowsEmpty />
      ) : (
        workflows_query.data.map((workflow) => (
          <WorkflowRow key={workflow.id} workflow={workflow} />
        ))
      )}
    </section>
  );
}

function WorkflowsEmpty() {
  return (
    <span
      className="app-sidebar-hide-when-collapsed text-muted-foreground px-2.5 py-2 text-[0.75rem]"
      data-testid="workflows-empty"
    >
      No workflows on this machine yet.
    </span>
  );
}
