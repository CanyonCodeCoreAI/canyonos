// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { execFile, spawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { mkdtempSync, rmSync } from 'node:fs';
import { createServer } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { promisify } from 'node:util';
import type { AddressInfo } from 'node:net';

import { expect, test } from '@playwright/test';
import type { Locator, Page } from '@playwright/test';

import { authenticate, hashApiKey, TEST_API_KEY } from './helpers/auth';
import { expectPath } from './helpers/session';
import { apiBaseUrl } from './helpers/workflows';

// Stopping a running workflow from the dashboard, against a real API on the Docker target: one API
// per test, with a database of its own. A stand-in Global Controller, with the container, network
// and volumes `canyonos deploy` makes, runs a workflow group of two workflows. It holds the group's
// Redis and takes each agent the API marks stopped to no replicas, after a drain, as the real one
// does. The page's API calls are sent on to that API.

test.describe.configure({ mode: 'default', timeout: 240_000 });

const run = promisify(execFile);
const docker = async (...args: string[]): Promise<string> =>
  (await run('docker', args)).stdout.trim();

const WORKSPACE_ROOT = new URL('../../../../', import.meta.url).pathname;
const API_SERVER = join(WORKSPACE_ROOT, 'packages/api/src/server.ts');
const DOCKER_SOCKET = '/var/run/docker.sock';
const IMAGE = 'canyonos-can-652-controller:e2e';
const api_origin = new URL(apiBaseUrl).origin;

// `python -m canyonos_core.cli <command>`, as the API's upload jobs call it.
const PYTHON = `#!/bin/sh
case "$3" in
  put-workflow) echo '{"digests":{"hello/main.py":"v1"},"warnings":[],"test_query":null,"graph":null}' ;;
  remove-workflows) echo '{"removed":[]}' ;;
  *) echo '{"ok":true}' ;;
esac
`;
// Reports the deploy up, publishes its workflows and agents, holds stopped agents at 0 replicas and
// the others at 1, and on TERM ends cleanly.
const CONTROLLER = `#!/bin/sh
mkdir -p /var/lib/canyonos
redis-server --port 6379 --save '' &
until redis-cli ping >/dev/null 2>&1; do sleep 0.1; done
active=
for agent in $AGENTS; do
  redis-cli set "agent:$agent:spec" "{\\"name\\":\\"$agent\\",\\"replicas\\":1,\\"workflow\\":\\"\${agent%%.*}\\"}"
  redis-cli set "agent:$agent:desired_replicas" 1
  redis-cli hset routing_table:replicas "$agent" '["replica:50051"]'
  active="$active\${active:+,}\\"$agent\\""
done
redis-cli set agents:active "[$active]"
redis-cli hset endpoint:address routes "$ROUTES"
redis-cli hset controller:identity workflow_group_id "$CANYONOS_WORKFLOW_GROUP_ID" workflows "$WORKFLOWS"
printf '{"version":"e2e","started_at":%s,"phase":"up","message":null,"steps":[],"slowest_step":null,"last_output_at":null,"error":null,"error_code":null,"root_cause":null,"reload":{"seq":0,"ok":null,"error":null},"stopping":false,"finished":false,"exit_code":null}' "$(date +%s)" > /var/lib/canyonos/progress.json
trap 'redis-cli shutdown nosave; exit 0' TERM
while :; do
  for agent in $AGENTS; do
    if [ "$(redis-cli sismember agents:stopped "$agent")" = 0 ]; then
      redis-cli set "agent:$agent:desired_replicas" 1
      redis-cli hset routing_table:replicas "$agent" '["replica:50051"]'
    elif [ "$(redis-cli get "agent:$agent:desired_replicas")" = 0 ]; then
      redis-cli hset routing_table:replicas "$agent" '[]'
    else
      redis-cli set "agent:$agent:desired_replicas" 0
    fi
  done >/dev/null
  sleep 1 & wait $!
done
`;
const base64 = (text: string) => Buffer.from(text).toString('base64');
// Copied out of the Redis image, whose own `VOLUME` would leave a volume behind per container.
const DOCKERFILE = `FROM scratch
COPY --from=redis:7-alpine / /
ENV PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
RUN echo ${base64(PYTHON)} | base64 -d > /usr/local/bin/python \\
 && echo ${base64(CONTROLLER)} | base64 -d > /usr/local/bin/controller \\
 && chmod +x /usr/local/bin/python /usr/local/bin/controller
ENTRYPOINT ["controller"]
`;

