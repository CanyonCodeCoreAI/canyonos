// SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
// SPDX-License-Identifier: AGPL-3.0-only

import { join } from 'node:path';

import { query } from '@anthropic-ai/claude-agent-sdk';

export type Release = {
  tagName: string;
  draft: boolean;
  prerelease: boolean;
  publishedAt: string | null;
};
export type PullRequest = {
  number: number;
  url: string;
  title: string;
  body: string | null;
  headRefName: string;
  mergedAt: string | null;
  author: string | null;
};
export type LinearIssue = {
  identifier: string;
  title: string;
  description: string | null;
  state: { name: string; type: string };
  labels: string[];
  project: { name: string } | null;
  cycle: { name: string; number: number | null } | null;
};
export type ReleasablePackage = { name: string; paths: string[]; scopes: string[] };
export type FallbackPullRequest = Pick<PullRequest, 'title' | 'body'> & { packages?: string[] };
export type NotesSection = { name: string; kind: 'package' | 'security' };
export type ReleaseNotesAudit = {
  targetTag: string;
  previousTag?: string;
  status: 'failed' | 'generated';
  failure?: string;
  security: number[];
  packages: Array<{ name: string; pullRequests: number[] }>;
  pullRequests: Array<
    Omit<PullRequest, 'body'> & {
      identifiers: string[];
      packages: string[];
      security: boolean;
      source: 'linear' | 'fallback' | 'internal' | 'excluded';
    }
  >;
  issues: Array<{
    identifier: string;
    status: 'validated' | 'missing' | 'canceled' | 'incomplete';
    state?: string;
  }>;
};

export type PipelineDependencies = {
  findPreviousRelease: (target: ReleaseTarget) => Promise<Release>;
  isAncestor: (previousTag: string, targetTag: string) => Promise<boolean>;
  listRangeCommits: (previousTag: string, targetTag: string) => Promise<string[]>;
  listAssociatedPullRequests: (commit: string) => Promise<PullRequest[]>;
  listPullRequestFiles: (pullRequestNumber: number) => Promise<string[]>;
  queryLinearIssues: (identifiers: string[]) => Promise<LinearIssue[]>;
  generateClaudeNotes: (
    section: NotesSection,
    issues: LinearIssue[],
    fallbackPullRequests: FallbackPullRequest[]
  ) => Promise<string>;
  writeFile: (path: string, content: string) => Promise<void>;
};

export type ReleaseTarget = Pick<Release, 'tagName' | 'publishedAt'>;

export type PipelineOptions = {
  targetTag: string;
  targetRef?: string;
  targetPublishedAt?: string | null;
  previousTag?: string;
  repository: string;
  outputDirectory: string;
};

export type PipelineResult =
  | { ok: true; audit: ReleaseNotesAudit; markdown: string }
  | { ok: false; audit: ReleaseNotesAudit };

export const releasablePackages: ReleasablePackage[] = [
  {
    name: 'CLI',
    paths: ['packages/cli/'],
    scopes: ['cli'],
  },
  {
    name: 'Core',
    paths: ['packages/core/'],
    scopes: ['core'],
  },
  {
    name: 'API',
    paths: ['packages/api/'],
    scopes: ['api', 'dashboard'],
  },
  {
    name: 'Web',
    paths: ['packages/web/', 'packages/ui/'],
    scopes: ['web', 'ui', 'dashboard'],
  },
];

export const releaseTagPattern = /^v\d+\.\d+\.\d+(?:rc\d+|\.dev\d+)?$/;
const finalReleaseTagPattern = /^v\d+\.\d+\.\d+$/;

const identifierPattern = /\bCAN-(\d+)\b/gi;

// Linear's closing keywords, each followed by one or more issues written as CAN-1, a Linear
// issue URL, or a Markdown link to one, separated by commas or "and".
const issueReference = String.raw`\[?(?:https?://linear\.app/[\w-]+/issue/)?CAN-\d+[^\s,]*`;
const closingReferencePattern = new RegExp(
  String.raw`\b(?:clos(?:e|es|ed|ing)|fix(?:es|ed|ing)?|resolv(?:e|es|ed|ing)|complet(?:e|es|ed|ing))\b:?\s+(${issueReference}(?:\s*(?:,|\band\b)\s*${issueReference})*)`,
  'gi'
);

