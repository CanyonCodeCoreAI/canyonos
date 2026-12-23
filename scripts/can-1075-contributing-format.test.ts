// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { join } from 'node:path';

import { expect, test } from 'bun:test';

const REPO_ROOT = join(import.meta.dir, '..');

test('CONTRIBUTING.md passes prettier --check with no ignore file', () => {
  const check = Bun.spawnSync(
    ['bunx', 'prettier', '--ignore-path', '/dev/null', '--check', 'CONTRIBUTING.md'],
    { cwd: REPO_ROOT }
  );
  expect(check.stderr.toString()).not.toContain('CONTRIBUTING.md');
  expect(check.exitCode).toBe(0);
}, 60_000);
