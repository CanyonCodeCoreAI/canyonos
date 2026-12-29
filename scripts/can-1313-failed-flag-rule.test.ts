// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { cpSync, existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { afterAll, beforeAll, expect, test } from 'bun:test';

const REPO_ROOT = join(import.meta.dir, '..');
const CORE = 'packages/core/canyonos_core';

const COMPARED_WITH_ONE = [
  ['controller/future.py', 'str(record.hget("key", "failed")) == "1"'],
  ['controller/local_controller.py', 'str(record.get("failed")) == "1"'],
  ['controller/local_controller_frontend.py', 'str(record.get("failed")) == "1"'],
  ['controller/request_deadlines.py', 'str(failed) == "1"'],
  ['controller/global_controller.py', 'str(record.get("failed")) == "1"'],
];
const PASSED_TO_INT = [
  ['controller/utils/otel_writer.py', 'int(record.get("failed") or 0)'],
  ['controller/utils/request_cleanup.py', 'int(record.get("failed") or 0)'],
];

let checkout: string;
let unchanged: { exitCode: number; output: string };

function runCheck() {
  const check = Bun.spawnSync(
    ['uv', 'run', '--frozen', '--project', REPO_ROOT, 'python', 'scripts/core-rules-check.py'],
    { cwd: checkout }
  );
  return {
    exitCode: check.exitCode,
    output: check.stdout.toString() + check.stderr.toString(),
  };
}

/** Runs the check with each expression added to the end of its file, and returns its
 * exit code and which of the added lines it did not report. */
function checkWith(added: string[][]) {
  const originals = new Map<string, string>();
  const places: string[] = [];
  for (const [file, expression] of added) {
    const path = join(checkout, CORE, file!);
    const source = readFileSync(path, 'utf8');
    originals.set(path, source);
    const before = `${source}\n\ndef can_1313_probe(record, failed):\n`;
    writeFileSync(path, `${before}    return ${expression}\n\n\ncan_1313_probe({}, 0)\n`);
    places.push(`${CORE}/${file}:${before.split('\n').length}:`);
  }
  const { exitCode, output } = runCheck();
  for (const [path, source] of originals) writeFileSync(path, source);
  return { exitCode, unreported: places.filter((place) => !output.includes(place)) };
}

beforeAll(() => {
  checkout = mkdtempSync(join(tmpdir(), 'can-1313-'));
  const listed = Bun.spawnSync(
    ['git', 'ls-files', '-z', '--cached', '--others', '--exclude-standard'],
    { cwd: REPO_ROOT }
  );
  for (const file of new Set(listed.stdout.toString().split('\0').filter(Boolean))) {
    const source = join(REPO_ROOT, file);
    if (existsSync(source)) {
      cpSync(source, join(checkout, file), { recursive: true, verbatimSymlinks: true });
    }
  }
  Bun.spawnSync(['git', 'init', '-q'], { cwd: checkout });
  unchanged = runCheck();
}, 120_000);

afterAll(() => rmSync(checkout, { recursive: true, force: true }));

test('core-rules-check fails on a failed flag compared with "1" by hand', () => {
  expect(unchanged).toEqual({ exitCode: 0, output: expect.any(String) });
  expect(checkWith(COMPARED_WITH_ONE)).toEqual({ exitCode: 1, unreported: [] });
}, 120_000);

test('core-rules-check fails on a failed flag passed to int() by hand', () => {
  expect(unchanged).toEqual({ exitCode: 0, output: expect.any(String) });
  expect(checkWith(PASSED_TO_INT)).toEqual({ exitCode: 1, unreported: [] });
}, 120_000);