export function extractCanIdentifiers(
  pullRequest: Pick<PullRequest, 'title' | 'headRefName' | 'body'>
): string[] {
  const prose = (pullRequest.body ?? '').replace(/```[\s\S]*?```|`[^`\n]*`/g, ' ');
  const closingReferences = [...prose.matchAll(closingReferencePattern)].map((match) => match[1]!);
  const identifiers = new Set<string>();
  for (const value of [pullRequest.title, pullRequest.headRefName, ...closingReferences]) {
    for (const match of value.matchAll(identifierPattern)) {
      identifiers.add(`CAN-${match[1]}`);
    }
  }
  return [...identifiers].sort();
}

export function deduplicatePullRequests(pullRequests: PullRequest[]): PullRequest[] {
  const byNumber = new Map<number, PullRequest>();
  for (const pullRequest of pullRequests) {
    if (pullRequest.mergedAt) byNumber.set(pullRequest.number, pullRequest);
  }
  return [...byNumber.values()].sort((left, right) => left.number - right.number);
}

export function deduplicateIssues(issues: LinearIssue[]): LinearIssue[] {
  return [...new Map(issues.map((issue) => [issue.identifier.toUpperCase(), issue])).values()].sort(
    (left, right) => left.identifier.localeCompare(right.identifier)
  );
}

export function validateLinearIssues(
  identifiers: string[],
  issues: LinearIssue[]
): ReleaseNotesAudit['issues'] {
  const issuesByIdentifier = new Map(
    issues.map((issue) => [issue.identifier.toUpperCase(), issue])
  );
  return identifiers.map((identifier) => {
    const issue = issuesByIdentifier.get(identifier);
    if (!issue) return { identifier, status: 'missing' };
    if (issue.state.type === 'canceled') {
      return { identifier, status: 'canceled', state: issue.state.name };
    }
    if (issue.state.type !== 'completed') {
      return { identifier, status: 'incomplete', state: issue.state.name };
    }
    return { identifier, status: 'validated', state: issue.state.name };
  });
}

export function releaseLine(tagName: string): string {
  return tagName.replace(/v?\d[\w.+-]*$/, '');
}

// GitHub can mark a dev or rc tag as a full release, so check the tag as well.
export function pickPreviousRelease(target: ReleaseTarget, releases: Release[]): Release {
  const line = releaseLine(target.tagName);
  const final = finalReleaseTagPattern.test(target.tagName);
  const earlier = releases
    .filter((release) => !release.draft && release.publishedAt)
    .filter((release) => release.tagName !== target.tagName)
    .filter((release) => releaseLine(release.tagName) === line)
    .filter((release) => !target.publishedAt || release.publishedAt! < target.publishedAt)
    .filter(
      (release) => !final || (!release.prerelease && finalReleaseTagPattern.test(release.tagName))
    )
    .sort((left, right) => right.publishedAt!.localeCompare(left.publishedAt!));
  const previous = earlier[0];
  if (!previous) {
    const releaseKind = final ? 'stable release' : 'release';
    throw new Error(
      `No previous published ${releaseKind} exists before ${target.tagName}. Set previous_tag to choose a comparison base.`
    );
  }
  return previous;
}

export function packagesTouchedBy<T extends ReleasablePackage>(
  files: string[],
  packages: T[]
): T[] {
  return packages.filter((releasable) =>
    files.some((file) => releasable.paths.some((path) => file.startsWith(path)))
  );
}

const internalTypePattern =
  /^(ci|chore|build|test|tests|docs|style|refactor|release)(\([^)]*\))?!?:/i;

export function isInternalPullRequest(pullRequest: Pick<PullRequest, 'title'>): boolean {
  return internalTypePattern.test(pullRequest.title.trim());
}

const securityTitlePattern = /\b(?:security|cves?|cve-\d{4}-\d+|vulnerabilit(?:y|ies))\b/i;

// A security fix is announced in its own section, whatever the pull request type says, so a
// dependency bump or image rebuild that closes a CVE is never filed as internal.
export function isSecurityChange(
  pullRequest: Pick<PullRequest, 'title'>,
  issues: Pick<LinearIssue, 'labels'>[]
): boolean {
  return (
    securityTitlePattern.test(pullRequest.title) ||
    issues.some((issue) => issue.labels.some((label) => label.toLowerCase() === 'security'))
  );
}

export function conventionalScopes(title: string): string[] {
  const scope = title.trim().match(/^\w+\(([^)]+)\)!?:/)?.[1];
  return scope
    ? scope
        .toLowerCase()
        .split(/[\s,/]+/)
        .filter(Boolean)
    : [];
}

export function packagesForPullRequest<T extends ReleasablePackage>(
  pullRequest: Pick<PullRequest, 'title'>,
  files: string[],
  packages: T[]
): T[] {
  const scopes = conventionalScopes(pullRequest.title);
  const namesPackage = (releasable: ReleasablePackage) =>
    releasable.scopes.some((scope) => scopes.includes(scope));
  return releasablePackages.some(namesPackage)
    ? packages.filter(namesPackage)
    : packagesTouchedBy(files, packages);
}

// A draft has no publish date yet, so its notes carry the day they were written.
export function releaseDate(publishedAt: string | null, now = new Date()): string {
  return (publishedAt ? new Date(publishedAt) : now).toISOString().slice(0, 10);
}

export function composeReleaseNotes(
  targetTag: string,
  date: string,
  sections: Array<{ name: string; markdown: string }>
): string {
  const body = sections
    .map(({ name, markdown }) => `## ${name}\n\n${markdown.trim()}\n`)
    .join('\n');
  return `# Release notes for ${targetTag} - ${date}\n\n${body}`;
}

