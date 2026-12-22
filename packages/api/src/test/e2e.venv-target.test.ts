// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { chmodSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { afterAll, beforeAll, describe, expect, test } from 'bun:test';
import postgres from 'postgres';

import type { WorkflowGroupStatus } from '@api/modules/workflow-groups/workflow-groups.types';

import { TEST_DEPLOY_KEY } from './api-key-test.utils';
import { spawn_api } from './process-test.utils';
import { bearer } from './workflow-test.utils';
import type { SpawnedApi } from './process-test.utils';

// /v1/workflow-groups on the venv target, without core: a second API process started with
// CANYONOS_TARGET=venv, its own PGlite database folder and workspace, and CANYONOS_CORE_PYTHON pointing at
// core.sh, a stand-in for core's Python that records each call and plays `run-deploy`. The
// target is chosen once per process, so this one cannot share the suite's. What needs core
// itself (the venv builds, replicas as processes) is tests/e2e's.

// The real path: the stand-in's `pwd` resolves symlinks such as macOS's /var.
const root = realpathSync(mkdtempSync(join(tmpdir(), 'canyonos-venv-')));
const workspace = join(root, 'workspace');
const database = join(root, 'database');
const core = join(root, 'core.sh');
const calls_log = join(root, 'calls.log');
const authorized = bearer(TEST_DEPLOY_KEY);
const APPLY_TIMEOUT_MS = 30_000;
// Status reads while a second connection writes on the PGlite socket.
const SHARED_SOCKET_ROUNDS = 100;

// `core.sh -m canyonos_core.cli <command> ...`, or `core.sh -m canyonos_core.deploy_runner` for
// `run-deploy`: each call adds a line to calls.log, its command, cwd, CANYONOS_TARGET and env names.
// `run-deploy` reports itself up, answers each reload, records each signal in the group folder's
// `signals`, and on TERM reports itself stopped, as run-deploy does, and exits 143.
const CORE_SH = `#!/bin/sh
command=\${3:-run-deploy}
echo "$command|$(pwd)|$CANYONOS_TARGET|$(env | sed 's/=.*//' | sort | tr '\\n' ' ')" >> '${calls_log}'
started=$(date +%s)
seq=0
progress() {
  printf '{"version":"e2e","started_at":%s,"phase":"%s","message":null,"steps":[],"slowest_step":null,"last_output_at":null,"error":null,"error_code":null,"root_cause":null,"reload":{"seq":%s,"ok":true,"error":null},"stopping":%s,"finished":%s,"exit_code":%s}' \\
    "$started" "$1" "$seq" "$2" "$2" "$3" > "$CANYONOS_PROGRESS_FILE.tmp"
  mv "$CANYONOS_PROGRESS_FILE.tmp" "$CANYONOS_PROGRESS_FILE"
}
case "$command" in
  run-deploy)
    trap 'echo HUP >> signals; seq=$((seq + 1)); progress up false null' HUP
    trap 'echo USR1 >> signals; seq=$((seq + 1)); progress up false null' USR1
    trap 'echo TERM >> signals; progress stopped true 0; exit 143' TERM
    progress up false null
    echo 'controller started'
    echo 'polling every 2s'
    echo 'all agents up'
    if [ -n "$RUN_DEPLOY_EXIT_CODE" ]; then exit "$RUN_DEPLOY_EXIT_CODE"; fi
    while :; do sleep 1 & wait $!; done ;;
  check) echo '{"ok":true}' ;;
  put-workflow)
    printf '{"digests":{"%s/main.py":"%s"},"warnings":[],"test_query":null,"graph":null}' "$4" "$(cat "$6")" ;;
  *) echo '{"error":"not in the stand-in"}'; exit 2 ;;
esac
`;

const GROUP = crypto.randomUUID();
const RESTARTED = crypto.randomUUID();
const FAILING = crypto.randomUUID();