async function free_port(): Promise<number> {
  const probe = createServer();
  await new Promise<void>((resolve) => probe.listen(0, '127.0.0.1', resolve));
  const { port } = probe.address() as AddressInfo;
  await new Promise((resolve) => probe.close(resolve));
  return port;
}

interface RunningApi {
  readonly url: string;
  stop(): Promise<void>;
}

async function start_api(): Promise<RunningApi> {
  const port = await free_port();
  const url = `http://127.0.0.1:${port}`;
  const database = mkdtempSync(join(tmpdir(), 'can-652-'));
  let output = '';
  const child = spawn('bun', ['--no-env-file', API_SERVER], {
    cwd: join(WORKSPACE_ROOT, 'packages/api'),
    env: {
      ...process.env,
      NODE_ENV: 'test',
      APP_ENV: 'test',
      LOG_LEVEL: 'warn',
      PORT: String(port),
      HOST: '127.0.0.1',
      API_URL: url,
      DATABASE_URL: join(database, 'db'),
      DOCKER_SOCKET,
      // Loopback, so the API reaches each registered Redis on its published port.
      CANYONOS_REDIS_HOST: '127.0.0.1',
      CANYONOS_REDIS_PORT: '1',
    },
  });
  for (const stream of [child.stdout, child.stderr]) {
    stream.on('data', (chunk: Buffer) => (output += chunk.toString()));
  }
  const exited = new Promise<void>((resolve) => child.once('exit', () => resolve()));
  const stop = async () => {
    child.kill('SIGTERM');
    const killer = setTimeout(() => child.kill('SIGKILL'), 10_000);
    await exited;
    clearTimeout(killer);
    rmSync(database, { recursive: true, force: true });
  };
  try {
    await expect
      .poll(
        () =>
          fetch(`${url}/v1/readyz`).then(
            ({ status }) => status,
            () => 0
          ),
        {
          timeout: 60_000,
        }
      )
      .toBe(200);
  } catch (error) {
    await stop();
    throw new Error(`The API did not start:\n${output}`, { cause: error });
  }
  return { url, stop };
}

interface Workflow {
  readonly name: string;
  readonly workflow_id: string;
}

interface Deploy {
  readonly container: string;
  readonly workflow: Workflow;
  readonly sibling: Workflow;
}

const projects: string[] = [];

/** Deploys two workflows as one workflow group, as `canyonos deploy` does: network, volumes and
 * container, then the settings, the registration and the uploads, after which the API starts the
 * container. */