export async function runReleaseNotesPipeline(
  options: PipelineOptions,
  dependencies: PipelineDependencies
): Promise<PipelineResult> {
  const audit: ReleaseNotesAudit = {
    targetTag: options.targetTag,
    status: 'failed',
    security: [],
    packages: [],
    pullRequests: [],
    issues: [],
  };
  const writeAudit = () =>
    dependencies.writeFile(
      join(options.outputDirectory, 'release-notes-audit.json'),
      `${JSON.stringify(audit, null, 2)}\n`
    );

  const targetRef = options.targetRef ?? options.targetTag;

  try {
    if (!releaseTagPattern.test(options.targetTag)) {
      throw new Error(
        `${options.targetTag} is not a release tag like v0.1.732, v1.0.0rc1 or v1.0.0.dev1.`
      );
    }
    const previousTag =
      options.previousTag ??
      (
        await dependencies.findPreviousRelease({
          tagName: options.targetTag,
          publishedAt: options.targetPublishedAt ?? null,
        })
      ).tagName;
    audit.previousTag = previousTag;
    if (!(await dependencies.isAncestor(previousTag, targetRef))) {
      throw new Error(`${previousTag} is not an ancestor of ${options.targetTag}.`);
    }

    const collected = await collectPullRequests(previousTag, targetRef, dependencies);
    const markdown = await releaseNotes(previousTag, collected);
    audit.status = 'generated';
    await writeAudit();
    await dependencies.writeFile(join(options.outputDirectory, 'release-notes.md'), markdown);
    return { ok: true, audit, markdown };
  } catch (error) {
    audit.failure = error instanceof Error ? error.message : String(error);
    await writeAudit();
    return { ok: false, audit };
  }

  async function releaseNotes(
    previousTag: string,
    collected: CollectedPullRequest[]
  ): Promise<string> {
    const references = collected.map(({ pullRequest, files }) => {
      const internal = isInternalPullRequest(pullRequest) && !isSecurityChange(pullRequest, []);
      return {
        pullRequest,
        internal,
        identifiers: extractCanIdentifiers(pullRequest),
        packages: internal ? [] : packagesForPullRequest(pullRequest, files, releasablePackages),
      };
    });
    const included = references.filter(({ packages }) => packages.length > 0);
    if (included.length === 0) {
      throw new Error(
        `No pull request changed a package between ${previousTag} and ${options.targetTag}.`
      );
    }

    const identifiers = [...new Set(included.flatMap(({ identifiers }) => identifiers))].sort();
    const linearIssues =
      identifiers.length === 0
        ? []
        : deduplicateIssues(await dependencies.queryLinearIssues(identifiers));
    audit.issues = validateLinearIssues(identifiers, linearIssues);
    const issuesOf = (ids: string[]) =>
      linearIssues.filter((issue) => ids.includes(issue.identifier.toUpperCase()));

    const classified = references.map((reference) => ({
      ...reference,
      security:
        reference.packages.length > 0 &&
        isSecurityChange(reference.pullRequest, issuesOf(reference.identifiers)),
    }));
    audit.pullRequests = classified.map(
      ({ pullRequest, internal, identifiers, packages, security }) => ({
        ...auditPullRequest(pullRequest),
        identifiers,
        packages: packages.map((releasable) => releasable.name),
        security,
        source: internal
          ? 'internal'
          : packages.length === 0
            ? 'excluded'
            : identifiers.length === 0
              ? 'fallback'
              : 'linear',
      })
    );
    const securityReferences = classified.filter(({ security }) => security);
    audit.security = securityReferences.map(({ pullRequest }) => pullRequest.number);
    const changed = releasablePackages
      .map((releasable) => ({
        releasable,
        references: classified.filter(
          ({ packages, security }) => !security && packages.includes(releasable)
        ),
      }))
      .filter(({ references }) => references.length > 0);
    audit.packages = changed.map(({ releasable, references }) => ({
      name: releasable.name,
      pullRequests: references.map(({ pullRequest }) => pullRequest.number),
    }));

    const failedIssues = audit.issues.filter((issue) => issue.status !== 'validated');
    if (failedIssues.length > 0) {
      throw new Error(
        `Linear issue validation failed: ${failedIssues.map((issue) => issue.identifier).join(', ')}.`
      );
    }

    // Every security fix is passed with its packages, so the notes can say what each one
    // affects; the package sections only pass the pull requests with no Linear issue.
    const securitySection =
      securityReferences.length === 0
        ? []
        : [
            {
              name: 'Security',
              markdown: await dependencies.generateClaudeNotes(
                { name: 'Security', kind: 'security' },
                issuesOf(securityReferences.flatMap(({ identifiers }) => identifiers)),
                securityReferences.map(({ pullRequest, packages }) => ({
                  title: pullRequest.title,
                  body: pullRequest.body,
                  packages: packages.map((releasable) => releasable.name),
                }))
              ),
            },
          ];
    const packageSections = await Promise.all(
      changed.map(async ({ releasable, references }) => {
        const markdown = await dependencies.generateClaudeNotes(
          { name: releasable.name, kind: 'package' },
          issuesOf(references.flatMap(({ identifiers }) => identifiers)),
          references
            .filter(({ identifiers }) => identifiers.length === 0)
            .map(({ pullRequest }) => ({ title: pullRequest.title, body: pullRequest.body }))
        );
        return { name: releasable.name, markdown };
      })
    );
    return composeReleaseNotes(options.targetTag, releaseDate(options.targetPublishedAt ?? null), [
      ...securitySection,
      ...packageSections,
    ]);
  }
}

