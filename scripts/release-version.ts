// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { join } from 'node:path';

// `semver` marks a file that only takes SemVer, where 1.0.0rc1 is spelled 1.0.0-rc1 and
// 1.0.0.dev1 is spelled 1.0.0-dev1. SemVer orders dev1 before rc1, as PEP 440 does.
export type Manifest = { path: string; pattern: RegExp; semver?: boolean };

// Every file that states the shared version. `uv lock` derives its entries from the
// pyproject files. Bun does not refresh workspace versions in bun.lock, so `set`
// writes those entries after updating the lockfile.
export const manifests: Manifest[] = [
  { path: 'packages/cli/pyproject.toml', pattern: /^(version = ")([^"]+)(")$/m },
  { path: 'packages/core/pyproject.toml', pattern: /^(version = ")([^"]+)(")$/m },
  { path: 'packages/core/canyonos_core/__init__.py', pattern: /^(__version__ = ")([^"]+)(")$/m },
  { path: 'packages/core/shared/pyproject.toml', pattern: /^(version = ")([^"]+)(")$/m },
  // The CLI and core each pin canyonos-shared to the release they ship in.
  {
    path: 'packages/cli/pyproject.toml (canyonos-shared)',
    pattern: /^(\s*"canyonos-shared==)([^"]+)(",?)$/m,
  },
  {
    path: 'packages/core/pyproject.toml (canyonos-shared)',
    pattern: /^(\s*"canyonos-shared==)([^"]+)(",?)$/m,
  },
  // Bun drops a workspace's version from bun.lock when package.json does not hold SemVer,
  // and 1.0.0.dev1 is not.
  {
    path: 'packages/api/package.json',
    pattern: /^(\s*"version": ")([^"]+)(",?)$/m,
    semver: true,
  },
  {
    path: 'packages/web/package.json',
    pattern: /^(\s*"version": ")([^"]+)(",?)$/m,
    semver: true,
  },
  // The API's spec states the API's version, and CI checks the spec against the API.
  {
    path: 'packages/api/openapi.json',
    pattern: /^( {2}"info": \{\n(?: {4}.*\n)*? {4}"version": ")([^"]+)(")$/m,
    semver: true,
  },
  // The operator image defaults to the chart's appVersion, so both follow the release.
  {
    path: 'packages/operator/charts/canyonos-operator/Chart.yaml (version)',
    pattern: /^(version: )([^\s"]+)()$/m,
    semver: true,
  },
  {
    path: 'packages/operator/charts/canyonos-operator/Chart.yaml (appVersion)',
    pattern: /^(appVersion: ")([^"]+)(")$/m,
  },
];

export const lockfileEntries: Manifest[] = [
  { path: 'uv.lock (canyonos)', pattern: /^(name = "canyonos"\nversion = ")([^"]+)(")$/m },
  {
    path: 'uv.lock (canyonos-core)',
    pattern: /^(name = "canyonos-core"\nversion = ")([^"]+)(")$/m,
  },
  {
    path: 'uv.lock (canyonos-shared)',
    pattern: /^(name = "canyonos-shared"\nversion = ")([^"]+)(")$/m,
  },
  // Bun spells a pre-release the SemVer way, 1.0.0-rc1 or 1.0.0-dev1.
  {
    path: 'bun.lock (@canyonos/api)',
    pattern: /^(\s*"name": "@canyonos\/api",\n\s*"version": ")([^"]+)(",)$/m,
    semver: true,
  },
  {
    path: 'bun.lock (web)',
    pattern: /^(\s*"name": "web",\n\s*"version": ")([^"]+)(",)$/m,
    semver: true,
  },
];

// A final release such as 0.1.732, a release candidate such as 1.0.0rc1, or a development
// release such as 1.0.0.dev1, spelled the way PEP 440 normalizes it so PyPI, uv.lock and
// the image tags all agree.
const releaseVersionPattern = /^\d+\.\d+\.\d+(?:rc\d+|\.dev\d+)?$/;

export function isReleaseVersion(version: string): boolean {
  return releaseVersionPattern.test(version);
}

// A final release only: release candidates and development releases stay pre-releases, so
// they never become the latest or a supported version.
export function isFinalVersion(version: string): boolean {
  return /^\d+\.\d+\.\d+$/.test(version);
}

export function readVersion(manifest: Manifest, content: string): string {
  const version = content.match(manifest.pattern)?.[2];
  if (!version) throw new Error(`${manifest.path} has no version line.`);
  return manifest.semver
    ? version.replace(/-(rc\d+)$/, '$1').replace(/-(dev\d+)$/, '.$1')
    : version;
}

export function writeVersion(manifest: Manifest, content: string, version: string): string {
  readVersion(manifest, content);
  const spelled = manifest.semver
    ? version.replace(/(rc\d+)$/, '-$1').replace(/\.(dev\d+)$/, '-$1')
    : version;
  return content.replace(manifest.pattern, `$1${spelled}$3`);
}

export function findProblems(
  found: Array<{ path: string; version: string }>,
  expected?: string
): string[] {
  const malformed = found
    .filter((entry) => !isReleaseVersion(entry.version))
    .map(
      (entry) =>
        `${entry.path} is ${entry.version}, not a release version like 0.1.732, 1.0.0rc1 or 1.0.0.dev1.`
    );
  const reference = expected ?? found[0]?.version;
  if (!reference) return malformed;
  const mismatched = found
    .filter((entry) => entry.version !== reference)
    .map((entry) =>
      expected
        ? `${entry.path} is ${entry.version}, expected ${expected}.`
        : `${entry.path} is ${entry.version}, but ${found[0]!.path} is ${reference}.`
    );
  return [...malformed, ...mismatched];
}

function fileOf(manifest: Manifest): string {
  return manifest.path.replace(/ \(.*\)$/, '');
}

async function readAll(root: string): Promise<Array<{ path: string; version: string }>> {
  return Promise.all(
    [...manifests, ...lockfileEntries].map(async (manifest) => ({
      path: manifest.path,
      version: readVersion(manifest, await Bun.file(join(root, fileOf(manifest))).text()),
    }))
  );
}

async function check(root: string, expected?: string): Promise<void> {
  const problems = findProblems(await readAll(root), expected);
  for (const problem of problems) console.error(problem);
  if (problems.length > 0) process.exitCode = 1;
}

async function set(root: string, version: string): Promise<void> {
  if (!isReleaseVersion(version)) {
    throw new Error(`${version} is not a release version like 0.1.732, 1.0.0rc1 or 1.0.0.dev1.`);
  }
  for (const manifest of manifests) {
    const file = Bun.file(join(root, fileOf(manifest)));
    await Bun.write(file, writeVersion(manifest, await file.text(), version));
  }
  for (const command of [
    ['uv', 'lock'],
    ['bun', 'install', '--lockfile-only'],
  ]) {
    const run = Bun.spawnSync(command, { cwd: root, stdout: 'inherit', stderr: 'inherit' });
    if (run.exitCode !== 0) throw new Error(`${command.join(' ')} failed.`);
  }
  const bunLockPath = join(root, 'bun.lock');
  let bunLock = await Bun.file(bunLockPath).text();
  for (const entry of lockfileEntries.filter((entry) => fileOf(entry) === 'bun.lock')) {
    bunLock = writeVersion(entry, bunLock, version);
  }
  await Bun.write(bunLockPath, bunLock);
  await check(root, version);
}

if (import.meta.main) {
  const root = join(import.meta.dir, '..');
  const [mode, version] = process.argv.slice(2);
  if (mode === 'check') {
    await check(root, version || undefined);
  } else if (mode === 'set' && version) {
    await set(root, version);
  } else {
    throw new Error('Usage: bun run scripts/release-version.ts check [version] | set <version>');
  }
}