async function deploy(api: RunningApi): Promise<Deploy> {
  const name = `can652-${randomUUID().slice(0, 8)}`;
  const project = `canyonos-${name}`;
  const workflow_group_id = randomUUID();
  const redis_port = await free_port();
  const workflow = { name, workflow_id: randomUUID() };
  const sibling = { name: `${name}-sibling`, workflow_id: randomUUID() };
  const workflows = [workflow, sibling];
  const names = Object.fromEntries(workflows.map((w) => [w.workflow_id, w.name]));
  const routes = workflows.map((w) => ({
    workflow: w.name,
    workflow_id: w.workflow_id,
    agent: `${w.name}.main`,
    method: 'run',
    arguments: ['query'],
  }));
  const agents = workflows.flatMap((w) => [`${w.name}.main`, `${w.name}.helper`]);
  const volumes = [`${project}-workspace`, `${project}-redis-login`];
  const label = `com.docker.compose.project=${project}`;
  projects.push(project);
  await docker('network', 'create', '--label', label, project);
  for (const volume of volumes) await docker('volume', 'create', '--label', label, volume);
  const container = await docker(
    'create',
    ...['--name', `${project}-global-controller`, '--network', project],
    ...['--label', label, '--label', 'canyonos.role=global-controller'],
    ...['--label', `canyonos.workflow_group_id=${workflow_group_id}`],
    ...['-v', `${volumes[0]}:/workspace`, '-v', `${volumes[1]}:/run/canyonos/redis`],
    ...['-p', `127.0.0.1:${redis_port}:6379`],
    ...['-e', `CANYONOS_WORKFLOW_GROUP_ID=${workflow_group_id}`],
    ...['-e', `CANYONOS_DOCKER_PROJECT=${name}`],
    ...['-e', `WORKFLOWS=${JSON.stringify(names)}`],
    ...['-e', `AGENTS=${agents.join(' ')}`],
    ...['-e', `ROUTES=${JSON.stringify(routes)}`],
    IMAGE
  );

  const group = `${api.url}/v1/workflow-groups/${workflow_group_id}`;
  const headers = {
    authorization: `Bearer ${TEST_API_KEY}`,
    'content-type': 'application/json',
  };
  const put = async (path: string, body: string, content_type = 'application/json') => {
    const response = await fetch(`${group}${path}`, {
      method: 'PUT',
      headers: { ...headers, 'content-type': content_type },
      body,
    });
    expect(response.status, await response.text()).toBe(200);
  };
  const config =
    `workflow_group_id: ${workflow_group_id}\ntarget: docker\nprovider: local\n` +
    `workflows:\n` +
    workflows
      .map((w) => `  ${w.name}:\n    path: ${w.name}\n    workflow_id: ${w.workflow_id}\n`)
      .join('');
  await put(
    '',
    JSON.stringify({
      name,
      config,
      env: null,
      workflows: workflows.map((w) => w.workflow_id),
      api_key_hash: hashApiKey(TEST_API_KEY),
    })
  );
  await put(
    '/registration',
    JSON.stringify({
      workflows: names,
      redis_host: `${project}-redis-localhost`,
      redis_port,
      redis_username: '',
      redis_password: '',
      redis_tls: null,
    })
  );
  for (const { workflow_id } of workflows) {
    await put(`/workflows/${workflow_id}`, 'an archive', 'application/gzip');
  }
  await expect
    .poll(
      async () =>
        ((await (await fetch(group, { headers })).json()) as { phase: string | null }).phase,
      { timeout: 60_000 }
    )
    .toBe('up');
  return { container, workflow, sibling };
}

const listed = async (...args: string[]): Promise<string[]> =>
  (await docker(...args)).split('\n').filter(Boolean);

const containers_of = (project: string) =>
  listed('ps', '-aq', '--filter', `label=com.docker.compose.project=${project}`);
const volumes_of = (project: string) =>
  listed('volume', 'ls', '-q', '--filter', `label=com.docker.compose.project=${project}`);

let api: RunningApi;

test.beforeAll(async () => {
  const folder = mkdtempSync(join(tmpdir(), 'can-652-image-'));
  try {
    const built = run('docker', ['build', '-t', IMAGE, '-f', '-', folder]);
    built.child.stdin!.end(DOCKERFILE);
    await built;
  } finally {
    rmSync(folder, { recursive: true, force: true });
  }
});

test.beforeEach(async () => {
  api = await start_api();
});

test.afterEach(async () => {
  await api?.stop();
  for (const project of projects.splice(0)) {
    const containers = await containers_of(project);
    if (containers.length > 0) await docker('rm', '-f', '-v', ...containers);
    const volumes = await volumes_of(project);
    if (volumes.length > 0) await docker('volume', 'rm', ...volumes);
    await docker('network', 'rm', project).catch(() => undefined);
  }
});

/** Opens the workflow's status screen on `api`; returns the changes the page asks of it. */
async function open_status(page: Page, { workflow_id, name }: Workflow): Promise<string[]> {
  const changes: string[] = [];
  await page.route(
    (url) => url.origin === api_origin,
    async (route) => {
      const request = route.request();
      if (request.method() !== 'GET') changes.push(`${request.method()} ${request.url()}`);
      try {
        const response = await route.fetch({
          url: request.url().replace(api_origin, api.url),
          timeout: 0,
        });
        await route.fulfill({
          response,
          headers: { ...response.headers(), 'access-control-allow-origin': '*' },
        });
      } catch {
        await route.abort().catch(() => undefined);
      }
    }
  );
  await authenticate(page);
  await page.goto(`/workflows/${workflow_id}/status`);
  await expect(page.getByRole('heading', { name, level: 1 })).toBeVisible();
  await expect(page.getByTestId('status-badge')).toHaveText('Running');
  await expect(page.getByTestId('status-endpoint-url')).toContainText(workflow_id);
  return changes;
}