type CollectedPullRequest = { pullRequest: PullRequest; files: string[] };

async function collectPullRequests(
  previousTag: string,
  targetTag: string,
  dependencies: PipelineDependencies
): Promise<CollectedPullRequest[]> {
  const commits = await dependencies.listRangeCommits(previousTag, targetTag);
  const pullRequests = deduplicatePullRequests(
    (
      await Promise.all(commits.map((commit) => dependencies.listAssociatedPullRequests(commit)))
    ).flat()
  );
  return Promise.all(
    pullRequests.map(async (pullRequest) => ({
      pullRequest,
      files: await dependencies.listPullRequestFiles(pullRequest.number),
    }))
  );
}

function auditPullRequest(pullRequest: PullRequest) {
  return {
    number: pullRequest.number,
    url: pullRequest.url,
    title: pullRequest.title,
    headRefName: pullRequest.headRefName,
    mergedAt: pullRequest.mergedAt,
    author: pullRequest.author,
    identifiers: extractCanIdentifiers(pullRequest),
  };
}

type GitHubRelease = {
  tag_name: string;
  draft: boolean;
  prerelease: boolean;
  published_at: string | null;
};
type GitHubPullRequest = {
  number: number;
  html_url: string;
  title: string;
  body: string | null;
  merged_at: string | null;
  head: { ref: string };
  user: { login: string } | null;
};

