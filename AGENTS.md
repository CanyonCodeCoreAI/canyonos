# AGENTS.md

This file provides guidance to AI coding agents when working with code in this repository.

## Repository map

A Bun + Turborepo workspace (TypeScript) and a uv workspace (Python) in one repo.

| Path                     | What it is                                                             | Language                 |
| ------------------------ | ---------------------------------------------------------------------- | ------------------------ |
| `packages/core`          | Runtime: controllers, LLM gateway, policy, telemetry (`canyonos_core`) | Python                   |
| `packages/core/shared`   | Values the CLI, core and agent images share (`canyonos_shared`)        | Python                   |
| `packages/cli`           | The `canyonos` command line                                            | Python                   |
| `packages/api`           | The CanyonOS API: every call, deploy and read goes through it          | TypeScript (Bun)         |
| `packages/web`           | The dashboard: an optional web app on the CanyonOS API                 | TypeScript (React, Vite) |
| `packages/ui`            | Shared React components for `web`                                      | TypeScript (React)       |
| `packages/operator`      | Kubernetes operator that runs workflow groups in a cluster             | Go                       |
| `packages/cli-usage-api` | Receives CLI usage reports and `canyonos feedback`                     | TypeScript (Bun)         |
| `packages/sdk`           | Typed TypeScript client for the `/v1` API, generated from its OpenAPI  | TypeScript               |
| `examples/`              | Sample workflows to deploy with `canyonos deploy`                      | Python                   |
| `tests/`                 | Cross-package E2E tests                                                | Python                   |

How each part works is in [docs/architecture/](docs/architecture/README.md).

## Commands

```bash
uv sync                  # Python workspace (core + cli), editable
bun install              # TypeScript workspace

bun run check            # lint, type check, format check: what CI runs
bun run format           # fix formatting (Ruff, Prettier)

bun run canyonos:dev     # shell with cli-dev and images built from this checkout
uv run canyonos <cmd>    # run the checkout's CLI from anywhere in the workspace

bun run cli:test:e2e     # CLI end-to-end tests (packages/cli/tests/e2e)
bun run api:test:e2e     # API end-to-end tests
bun run ui:test:e2e      # dashboard Playwright tests
uv run pytest tests/e2e/cases --workflow=<name>  # deploy one workflow and run the E2E cases
uv run pytest tests/e2e/scenarios                 # E2E checks that stage their own workflows
```

Run `bun run check` and the E2E suite that covers the change before calling it done.

## Rules

