// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { appendFileSync, mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { afterAll, beforeAll, expect, test } from 'bun:test';

const REPO_ROOT = join(import.meta.dir, '..');
const TURBO = join(REPO_ROOT, 'node_modules/.bin/turbo');

const PACKAGES = [
  '@canyoncode/canyonos-sdk',
  '@canyonos/api',
  '@canyonos/cli-usage-api',
  '@repo/ui',
  'web',
];
const LINT_TASKS = PACKAGES.map((name) => `${name}#lint`);
const FORMAT_TASKS = PACKAGES.map((name) => `${name}#format:check`);

let checkout: string;
let originalHashes: Map<string, string>;

function run(command: string[], cwd: string) {
  const result = Bun.spawnSync(command, { cwd });
  if (result.exitCode !== 0) {
    throw new Error(`${command.join(' ')} failed: ${result.stderr.toString()}`);
  }
  return result.stdout.toString();
}

function taskHashes() {
  const plan = JSON.parse(
    run([TURBO, '--skip-infer', 'run', 'lint', 'format:check', '--dry=json'], checkout)
  ) as { tasks: { taskId: string; hash: string }[] };
  return new Map(plan.tasks.map((task) => [task.taskId, task.hash]));
}

async function tasksRerunAfterEditing(path: string, addedLine: string) {
  const file = Bun.file(join(checkout, path));
  const originalText = await file.text();
  appendFileSync(join(checkout, path), addedLine);
  try {
    const hashes = taskHashes();
    return [...originalHashes.keys()].filter(
      (taskId) => hashes.get(taskId) !== originalHashes.get(taskId)
    );
  } finally {
    await Bun.write(join(checkout, path), originalText);
  }
}

// Copies the files as they are now, uncommitted changes included, so the tests never edit
// the real configs.
beforeAll(() => {
  checkout = mkdtempSync(join(tmpdir(), 'can-1243-'));
  run(
    [
      'bash',
      '-c',
      'set -o pipefail; git ls-files -z --cached --others --exclude-standard --deduplicate |' +
        ' while IFS= read -r -d "" f; do if [[ -e $f || -L $f ]]; then printf "%s\\0" "$f"; fi; done |' +
        ' tar --null -T - -cf - | tar -xf - -C "$1"',
      'copy',
      checkout,
    ],
    REPO_ROOT
  );
  run(['git', 'init', '-q'], checkout);
  run(['git', 'add', '-A'], checkout);
  originalHashes = taskHashes();
}, 120_000);

afterAll(() => rmSync(checkout, { recursive: true, force: true }));

test('every TypeScript package is linted again after .oxlintrc.json or its own files change', async () => {
  expect([...originalHashes.keys()]).toEqual(expect.arrayContaining(LINT_TASKS));
  expect(await tasksRerunAfterEditing('packages/web/src/main.tsx', '\n')).toContain('web#lint');
  expect(
    await tasksRerunAfterEditing('packages/ui/src/components/card-heading.tsx', '\n')
  ).toContain('@repo/ui#lint');
  const rerunTasks = await tasksRerunAfterEditing('.oxlintrc.json', '\n');
  expect(LINT_TASKS.filter((taskId) => !rerunTasks.includes(taskId))).toEqual([]);
}, 120_000);

test('every TypeScript package is format-checked again after .prettierrc.mjs or its own files change', async () => {
  expect([...originalHashes.keys()]).toEqual(expect.arrayContaining(FORMAT_TASKS));
  expect(await tasksRerunAfterEditing('packages/web/src/main.tsx', '\n')).toContain(
    'web#format:check'
  );
  const rerunTasks = await tasksRerunAfterEditing('.prettierrc.mjs', '// edited\n');
  expect(FORMAT_TASKS.filter((taskId) => !rerunTasks.includes(taskId))).toEqual([]);
}, 120_000);

test('every TypeScript package is format-checked again after the root .gitignore changes', async () => {
  const rerunTasks = await tasksRerunAfterEditing('.gitignore', '# edited\n');
  expect(FORMAT_TASKS.filter((taskId) => !rerunTasks.includes(taskId))).toEqual([]);
}, 120_000);
