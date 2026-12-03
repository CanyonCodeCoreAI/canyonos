// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { defineConfig } from 'tsup';

export default defineConfig((options) => ({
  entry: {
    client: 'src/sdk/client.ts',
    core: 'src/sdk/core.ts',
    auth: 'src/sdk/auth.ts',
    resources: 'src/sdk/resources.ts',
    workflows: 'src/sdk/workflows.ts',
    requests: 'src/sdk/requests.ts',
    metrics: 'src/sdk/metrics.ts',
    monitoring: 'src/sdk/monitoring.ts',
    prompts: 'src/sdk/prompts.ts',
    scaling: 'src/sdk/scaling.ts',
    governance: 'src/sdk/governance.ts',
    budget: 'src/sdk/budget.ts',
    'workflow-groups': 'src/sdk/workflow-groups.ts',
  },
  format: ['esm'],
  dts: true,
  splitting: true,
  clean: !options.watch,
  outDir: 'dist',
  external: ['zod'],
}));
