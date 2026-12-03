// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { createFileRoute } from '@tanstack/react-router';

import { BudgetScreen } from '@/modules/budget/budget.screen';

export const Route = createFileRoute('/_authenticated/workflows/$workflow_id/budget')({
  component: BudgetRoute,
});

function BudgetRoute() {
  const { workflow_id } = Route.useParams();
  return <BudgetScreen workflow_id={workflow_id} />;
}
