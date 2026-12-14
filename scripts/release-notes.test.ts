// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { expect, test } from 'bun:test';

import { pickPreviousRelease, runReleaseNotesPipeline } from './release-notes';
import type { Release } from './release-notes';

function release(tagName: string, day: string, prerelease = false): Release {
  return { tagName, draft: false, prerelease, publishedAt: `2026-11-${day}T00:00:00Z` };
}

const stable = release('v0.2.2', '12');
const dev = release('v0.2.3.dev1', '17');
const candidate = release('v0.2.3rc1', '24');
const final = release('v0.2.3', '25');

test('a final release skips dev and rc tags even when GitHub marks them as final', () => {
  expect(pickPreviousRelease(final, [dev, stable]).tagName).toBe('v0.2.2');
  expect(pickPreviousRelease(final, [stable, dev, candidate]).tagName).toBe('v0.2.2');
});

test('a final release with only earlier prereleases requires an explicit predecessor', () => {
  expect(() => pickPreviousRelease(final, [dev, candidate])).toThrow('previous_tag');
});

test('a prerelease compares with the latest earlier release on its line', () => {
  expect(pickPreviousRelease(candidate, [stable, final, dev]).tagName).toBe('v0.2.3.dev1');
});

test('an explicit predecessor is used for the comparison', async () => {
  const comparisons: string[][] = [];
  await runReleaseNotesPipeline(
    {
      targetTag: final.tagName,
      previousTag: dev.tagName,
      repository: 'example/canyonos',
      outputDirectory: '.',
    },
    {
      findPreviousRelease: async () => pickPreviousRelease(final, [stable, dev]),
      isAncestor: async () => true,
      listRangeCommits: async (previousTag, targetTag) => {
        comparisons.push([previousTag, targetTag]);
        return [];
      },
      listAssociatedPullRequests: async () => [],
      listPullRequestFiles: async () => [],
      queryLinearIssues: async () => [],
      generateClaudeNotes: async () => '',
      writeFile: async () => {},
    }
  );

  expect(comparisons).toEqual([[dev.tagName, final.tagName]]);
});
