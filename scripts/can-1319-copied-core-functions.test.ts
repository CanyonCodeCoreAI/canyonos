// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { cpSync, existsSync, mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { afterAll, beforeAll, beforeEach, expect, test } from 'bun:test';

const REPO_ROOT = join(import.meta.dir, '..');
const CORE = 'packages/core/canyonos_core';
const FIRST = `${CORE}/controller/can_1319_first.py`;
const SECOND = `${CORE}/llm_gateway/can_1319_second.py`;
const TIMEOUT_MS = 120_000;

let checkout: string;

function run(command: string[], cwd = REPO_ROOT) {
  const result = Bun.spawnSync(command, { cwd });
  return {
    exitCode: result.exitCode,
    stdout: result.stdout.toString(),
    output: result.stdout.toString() + result.stderr.toString(),
  };
}

function check() {
  const script = join(checkout, 'scripts/copied-values-check.py');
  return run(['uv', 'run', '--frozen', 'python', script]);
}

function write(path: string, source: string) {
  return Bun.write(join(checkout, path), source);
}

beforeAll(() => {
  checkout = mkdtempSync(join(tmpdir(), 'can-1319-'));
  const listed = run([
    'git',
    'ls-files',
    '-z',
    '--cached',
    '--others',
    '--exclude-standard',
    '--',
    'packages',
    'scripts',
    'skills',
    '.github',
  ]).stdout;
  for (const path of listed.split('\0')) {
    if (path && existsSync(join(REPO_ROOT, path))) {
      cpSync(join(REPO_ROOT, path), join(checkout, path));
    }
  }
  expect(run(['git', 'init', '-q'], checkout).exitCode).toBe(0);
}, TIMEOUT_MS);

beforeEach(() => {
  for (const path of [FIRST, SECOND]) {
    rmSync(join(checkout, path), { force: true });
  }
});

afterAll(() => {
  rmSync(checkout, { force: true, recursive: true });
});

test(
  'a function copied between core files fails the check, whatever its name, parameters and docstring',
  async () => {
    expect(check().exitCode).toBe(0);

    await write(
      FIRST,
      `def _share_of(part, whole):
    """How much of the whole a part is."""
    if not whole:
        return 0.0
    return round(part / whole, 3)
`
    );
    await write(
      SECOND,
      `def used_ratio(used, limit):
    if not limit:
        return 0.0
    return round(used / limit, 3)
`
    );

    const copied = check();
    expect(copied.exitCode).toBe(1);
    expect(copied.output).toContain(FIRST);
    expect(copied.output).toContain(SECOND);
  },
  TIMEOUT_MS
);

test(
  'only copies are reported, not functions that use no parameter or do something else',
  async () => {
    await write(
      FIRST,
      `def _copied_total(rows, start):
    return start + sum(row["cost"] for row in rows)


def _ignores_its_parameter(machine):
    return None


def _different_code(rows, start):
    return start + sum(row["tokens"] for row in rows)
`
    );
    await write(
      SECOND,
      `def _copied_sum(entries, base):
    return base + sum(row["cost"] for row in entries)


def _also_ignores_its_parameter(replica):
    return None


def _other_different_code(rows, start):
    return start - sum(row["tokens"] for row in rows)
`
    );

    const { exitCode, output } = check();
    expect(exitCode).toBe(1);
    expect(output).toContain('_copied_');
    expect(output).not.toContain('ignores_its_parameter');
    expect(output).not.toContain('different_code');
  },
  TIMEOUT_MS
);

// Prints the source of the public one-parameter function in canyonos_shared that gives
// each of these results. Only short functions that test a type are called.
const FIND_SHARED = `
import ast, importlib, json, sys
from pathlib import Path
import canyonos_shared

expected = {
    "text": [(b"caf\\xc3\\xa9", "caf\\u00e9"), ("text", "text"), (None, None)],
    "number": [(1, True), (1.5, True), (True, False), ("1", False), (None, False)],
}[sys.argv[1]]
for path in sorted(Path(canyonos_shared.__file__).parent.glob("*.py")):
    source = path.read_text(encoding="utf-8")
    for node in ast.parse(source).body:
        if not isinstance(node, ast.FunctionDef) or node.name.startswith("_"):
            continue
        code = ast.get_source_segment(source, node)
        if len(node.args.args) != 1 or len(node.body) > 4 or "isinstance(" not in code:
            continue
        name = "canyonos_shared" if path.stem == "__init__" else f"canyonos_shared.{path.stem}"
        function = getattr(importlib.import_module(name), node.name)
        try:
            found = all(
                type(function(value)) is type(result) and function(value) == result
                for value, result in expected
            )
        except Exception:
            continue
        if found:
            print(json.dumps(code))
            sys.exit()
sys.exit("canyonos_shared has no such public function")
`;

test.each([
  ['text', 'turns a Redis reply into text'],
  ['number', 'tells whether a value is a number'],
])(
  'canyonos_shared holds the %s helper, which %s, and copying it into core fails the check',
  async (kind) => {
    const shared = run(['uv', 'run', '--frozen', 'python', '-c', FIND_SHARED, kind]);
    expect(shared.output).not.toContain('has no such public function');
    expect(shared.exitCode).toBe(0);

    await write(FIRST, `${JSON.parse(shared.stdout)}\n`);

    const copied = check();
    expect(copied.exitCode).toBe(1);
    expect(copied.output).toContain(FIRST);
  },
  TIMEOUT_MS
);
