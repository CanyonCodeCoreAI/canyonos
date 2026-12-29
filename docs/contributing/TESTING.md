# Testing

The checks and tests a pull request must pass, and how to run them from a checkout. Set
up the checkout first with [Development](DEVELOPMENT.md#set-up-your-environment).

## Checks

From the workspace root:

```bash
bun run check    # lint, type check, format check and license headers
bun run format   # fix what Ruff and Prettier can
```

| Files             | Tool                                                    | Rules                                                                           |
| ----------------- | ------------------------------------------------------- | ------------------------------------------------------------------------------- |
| Python            | Ruff (`pyproject.toml`)                                 | `ruff format`, with lines of 88 characters; lint rules `E4`, `E7`, `E9` and `F` |
| Python, Core, CLI | ty (`pyproject.toml`)                                   | Type checks for its `python-version`; its `exclude` lists the files it skips    |
| TypeScript        | Prettier (`.prettierrc.mjs`), oxlint (`.oxlintrc.json`) | Lines of 100 characters, single quotes, sorted imports; lint warnings fail      |
| Root `*.md` files | Prettier (`.prettierrc.mjs`)                            | Prettier's Markdown layout, such as aligned tables and `-` bullets              |
| Go                | `go fmt`, `go vet`, golangci-lint                       | Run by `make fmt vet lint` in `packages/operator`                               |
| Every source file | `reuse lint`                                            | The SPDX header; see [Style](STYLE.md#license-header)                           |

`bun run check` runs all of them but the Go checks; see [Operator](#operator).
`.editorconfig` sets UTF-8, LF line endings, a final newline and no trailing spaces for
every file.

## End-to-end tests

Apart from the operator's Go suites, the tests are end to end. Add or update the E2E
test at the boundary a change touches. The API suite needs no env file: its setup sets
test defaults for anything unset. The dashboard suite and `bun run docker:up` need the
local env files first:

```bash
cp .docker/.env.example .docker/.env
cp packages/api/.env.example packages/api/.env
cp packages/api/.env.test.example packages/api/.env.test
cp packages/web/.env.example packages/web/.env
```

| Suite                | Command                                                            | Needs                                                                                                                                                                                                |
| -------------------- | ------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| API end-to-end       | `bun run api:test:e2e`                                             | Postgres (`bun run docker:up`); resets the `canyonos_test` database                                                                                                                                  |
| Dashboard end-to-end | `bun run ui:test:e2e`                                              | Chromium (`bunx playwright install chromium`); starts Postgres, the API and Vite, or reuses running ones                                                                                             |
| CLI end-to-end       | `bun run cli:test:e2e`                                             | Linux or macOS, and a Core image for the deploys on Docker; see `packages/cli/tests/e2e/README.md`                                                                                                   |
| Deploy               | `uv run pytest tests/e2e/cases --workflow=helloworld`              | Docker; builds the images from this checkout, deploys the workflow and runs the E2E cases against it                                                                                                  |
| Deploy scenarios     | `uv run pytest tests/e2e/scenarios`                                | Docker; checks `canyonos validate`, the `new-app` starter, two workflows in a workflow group and two workflow groups on one CanyonOS API, a stopped CanyonOS API database, a rotated API key, questions to a person, `stop` and `clean`, CanyonOS model access through the LLM gateway, which pulls the agent base image and installs `openai` in it, the gateway behind a company proxy, and the governance rules, which need AWS keys |
| EC2 pool             | `tests/e2e/ec2_pool.sh`                                            | AWS access to run machines; manual, no workflow runs it                                                                                                                                              |
| API and web images   | `bun run canyonos:smoke`                                           | The images in `CANYONOS_API_IMAGE` and `CANYONOS_WEB_IMAGE` (default `canyonos-api:smoke`, `canyonos-web:smoke`)                                                                                     |
| CLI usage API        | `bun run cli:usage:test:e2e`, `bun run cli:usage:test:cli-e2e`     | Docker; each starts its own moto server                                                                                                                                                              |
| Copied values        | `bun run copied-values:check`                                      | Nothing; `bun run check` runs it: each value `scripts/copied-values-check.py` pairs across Python, TypeScript, Go, shell, workflow YAML, a Dockerfile and a pyproject.toml must be the same in both files, and no other file may copy a `canyonos_shared` value or function, a module-level function in core, a constant both the CLI and core need, or a number core names |
| Core rules           | `bun run core-rules:check`                                         | Nothing; `bun run check` runs it: every metric core writes is one it stores, a message names the config file a setting is in, nothing outside `reconciler/providers/` depends on one provider, every function is used, every call to a replica has a timeout, no wait uses `time.time()`, no Redis key is typed in two files, only `request_end.py` reads a call's `failed` field by hand or decides that a replica is lost, only `failure_record` writes a failed call's record, only `request_end.may_run_again` decides whether a call runs again, and only `canyonos_shared/workflow_files.py` parses a workflow's files or tests that a path is inside a folder |
| Tests load           | `bun run tests-load:check`                                         | Nothing; `bun run check` runs it: every Python test file must import, and none of them runs |
| Feature map          | `bun run feature-map:check`                                        | Nothing; `bun run check` runs it: every file and function the `verify-design` skill's feature map names must exist |
| Kubernetes names     | `bun run kubernetes-names:check`                                   | Nothing; `bun run check` runs it: Core's `kubernetes/names.py` must name the operator's cases (`internal/builders/testdata/object_names.json`) as it does                                            |
| Kubernetes           | `scripts/kind/e2e.sh`                                              | The kind cluster; see [Kubernetes](#kubernetes)                                                                                                                                                      |
| Operator             | `make manifests generate fmt vet test lint`                        | Go 1.26 or later, or the `golang:1.27.0` container; see [Operator](#operator)                                                                                                                        |

[`tests/e2e/README.md`](https://github.com/CanyonCodeCoreAI/canyonos/blob/main/tests/e2e/README.md)
lists the workflows, their secrets and how to add a case.

### One CLI E2E test on GitHub

To run only some CLI end-to-end tests on GitHub's runners, such as one that failed in
CI, start the `CLI E2E Tests` workflow by hand with a pytest `-k` expression. It skips
the standalone binary job:

```bash
gh workflow run cli-e2e.yml --ref <branch> -f tests=test_https_against_pebble
```

## Kubernetes

```bash
scripts/kind/e2e.sh            # everything
scripts/kind/e2e.sh workflows  # one suite: recovery, api or workflows
```

`e2e.sh` tests the whole path, on the cluster from [Kubernetes on
kind](DEVELOPMENT.md#kubernetes-on-kind). CI runs it (`Kubernetes E2E`) in the merge queue
for changes to Core, the CLI, the API, the operator (the chart included), `scripts/kind` or
`scripts/canyonos-dev.ts`, and on a pull request that changes Kubernetes code when the `e2e`
label is added. It builds the images with
`bun run canyonos:dev --images-only`, installs them (`operator.sh`), and deploys
`examples/helloworld` with the checkout's CLI from the container's venv as a user who
may only edit one namespace. In an interactive dev shell, that CLI is `cli-dev`.
The test checks requests, the dashboard, a Redis password rotation, `stop` and `clean`.
CI runs each suite as its own job.
Everything but the image builds runs in a container on the kind network, so it runs
the same on any OS.

## Operator

Run the operator's envtest suites in `packages/operator`, with Go 1.26 or later, or in
the `golang:1.27.0` container CI uses:

```bash
make manifests generate fmt vet test lint
```

CI (`.github/workflows/operator.yml`) runs the same, and fails when the generated
files (deep-copy code, CRDs and RBAC) were not committed.

## Docs

The docs are built with MkDocs from `docs/`, as configured in `mkdocs.yml`, with the
versions pinned in `docs/requirements.txt`. Read the Docs fails the build on any
warning, so build with `--strict` before a docs change:

```bash
uv run --no-project --with-requirements docs/requirements.txt mkdocs build --strict
uv run --no-project --with-requirements docs/requirements.txt mkdocs serve
```

`mkdocs serve` shows the site on `http://127.0.0.1:8000` and rebuilds it on each save.
For how to write them, see [Style](STYLE.md#docs).
