# Review brief template

Hand this to the judge session of a new worktree (one worktree per PR). Fill
every `<...>`; delete nothing. The brief is the only context that session has.

```markdown
# Review brief: PR #<n> "<title>"

<PR URL> (author <login>, branch `<head>`, base `main`, <files> files, +<add> -<del>, draft: <yes/no>, mergeable: <MERGEABLE/CONFLICTING>).

## Your role

You (<judge model>) are the judge. <Owner> merges every PR on GitHub and
decides what gets fixed, what becomes a follow-up and when the PR is ready.
Every piece of research, code reading, test run, deploy, docs audit and fix
is done by subagents on <worker model>; you read their reports, cross-check
them, send them back when evidence is missing, and write the verdict. Give
each agent a narrow brief: goal, files, what is already ruled out, the
evidence to return (command + output). Ask for evidence for and against.

Report in <owner's language>, in parts, plain wording, every claim backed by
something that ran. Wait for the owner between parts. Answer only what is
asked.

## Standing rules

- Never merge or push to `main`; never run `gh pr merge`.
- No `.md` commits unless asked. `docs/architecture/CLI.md` is never edited
  by an agent.
- Commits: one line, at most 100 chars, no AI mention, one per logical
  change; list id + message afterwards.
- Never edit `uv.lock`/`bun.lock` by hand; never commit generated output.
- Work only in this worktree; never enter the owner's main checkout.
- No Linear issue without the owner's explicit green light.
- One deploy per machine: `bash <lock script> acquire <tag>` / `release`.
  Containers of other workflow groups/sessions (`canyonos-<workflow group>-*`) are not
  yours. Deploy copies of examples from your own scratch folder with free
  ports (<api>/<dashboard>/<redis>).
- PR comments: inline, plain, command + output; reply to bot threads only to
  discard them. Push to the PR branch only after the owner says "fix".
- Unit tests prove only that lines do not throw. New coverage goes to
  a case under `tests/e2e/cases` or `tests/e2e/scenarios` (a
  `break_manifest.py` mode for a `validate` rule) or `packages/cli/tests/e2e`.

## Getting the branch

`git fetch origin && git checkout <head>`, then `uv sync && bun install`.
`main` moved since the PR was branched: <list the merged PRs that overlap>.
First task: merge `origin/main` locally, resolve faithfully to both sides,
report each conflicting hunk. Review what would actually land.

## Process

1. Part 1: what the PR does, its stated goal, the contract it breaks or
   changes (<manifest keys, containers, CLI commands, docs, skill>), the
   conflict situation, whether CI has run on the PR merged with current
   `main` (if not, ask to push the merge so CI runs during the review), and
   the test plan. Wait for the owner's OK.
2. Tests on real infra: CI's "E2E", "API E2E" (both on a pull request only when the
   `e2e` label is added) and "CI" runs are the evidence when they ran on the current merge with no conflicts; run locally only
   what they miss, or all of this when they are stale or absent. Build
   `canyonos-core:<tag>` from the merged branch,
   run the real CLI against it on copies of `examples/helloworld` (no LLM)
   and `examples/portfolio` (Bedrock keys; CI "E2E" runs it). Add
   `bun run api:test:e2e` (on its own Redis) when `packages/api` changes.
   Only `deploy` needs the lock: run `api:test:e2e`, `bun run check` and
   `bun run test` while the image builds.
3. Architecture judgment when the PR moves ownership or contracts:
   <the questions this PR must answer>.
4. Docs and skill audit by a separate agent: nothing under `docs/`,
   `README.md`, `examples/*/README.md`, `skills/*/SKILL.md`,
   `.agents/skills/**` may contradict the change.
5. CI green, already running since the push. Local `bun run check` and
   `bun run test` only alongside step 2's local runs.
6. Verdict: one list ordered by severity with evidence, then architecture,
   docs, nits, follow-up candidates. No fixes until the owner says "fix".
```