- Do not edit `uv.lock` or `bun.lock` by hand. Change dependencies with `uv add` / `bun add`; CI fails on a stale lockfile.
- Do not commit generated output: `.canyon/`, `stubs/`, `grpc_stubs/`, `build/`, `dist/`, `*.egg-info/`.
- Add or update an E2E test for changed behavior: `packages/cli/tests/e2e/`, `packages/api/src/test/`, `packages/web/src/__tests__/`, or `tests/` for cross-package behavior.
- Keep tool versions pinned exactly (e.g. `ruff==`, `ty==`, SHA-pinned GitHub Actions).
- Keep provider-specific logic (Local, EC2, and any new provider) inside `packages/core/canyonos_core/reconciler/providers/`. Callers go through `providers/__init__.py`, never a provider module or a provider name; see [its README](packages/core/canyonos_core/reconciler/providers/README.md).
- Keep Kubernetes-specific logic in core inside `packages/core/canyonos_core/kubernetes/`. The `kubernetes:` section is parsed with the other config sections in `schema/kubernetes_block.py`. Only three modules outside the package import from it: `controller/orchestrator.py` (`orchestrator_for` picks `KubernetesOrchestrator`), `cli.py` (registers `kubernetes/commands.py`) and `schema/kubernetes_block.py`. See [its `__init__.py`](packages/core/canyonos_core/kubernetes/__init__.py).
- Keep the Global Controller (`controller/global_controller.py`) and the reconciler (`reconciler/`) apart. They run as separate processes and share state only through Redis: the keys in `reconciler/state.py` and each replica's `controller:<address>:status`. The Global Controller reaches replicas only through `gc.orchestrator` and never repeats a check the reconciler makes. When it needs something only the reconciler knows, have the reconciler write it to Redis.
- A `canyonos` command that fails must exit non-zero, so a script or coding agent can tell. Its `run_*` function either returns `False` (or a non-zero code) and `cli.py` passes the result to `sys.exit`, or raises `RuntimeError`, which `cli.py` prints and exits 1. Raise its subclass `CommandError` (`canyonos/errors.py`) for a failure whose message is for the user: its `error_code` and `exit_code` set the `--json` `code` and the exit code, and `canyonos test` reports only a `CommandError` in its `--json` object. Never print an error and then `return` nothing.
- Naming: one word per thing, in code, comments, logs and docs.
  - _machine_: a computer, this one or a cloud VM. Never "instance" or "node".
  - _agent_: one entry under `agents:` in `workflow_config.yaml`. Never "service". Its config is an _agent spec_: `agent_spec` for one, `agent_specs` for the list, `agent_specs_by_name` for the lookup.
  - _replica_: one running copy of an agent; an agent has N. Its ID is `<agent>-<8 hex characters>`, the first 8 of a UID its orchestrator gives it, e.g. `Alpha-1a2b3c4d`. Never "instance".
  - _container_: the Docker container itself (`container_name`, `container_port`, `docker` commands). Redis, the metrics collector and the Global Controller run in containers too, so not every container is a replica.
  - _orchestrator_: what starts, replaces and removes an agent's replicas; on Docker and EC2, CanyonOS's own reconciler; on Kubernetes, the operator and Kubernetes. The Global Controller decides how many replicas each agent should have and asks `gc.orchestrator` (`controller/orchestrator.py`) to run them. Never "replica manager" or "backend", and never call it "replicas", which are the running copies.
  - _workflow_: one folder deployed with `canyonos deploy`, keyed by its `workflow_id`. Never "project" or "folder".
  - _workflow group_: the workflows deployed together, keyed by `workflow_group_id`; `workflow_group` in code. Never "deployment".
  - _CanyonOS API_: the Bun API in `packages/api`, on `8080`, the one HTTP door to CanyonOS; its Postgres is _the database_. _dashboard_: only the optional web app in `packages/web`, one client of the API like any other. Never call the API or the database part of the dashboard.
  - Names that predate this and stay: stored Redis keys such as `agent_instance:*` and `agent:<name>:instances`, AWS API names such as `run_instances` or `InstanceType`, and Kubernetes and operator names such as the `CanyonProject` resource, its `project_id` and `apply-project`.
- Name a variable for what it holds, with its subject: `memory_per_call`, not `per_call`. If the code already has a word for that thing, use it rather than a new one: the cap on one replica's calls is `max_workers`, not `replica_limit`.
- Core modules are also imported as flat modules inside container images. Do not "fix" those fallback imports or the `E402` ignore in `pyproject.toml`.
- Never copy a value between the CLI and core, or into a flat module: put it in `canyonos_shared` (`packages/core/shared`), which the CLI, the core image and every agent image install. It imports only the standard library, so it keeps the CLI's install small. A value that must stay copied, across languages or into a package that ships apart, gets a pair in `scripts/copied-values-check.py`. `bun run check` runs it, and it fails on any other copy: a `canyonos_shared` value or function written again in the CLI or core, a constant both the CLI and core (or a flat module) define, or a `canyonos_shared` value in the TypeScript or Go of the API, dashboard, usage API or operator that no pair covers. Never make it pass by adding a real copy to its `COINCIDENCES` or `NOT_READ`: share the value, or pair it.

## Interfaces

Each interface below has one entry point. Code outside an interface's package calls that entry point, and only the functions on its Protocol. It never imports an implementation directly. `bun run check` enforces this in CI: ruff's `TID251` rule bans importing an implementation from anywhere else, and ty checks every call against the Protocol.

ty checks a call only when it knows the value's type. Give any parameter, return or variable that holds an implementation its Protocol (or `Provider`) as its type, as `machine_provisioner.py` does for providers. ty skips the files under `[tool.ty.src] exclude` in the root `pyproject.toml`: never add one, and fix a listed file's ty errors before it uses an interface.