/** The Global Controller's env as the CLI writes it, but without DATABASE_URL, which this API's
 * own env has and which must not reach the Global Controller from there. */
const controller_env = (workflow_group_id: string) => ({
  CANYONOS_REDIS_HOST: '127.0.0.1',
  CANYONOS_REDIS_PORT: '6390',
  CANYONOS_DOCKER_PROJECT: 'hello',
  CANYONOS_WORKFLOW_GROUP_ID: workflow_group_id,
  CANYONOS_REDIS_PASSWORD: 'stand-in-password',
});

let venv_api: SpawnedApi | null = null;

const start_venv_api = () =>
  spawn_api({
    APP_ENV: 'test',
    LOG_LEVEL: 'warn',
    DATABASE_URL: database,
    CANYONOS_TARGET: 'venv',
    CANYONOS_WORKSPACE_DIR: workspace,
    CANYONOS_CORE_PYTHON: core,
  });

beforeAll(async () => {
  mkdirSync(workspace);
  await Bun.write(core, CORE_SH);
  chmodSync(core, 0o755);
  venv_api = await start_venv_api();
}, 35_000);

afterAll(async () => {
  await venv_api?.stop();
  // Each Global Controller a failed case left running, with what it started.
  for (const path of new Bun.Glob('*/.canyonos/controller.json').scanSync({ cwd: workspace })) {
    const { pid } = JSON.parse(readFileSync(join(workspace, path), 'utf8')) as { pid: number };
    Bun.spawnSync(['kill', '-KILL', '--', `-${pid}`]);
  }
  rmSync(root, { recursive: true, force: true });
});

const v1 = (path: string, init: RequestInit = {}) =>
  fetch(`${venv_api!.url}/v1/workflow-groups${path}`, {
    ...init,
    headers: { ...authorized, ...(init.headers as Record<string, string>) },
  });

const folder = (workflow_group_id: string) => join(workspace, workflow_group_id);

const put_settings = (workflow_group_id: string, config: string, workflow_id: string) =>
  v1(`/${workflow_group_id}`, {
    method: 'PUT',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ name: 'hello', config, env: null, workflows: [workflow_id] }),
  });

/** Uploads the workflow; the stand-in's `put-workflow` takes the body as its code's digest. */
const put_code = (workflow_group_id: string, workflow_id: string, code: string) =>
  v1(`/${workflow_group_id}/workflows/${workflow_id}`, {
    method: 'PUT',
    headers: { 'content-type': 'application/gzip' },
    body: code,
  });

/** Deploys one workflow as `canyonos deploy` does on venv: the Global Controller's env first,
 * then the settings and the workflow. */
async function deploy(
  workflow_group_id: string,
  env: Record<string, string>
): Promise<{ config: string; workflow_id: string }> {
  await Bun.write(
    join(folder(workflow_group_id), '.canyonos', 'controller-env.json'),
    JSON.stringify(env)
  );
  const workflow_id = crypto.randomUUID();
  const config =
    `workflow_group_id: ${workflow_group_id}\ntarget: venv\nprovider: local\n` +
    `workflows:\n  hello:\n    path: hello\n    workflow_id: ${workflow_id}\n`;
  expect((await put_settings(workflow_group_id, config, workflow_id)).status).toBe(200);
  expect((await put_code(workflow_group_id, workflow_id, 'code-v1')).status).toBe(200);
  return { config, workflow_id };
}

async function status(workflow_group_id: string): Promise<WorkflowGroupStatus> {
  return (await (await v1(`/${workflow_group_id}`)).json()) as WorkflowGroupStatus;
}

/** Polls the status until `done` holds for it. */
async function status_when(
  workflow_group_id: string,
  done: (current: WorkflowGroupStatus) => boolean
): Promise<WorkflowGroupStatus> {
  const deadline = Date.now() + APPLY_TIMEOUT_MS;
  for (;;) {
    const current = await status(workflow_group_id);
    if (done(current)) return current;
    if (Date.now() > deadline) {
      throw new Error(`Status never got there: ${JSON.stringify(current)}`);
    }
    await Bun.sleep(250);
  }
}

