// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

// Builds the CanyonOS API into the folder given as canyonos-api-<platform>.tar.gz, one per
// platform of the CLI's binaries, each holding canyonos-api/canyonos-api: an executable with
// every file the API reads embedded, so it runs without Bun, node_modules or a checkout.

import { cpSync, mkdirSync, mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';

import { $ } from 'bun';

const root = join(import.meta.dir, '..');
const pglite = dirname(Bun.resolveSync('@electric-sql/pglite', join(root, 'packages/api')));

const TARGETS = {
  'macos-arm64': 'bun-darwin-arm64',
  'macos-x86_64': 'bun-darwin-x64',
  'linux-x86_64': 'bun-linux-x64',
  'linux-arm64': 'bun-linux-arm64',
} as const;

// Each key is the path its reader resolves against import.meta.url, which in the executable is
// the entry's for every module. The entry's folder is as deep as one in src/modules, so the
// '../../db' and '../../../../core' paths those modules use still land inside the bundle.
const ENTRY_DIR = 'packages/api/src/modules/entry';
const READ_FILES = {
  migrations: 'packages/api/src/db/migrations',
  proto: 'packages/api/src/modules/telemetry/proto',
  '../../db/helloworld.fixture.json.gz': 'packages/api/src/db/helloworld.fixture.json.gz',
  '../../db/portfolio.fixture.json.gz': 'packages/api/src/db/portfolio.fixture.json.gz',
  '../../../../core/canyonos_core/controller/proto/local_controller.proto':
    'packages/core/canyonos_core/controller/proto/local_controller.proto',
  'pglite.wasm': join(pglite, 'pglite.wasm'),
  'initdb.wasm': join(pglite, 'initdb.wasm'),
  'pglite.data': join(pglite, 'pglite.data'),
};

const [out] = process.argv.slice(2);
if (!out) throw new Error('Usage: bun run scripts/build-api-artifact.ts <output-folder>');

const stage = mkdtempSync(join(tmpdir(), 'canyonos-api-'));
for (const [path, source] of Object.entries(READ_FILES)) {
  cpSync(resolve(root, source), join(stage, ENTRY_DIR, path), { recursive: true });
}
const embeds = [...new Bun.Glob('**').scanSync(stage)].map(
  (file) => `import ${JSON.stringify(join(stage, file))} with { type: 'file' };`
);
const entry = join(stage, ENTRY_DIR, 'canyonos-api.js');
const server = join(root, 'packages/api/src/server.ts');
await Bun.write(entry, [`import ${JSON.stringify(server)};`, ...embeds].join('\n'));

mkdirSync(out, { recursive: true });
for (const [platform, target] of Object.entries(TARGETS)) {
  const folder = join(stage, platform);
  await Bun.build({
    entrypoints: [entry],
    root: stage,
    compile: { target, outfile: join(folder, 'canyonos-api', 'canyonos-api') },
    naming: { asset: '[dir]/[name].[ext]' },
  });
  await $`tar -czf ${resolve(out, `canyonos-api-${platform}.tar.gz`)} -C ${folder} canyonos-api`;
}
rmSync(stage, { recursive: true });