/** Presses `stop`, and the Stop of a confirmation when one asks before anything is sent. */
async function press_stop(page: Page, stop: Locator, changes: string[]): Promise<void> {
  await expect(stop).toBeVisible();
  await stop.click();
  const sent = () => changes.length > 0;
  const asked = await expect
    .poll(sent, { timeout: 2_000 })
    .toBe(true)
    .then(
      () => false,
      () => true
    );
  if (asked) {
    await page
      .getByRole('alertdialog')
      .or(page.getByRole('dialog'))
      .last()
      .getByRole('button', { name: /^stop\b/i })
      .click();
  }
  await expect.poll(sent).toBe(true);
}

const redis_cli = ({ container }: Deploy, ...args: string[]) =>
  docker('exec', container, 'redis-cli', ...args);

/** Expects every agent of the stopped workflow to be at 0 replicas, and the other workflow of the
 * workflow group to run on, its page included. */
async function expect_stopped_alone(page: Page, deployed: Deploy): Promise<void> {
  const desired = (workflow: Workflow) =>
    Promise.all(
      ['main', 'helper'].map((agent) =>
        redis_cli(deployed, 'get', `agent:${workflow.name}.${agent}:desired_replicas`)
      )
    );
  expect(await desired(deployed.workflow)).toEqual(['0', '0']);
  expect(await desired(deployed.sibling)).toEqual(['1', '1']);
  await page.goto(`/workflows/${deployed.sibling.workflow_id}/status`);
  await expect(page.getByRole('heading', { name: deployed.sibling.name, level: 1 })).toBeVisible();
  await expect(page.getByTestId('status-badge')).toHaveText('Running');
  await expect(page.getByTestId('status-endpoint-url')).toContainText(deployed.sibling.workflow_id);
}

/** Expects the page to say the workflow is stopped, and to offer no endpoint to call. */
async function expect_stopped(page: Page): Promise<void> {
  await expect(page.getByTestId('status-badge')).toHaveText('Not running', { timeout: 60_000 });
  await expect(page.getByTestId('status-endpoint')).toBeVisible();
  await expect(page.getByTestId('status-endpoint-url')).toHaveCount(0);
}

/** Deletes the workflow through its dialog, open or not, and expects it gone. */
async function delete_workflow(page: Page, { workflow_id }: Workflow): Promise<void> {
  const confirm = page.getByTestId('status-delete-confirm');
  // A finished stop may leave a dialog open that is not the one that deletes.
  if (!(await confirm.isVisible())) {
    if ((await page.getByRole('alertdialog').count()) > 0) await page.keyboard.press('Escape');
    await page.getByTestId('status-delete-workflow').click();
  }
  await confirm.click();
  await expectPath(page, '/workflows');
  const gone = await fetch(`${api.url}/v1/workflows/${workflow_id}`, {
    headers: { authorization: `Bearer ${TEST_API_KEY}` },
  });
  expect(gone.status).toBe(404);
}

test('Stop on the status screen stops that workflow only, which can then be deleted', async ({
  page,
}) => {
  const deployed = await deploy(api);
  const changes = await open_status(page, deployed.workflow);

  await press_stop(
    page,
    page.getByTestId('status-screen').getByRole('button', { name: /^stop\b/i }),
    changes
  );
  await expect_stopped(page);
  await page.reload();
  await expect_stopped(page);

  await expect_stopped_alone(page, deployed);
  await page.goto(`/workflows/${deployed.workflow.workflow_id}/status`);
  await expect_stopped(page);
  await delete_workflow(page, deployed.workflow);
  await expect_stopped_alone(page, deployed);
});

test('the Delete dialog of a running workflow offers Stop, after which it can be deleted', async ({
  page,
}) => {
  const deployed = await deploy(api);
  const { workflow } = deployed;
  const changes = await open_status(page, workflow);

  await page.getByTestId('status-delete-workflow').click();
  const dialog = page.getByTestId('status-delete-dialog');
  await expect(dialog).toContainText(`${workflow.name} is still running`);
  await press_stop(page, dialog.getByRole('button', { name: /^stop\b/i }), changes);

  await expect_stopped(page);
  await delete_workflow(page, workflow);
  await expect_stopped_alone(page, deployed);
});