const applied_and_up = ({ running, phase, generation, applied_generation }: WorkflowGroupStatus) =>
  running && phase === 'up' && applied_generation === generation;

/** Each call the stand-in got, oldest first. */
const calls = () =>
  readFileSync(calls_log, 'utf8')
    .trim()
    .split('\n')
    .map((line) => {
      const [command, cwd, target, env = ''] = line.split('|');
      return { command, cwd, target, env: env.trim().split(' ') };
    });

/** The signals the group's stand-in `run-deploy` got, oldest first. */
const signals = (workflow_group_id: string) =>
  readFileSync(join(folder(workflow_group_id), 'signals'), 'utf8')
    .trim()
    .split('\n');

const controller_pid = async (workflow_group_id: string): Promise<number> =>
  (await Bun.file(join(folder(workflow_group_id), '.canyonos', 'controller.json')).json()).pid;

const is_running = (pid: number) => Bun.spawnSync(['kill', '-0', String(pid)]).exitCode === 0;

describe('the venv target', () => {
  let group = { config: '', workflow_id: '' };

  test(
    "a deploy starts the Global Controller as a host process with the group's env",
    async () => {
      group = await deploy(GROUP, controller_env(GROUP));
      const up = await status_when(GROUP, applied_and_up);
      expect(up).toMatchObject({ version: 'e2e', last_apply: { action: 'start', ok: true } });

      const run_deploy = calls().find(({ command }) => command === 'run-deploy');
      expect(run_deploy).toMatchObject({ cwd: folder(GROUP), target: 'venv' });
      expect(run_deploy?.env).toEqual(
        expect.arrayContaining([
          'PATH',
          'HOME',
          'CANYONOS_PROGRESS_FILE',
          ...Object.keys(controller_env(GROUP)),
        ])
      );
      expect(run_deploy?.env).not.toContain('DATABASE_URL');
      // The upload's commands run in the group folder too.
      expect(calls().find(({ command }) => command === 'put-workflow')?.cwd).toBe(folder(GROUP));
      expect(is_running(await controller_pid(GROUP))).toBe(true);
    },
    APPLY_TIMEOUT_MS + 5_000
  );

  test(
    'a config change sends HUP and a code change sends USR1',
    async () => {
      const changed = await put_settings(GROUP, `${group.config}# changed\n`, group.workflow_id);
      expect(changed.status).toBe(200);
      const reloaded = await status_when(GROUP, applied_and_up);
      expect(reloaded.last_apply).toMatchObject({ action: 'reload', ok: true });
      expect(signals(GROUP)).toEqual(['HUP']);

      expect((await put_code(GROUP, group.workflow_id, 'code-v2')).status).toBe(200);
      const rebuilt = await status_when(
        GROUP,
        (current) => applied_and_up(current) && current.last_apply?.action === 'restart'
      );
      expect(rebuilt.last_apply).toMatchObject({ action: 'restart', ok: true });
      expect(signals(GROUP)).toEqual(['HUP', 'USR1']);
      // Each reload checked the config first, in the group folder.
      expect(
        calls()
          .filter(({ command }) => command === 'check')
          .map(({ cwd }) => cwd)
      ).toEqual([folder(GROUP), folder(GROUP)]);
    },
    APPLY_TIMEOUT_MS * 2 + 5_000
  );

  test(
    'delete stops the Global Controller with TERM and reports it stopped',
    async () => {
      const pid = await controller_pid(GROUP);
      const deleted = await v1(`/${GROUP}`, { method: 'DELETE' });
      expect(deleted.status).toBe(200);
      expect(signals(GROUP)).toEqual(['HUP', 'USR1', 'TERM']);
      expect(is_running(pid)).toBe(false);
      expect(await status(GROUP)).toMatchObject({ running: false, phase: 'stopped', config: null });
    },
    APPLY_TIMEOUT_MS
  );

  test(
    'finds a running Global Controller after the API restarts',
    async () => {
      await deploy(RESTARTED, controller_env(RESTARTED));
      await status_when(RESTARTED, applied_and_up);
      const pid = await controller_pid(RESTARTED);

      await venv_api!.stop();
      venv_api = await start_venv_api();

      expect(await status(RESTARTED)).toMatchObject({ running: true, phase: 'up' });
      const listed = (await (await v1('')).json()) as {
        workflow_groups: { workflow_group_id: string }[];
      };
      expect(listed.workflow_groups.map(({ workflow_group_id }) => workflow_group_id)).toContain(
        RESTARTED
      );
      const deleted = await v1(`/${RESTARTED}`, { method: 'DELETE' });
      expect(deleted.status).toBe(200);
      expect(signals(RESTARTED)).toEqual(['TERM']);
      expect(is_running(pid)).toBe(false);
      expect(await status(RESTARTED)).toMatchObject({ running: false, phase: 'stopped' });
    },
    APPLY_TIMEOUT_MS * 2 + 35_000
  );

  test(
    'a Global Controller that exits 1 reports failed',
    async () => {
      await deploy(FAILING, { ...controller_env(FAILING), RUN_DEPLOY_EXIT_CODE: '1' });
      const failed = await status_when(
        FAILING,
        ({ phase, generation, applied_generation }) =>
          phase === 'failed' && applied_generation === generation
      );
      expect(failed).toMatchObject({
        running: false,
        error_code: 'controller_exited',
        last_apply: { action: 'start', ok: true },
      });
    },
    APPLY_TIMEOUT_MS + 5_000
  );

  test("the API's queries and a Global Controller's writes share the PGlite socket", async () => {
    // As a venv Global Controller writes telemetry: a transaction begun with a simple query,
    // then a statement with parameters, which uses the session's unnamed statement.
    const controller = postgres({
      path: join(database, '.s.PGSQL.5432'),
      max: 1,
      onnotice: () => undefined,
    });
    const write_errors: string[] = [];
    let writing = true;
    const writes = (async () => {
      while (writing) {
        await controller
          .begin((tx) =>
            tx.unsafe(
              'insert into workflow_requests (request_id, workflow_group_id, workflow_id) ' +
                'values ($1, $2, $3)',
              [crypto.randomUUID(), crypto.randomUUID(), 'hello']
            )
          )
          .catch((error: Error) => write_errors.push(error.message));
      }
    })();
    // A status looks the workflow group up with a statement with parameters too, and answers
    // 404 for one it doesn't find.
    const unknown = crypto.randomUUID();
    const other_answers: string[] = [];
    try {
      for (let i = 0; i < SHARED_SOCKET_ROUNDS; i++) {
        const answer = await v1(`/${unknown}`);
        if (answer.status !== 404) other_answers.push(`${answer.status} ${await answer.text()}`);
      }
    } finally {
      writing = false;
      await writes;
      await controller.end();
    }
    expect(other_answers).toEqual([]);
    expect(write_errors).toEqual([]);
  }, 30_000);

  test('logs returns the tail of controller.log', async () => {
    const tail = await v1(`/${FAILING}/logs/controller?tail=2`);
    expect(tail.headers.get('content-type')).toStartWith('text/plain');
    expect(await tail.text()).toBe('polling every 2s\nall agents up\n');

    const all = await v1(`/${FAILING}/logs/controller?tail=all`);
    expect(await all.text()).toBe('controller started\npolling every 2s\nall agents up\n');

    // A followed log ends once the Global Controller is gone.
    const followed = await v1(`/${FAILING}/logs/controller?tail=1&follow=true`);
    expect(await followed.text()).toBe('all agents up\n');
  }, 10_000);
});