- Reconciler providers (Local, EC2): `providers.get()`, Protocol `ReconcilerProvider` in `packages/core/canyonos_core/reconciler/providers/__init__.py`. `boto3` and `botocore` are banned too, outside the EC2 provider and the Bedrock code.
- Orchestrators (Docker and EC2, Kubernetes): `gc.orchestrator`, Protocol `Orchestrator` in `packages/core/canyonos_core/controller/orchestrator.py`.
- Runtimes (Docker and EC2, venv): `runtime()`, Protocol `Runtime` in `packages/core/canyonos_core/controller/orchestrator.py`.
- LLM gateway providers (Anthropic, OpenAI, Bedrock): `build_registry()`, base class `Provider` in `packages/core/canyonos_core/llm_gateway/providers/base.py`.
- CLI targets (Docker, Kubernetes): `target()`, Protocol `Target` in `packages/cli/canyonos/targets/__init__.py`.

**These are hard rules. Never work around a failing interface check.** Every bypass makes the next one easier, and the interfaces stop meaning anything. Do not use any of these to make a check pass:

- a new `per-file-ignores` entry, or a removed `banned-api` entry, in a `pyproject.toml`
- `# noqa: TID251`
- `# ty: ignore`, `# type: ignore`, `cast()` or `Any` on an interface call

The only exception is code that truly cannot work any other way. Even then, stop and ask your user before adding the bypass, and say in the PR why the interface could not hold the code.

When a check fails, put the code behind the interface instead:

- A call the Protocol lacks: add the function to the Protocol and to every implementation.
- A step only one implementation needs: keep it with the code that only runs there, never as a do-nothing method on the others. The Docker and EC2 Global Controller's start steps live next to `_cmd_deploy` in `canyonos_core/cli.py`, as Kubernetes' live in `kubernetes/run_gc.py`.
- A helper inside an implementation that other code needs: move it to its own module, as `canyonos/kubectl.py` holds the kubectl helpers.
- A new implementation: add it to the conformance lines under `if TYPE_CHECKING:` beside the Protocol, and to the ruff ban in its package's `pyproject.toml`.
- A new interface: give it all three checks: a Protocol its entry point returns, a conformance line for each implementation, and a ruff ban on importing the implementations from outside their package.

## Reporting CanyonOS bugs

When you hit a bug in CanyonOS itself (the `canyonos` CLI, the runtime, the CanyonOS API or the dashboard), ask your user whether to report it. Only if they agree, run:

```bash
canyonos feedback --yes "<what you ran, what you expected, what happened>"
```

- `--yes` stands for your user's agreement. Never pass it without asking.
- Leave out anything personal or secret: no paths, keys, prompts or code.
- Never change usage reporting (`canyonos contact`); that is your user's choice.

## Further reading

- Style and docstrings: [docs/contributing/STYLE.md](docs/contributing/STYLE.md)
- Local development: [docs/contributing/DEVELOPMENT.md](docs/contributing/DEVELOPMENT.md)
- Checks and tests: [docs/contributing/TESTING.md](docs/contributing/TESTING.md)
- What a workflow needs before converting: [docs/guides/WORKFLOW_REQUIREMENTS.md](docs/guides/WORKFLOW_REQUIREMENTS.md)
- Network limits of the LLM gateway: [docs/guides/LLM_GATEWAY.md](docs/guides/LLM_GATEWAY.md#network-limits)
- All docs: [docs/README.md](docs/README.md)

## Pull requests

Follow [CONTRIBUTING.md](CONTRIBUTING.md) (Conventional Commits, review gates), the
[PR template](.github/pull_request_template.md), and the
[AI policy](CONTRIBUTING.md#ai-policy).

## Skills

- [skills/converting-to-canyonos](skills/converting-to-canyonos/SKILL.md): porting an existing Python agent to CanyonOS.
- [skills/prompt-management](skills/prompt-management/SKILL.md): extracting source prompts into versioned `prompts.yaml`.
- [skills/scaling-agents](skills/scaling-agents/SKILL.md): agent memory, `llms.yaml` model access and caps, and `scaling.yaml` policies.
- Engineering skills are canonical in `.agents/skills/`; `.claude/skills/` contains compatibility symlinks.
  Run `bun run skills:check` for offline validation. Read [evals/README.md](evals/README.md)
  before running the paid model evaluations.