async function command(command: string, args: string[]): Promise<string> {
  const process = Bun.spawn([command, ...args], { stdout: 'pipe', stderr: 'pipe' });
  const [stdout, stderr, exitCode] = await Promise.all([
    new Response(process.stdout).text(),
    new Response(process.stderr).text(),
    process.exited,
  ]);
  if (exitCode !== 0) throw new Error(`${command} ${args.join(' ')} failed: ${stderr.trim()}`);
  return stdout;
}

function parseJsonLines<T>(value: string): T[] {
  return value
    .trim()
    .split('\n')
    .filter(Boolean)
    .map((line) => JSON.parse(line) as T);
}

function releaseFromGitHub(release: GitHubRelease): Release {
  return {
    tagName: release.tag_name,
    draft: release.draft,
    prerelease: release.prerelease,
    publishedAt: release.published_at,
  };
}

function pullRequestFromGitHub(pullRequest: GitHubPullRequest): PullRequest {
  return {
    number: pullRequest.number,
    url: pullRequest.html_url,
    title: pullRequest.title,
    body: pullRequest.body,
    headRefName: pullRequest.head.ref,
    mergedAt: pullRequest.merged_at,
    author: pullRequest.user?.login ?? null,
  };
}

export async function queryLinearIssues(
  identifiers: string[],
  options: { apiKey?: string; fetch?: typeof fetch } = {}
): Promise<LinearIssue[]> {
  const key = options.apiKey ?? process.env.LINEAR_API_KEY;
  if (!key) throw new Error('LINEAR_API_KEY is required.');
  const fetchLinear = options.fetch ?? fetch;
  const issues = await Promise.all(
    identifiers.map(async (identifier) => {
      const response = await fetchLinear('https://api.linear.app/graphql', {
        method: 'POST',
        headers: { Authorization: key, 'Content-Type': 'application/json' },
        body: JSON.stringify({
          query: `query ReleaseNotesIssue($identifier: String!) {
            issue(id: $identifier) {
              identifier title description
              state { name type }
              labels { nodes { name } }
              project { name }
              cycle { name number }
            }
          }`,
          variables: { identifier },
        }),
      });
      const body = (await response.json()) as {
        data?: {
          issue?: Omit<LinearIssue, 'labels'> & { labels: { nodes: Array<{ name: string }> } };
        };
        errors?: Array<{ message: string }>;
      };
      if (!response.ok || body.errors?.length) {
        throw new Error(
          `Linear query failed: ${body.errors?.map((error) => error.message).join('; ') ?? response.statusText}`
        );
      }
      const issue = body.data?.issue;
      return issue ? { ...issue, labels: issue.labels.nodes.map((label) => label.name) } : null;
    })
  );
  return issues.filter((issue): issue is LinearIssue => issue !== null);
}

export function releaseNotesPrompt(
  section: NotesSection,
  issues: LinearIssue[],
  fallbackPullRequests: FallbackPullRequest[]
): string {
  const instructions =
    section.kind === 'security'
      ? `Write concise user-facing Markdown release notes for the Security section of a CanyonOS release from validated Linear issues and the security pull requests, each listed with the packages it changed. Write one bullet per fix and no headings. Start each bullet with the packages it affects, then say what was vulnerable and what the fix does. Name a CVE identifier, package, or component when the source names it. Do not add an introduction, pull requests, implementation details, or a severity, exploitability, or impact the source does not state.`
      : `Write concise user-facing Markdown release notes for the ${section.name} package from validated Linear issues and fallback pull request context. Use only these headings, in this order, and leave out a heading that has no entries: ### New, ### Improved, ### Fixed. Do not add other headings, an introduction, pull requests, or implementation details. Include every change a user of the package would notice, including fixes to reliability, resource use, costs, validation, and dependency requirements. Omit only changes users cannot notice: CI, release process, version bumps, tests, and repository tooling. State only what the source says: do not add platforms, benefits, audiences, or other details it does not state. If nothing is user-facing, reply with exactly: No user-facing changes.`;
  return `${instructions}\n\n${JSON.stringify({ issues, fallbackPullRequests })}`;
}

