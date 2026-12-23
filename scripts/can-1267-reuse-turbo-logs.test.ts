// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { afterAll, beforeAll, expect, test } from 'bun:test';

const REPO_ROOT = join(import.meta.dir, '..');

const TURBO_LOG = join(REPO_ROOT, 'packages/cli-usage-api/.turbo/turbo-lint.log');

let shimDirectory: string;

async function writeShim(name: string, body: string) {
  const path = join(shimDirectory, name);
  await Bun.write(path, `#!/bin/sh\n${body}`);
  Bun.spawnSync(['chmod', '+x', path]);
}

beforeAll(async () => {
  shimDirectory = mkdtempSync(join(tmpdir(), 'can-1267-'));

  const git = Bun.which('git');
  const uv = Bun.which('uv');
  const bun = Bun.which('bun');
  const reuseStarted = join(shimDirectory, 'reuse-started');
  const lintStarted = join(shimDirectory, 'lint-started');
  const lintFinished = join(shimDirectory, 'lint-finished');
  const filesListed = join(shimDirectory, 'files-listed');

  // Skips the Python checks other than `reuse lint`: their result depends on the
  // Python version.
  await writeShim(
    'uv',
    `case " $* " in
  *" reuse "*) touch '${reuseStarted}' ;;
  *" ruff "* | *" ty "* | *" python "*) exit 0 ;;
esac
exec '${uv}' "$@"
`
  );

  // Keeps the usage API's lint running until `reuse lint` has listed the ignored files,
  // or for 30 seconds if `reuse lint` never starts alongside it.
  await writeShim(
    'bun',
    `case "$PWD $* " in
  */packages/cli-usage-api" run lint "*) ;;
  *) exec '${bun}' "$@" ;;
esac
touch '${lintStarted}'
waited=0
while [ ! -e '${reuseStarted}' ] && [ "$waited" -lt 30 ]; do
  sleep 1
  waited=$((waited + 1))
done
while [ -e '${reuseStarted}' ] && [ ! -e '${filesListed}' ] && [ "$waited" -lt 200 ]; do
  sleep 1
  waited=$((waited + 1))
done
'${bun}' "$@"
status=$?
touch '${lintFinished}'
exit $status
`
  );

  // When `reuse lint` lists the ignored files while the lint is still running, leaves out
  // Turbo's logs, as if Turbo wrote them just after the listing.
  await writeShim(
    'git',
    `case " $* " in
  *" ls-files "*" --ignored "*) ;;
  *) exec '${git}' "$@" ;;
esac
waited=0
while [ ! -e '${lintStarted}' ] && [ "$waited" -lt 60 ]; do
  sleep 1
  waited=$((waited + 1))
done
if [ -e '${lintStarted}' ] && [ ! -e '${lintFinished}' ]; then
  '${git}' "$@" | tr '\\0' '\\n' | grep -v '^packages/.*\\.turbo/' | tr '\\n' '\\0'
  touch '${filesListed}'
  waited=0
  while [ ! -e '${TURBO_LOG}' ] && [ "$waited" -lt 120 ]; do
    sleep 1
    waited=$((waited + 1))
  done
else
  exec '${git}' "$@"
fi
`
  );
});

afterAll(() => rmSync(shimDirectory, { recursive: true, force: true }));

test('bun run check passes reuse lint when Turbo writes its logs during the lint', () => {
  const check = Bun.spawnSync(['bun', 'run', 'check'], {
    cwd: REPO_ROOT,
    env: {
      ...process.env,
      PATH: `${shimDirectory}:${process.env.PATH}`,
      TURBO_CONCURRENCY: '50',
      TURBO_CACHE_DIR: join(shimDirectory, 'turbo-cache'),
    },
  });
  const output = check.stdout.toString() + check.stderr.toString();
  const unlicensedLogs = output
    .split('\n')
    .filter((line) => /license:check: \* .*\.turbo\/.*\.log/.test(line));

  expect(unlicensedLogs).toEqual([]);
  expect(output).toContain('Your project is compliant with version');
}, 600_000);