async function generateClaudeNotes(
  section: NotesSection,
  issues: LinearIssue[],
  fallbackPullRequests: FallbackPullRequest[]
): Promise<string> {
  let markdown: string | null = null;
  const prompt = releaseNotesPrompt(section, issues, fallbackPullRequests);
  for await (const message of query({
    prompt,
    options: {
      tools: [],
      allowedTools: [],
      permissionMode: 'dontAsk',
      maxTurns: 1,
      maxBudgetUsd: 0.5,
      persistSession: false,
      model: 'claude-sonnet-5',
      effort: 'low',
    },
  })) {
    if (message.type === 'result') {
      if (message.subtype !== 'success') {
        throw new Error(`Claude stopped with ${message.subtype}.`);
      }
      markdown = message.result;
    }
  }
  if (markdown === null) throw new Error('Claude did not return release notes.');
  return markdown;
}

async function createDependencies(repository: string): Promise<PipelineDependencies> {
  const releases = async (): Promise<Release[]> =>
    parseJsonLines<GitHubRelease>(
      await command('gh', [
        'api',
        '--paginate',
        `repos/${repository}/releases?per_page=100`,
        '--jq',
        '.[]',
      ])
    ).map(releaseFromGitHub);
  return {
    findPreviousRelease: async (target) => pickPreviousRelease(target, await releases()),
    isAncestor: async (previousTag, targetTag) => {
      const process = Bun.spawn(['git', 'merge-base', '--is-ancestor', previousTag, targetTag]);
      return (await process.exited) === 0;
    },
    listRangeCommits: async (previousTag, targetTag) =>
      (await command('git', ['rev-list', `${previousTag}..${targetTag}`]))
        .trim()
        .split('\n')
        .filter(Boolean),
    listAssociatedPullRequests: async (commit) => {
      const response = await command('gh', [
        'api',
        `repos/${repository}/commits/${commit}/pulls`,
        '-H',
        'Accept: application/vnd.github+json',
      ]);
      return (JSON.parse(response) as GitHubPullRequest[]).map(pullRequestFromGitHub);
    },
    listPullRequestFiles: async (pullRequestNumber) =>
      (
        await command('gh', [
          'api',
          '--paginate',
          `repos/${repository}/pulls/${pullRequestNumber}/files?per_page=100`,
          '--jq',
          '.[].filename',
        ])
      )
        .trim()
        .split('\n')
        .filter(Boolean),
    queryLinearIssues,
    generateClaudeNotes,
    writeFile: async (path, content) => {
      await Bun.write(path, content);
    },
  };
}

if (import.meta.main) {
  const [targetTag, previousTag] = process.argv.slice(2);
  if (!targetTag) {
    throw new Error('Usage: bun run scripts/release-notes.ts <release-tag> [previous-tag]');
  }
  const repository = (
    await command('gh', ['repo', 'view', '--json', 'nameWithOwner', '--jq', '.nameWithOwner'])
  ).trim();
  const result = await runReleaseNotesPipeline(
    {
      targetTag,
      previousTag: previousTag || undefined,
      targetRef: process.env.RELEASE_NOTES_TARGET_REF || undefined,
      targetPublishedAt: process.env.RELEASE_NOTES_TARGET_PUBLISHED_AT || null,
      repository,
      outputDirectory: process.env.RELEASE_NOTES_OUTPUT_DIR ?? process.cwd(),
    },
    await createDependencies(repository)
  );
  if (!result.ok) {
    console.error(`[release-notes] ${result.audit.failure}`);
    process.exitCode = 1;
  }
}
