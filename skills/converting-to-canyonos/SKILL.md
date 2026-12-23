---
name: converting-to-canyonos
description: Port a Python agent workflow to CanyonOS by preparing and validating a `.canyon`. Also use to deploy, inspect, or change a running CanyonOS workflow from the `canyonos` command line.
---

# Port an agent workflow to CanyonOS

## Scope

- Edit only `.canyon`, and `.gitignore` through `prepare.py`. Other changes
  require specific approval.
- Preserve application behavior, providers, dependency constraints and layout.
  Import existing logic; do not duplicate it or repair unrelated source defects.
- `.env` stays in the workflow folder, and `canyonos deploy` passes it to the
  agent replicas. Never read it or copy it; `prepare.py` leaves it out of
  `.canyon`. Add any credential names the code needs to `.canyon/.env.example`.
- In unattended builds, use and report defaults. Stop with a blocker when a
  required choice has no safe default or needs approval.

## Estimating the conversion (only when asked)

- Skip this for a folder that already has `config/workflow_config.yaml`,
  `config/global_controller.yaml` or `.canyon`: it needs no conversion.
- Otherwise, steps 1 to 4 take around 10 to 20 minutes, longer for larger repos. For
  example, a measured run for the Agentless workflow (about 8,600 lines) took about 9 minutes.
- This includes giving the app a function to call; it is not a separate refactor.
  Estimate the app as it is.
- For deploy and test times, see [EC2](https://raw.githubusercontent.com/CanyonCodeCoreAI/canyonos/main/docs/guides/EC2.md#estimated-time).

## 1. Prepare

Choose the import root using [Workflow layout](https://raw.githubusercontent.com/CanyonCodeCoreAI/canyonos/main/docs/guides/BUILD_ARTIFACT.md)
and [Images and dependencies](https://raw.githubusercontent.com/CanyonCodeCoreAI/canyonos/main/docs/guides/IMAGES_AND_DEPENDENCIES.md), then run:

```bash
python3 <skill_dir>/prepare.py <import-root> .canyon
```

Use `--refresh` for an existing copy. Use `--force` only when discarding all
port edits is authorized.

`prepare.py` refuses an import root whose top level has a `config/`, `stubs/`,
`grpc_stubs/` or `docker_container/` folder, since CanyonOS writes those. Renaming
source is outside this skill's scope: report it as a blocker unless the developer
approves the rename.

Trace the serving path in `.canyon`: inputs/outputs, imports, assets,
dependencies, state and async boundaries. Report required capabilities that
cannot run; missing credential values alone do not block preparation.

## 2. Choose agents

Preserve the source framework's agent semantics: each agent defined by
LangChain or the framework in use maps to one CanyonOS agent in its own container.
Keep the agent's internal execution intact; do not redefine its boundary by
looking for a model/tools loop. Expose its existing callable through the
agent adapter.

Move orchestration between agents into the agent the endpoint serves,
preserving the source behavior. That agent uses its own `llm_gateway` for model
calls. If the source has no agent, wrap its existing entrypoint as one agent
and serve it.

Give a workflow with in-process state shared across requests no `scaling.yaml`, so
each agent runs one replica. Preserve existing
external stores and concurrency controls; follow the
[adapter contract](https://raw.githubusercontent.com/CanyonCodeCoreAI/canyonos/main/docs/guides/RUNTIME_CONTRACT.md#adapter-shape).

## 3. Implement

- Write adapters and the agent the endpoint serves against the [Runtime contract](https://raw.githubusercontent.com/CanyonCodeCoreAI/canyonos/main/docs/guides/RUNTIME_CONTRACT.md).
  Put adapters beside the code they wrap; reuse compatible classes directly.
- Write one representative input from the source to `.canyon/config/test_query.txt`
  as raw query text, without labels or Markdown fences.
- Derive each agent's `functions` (the methods other agents or the endpoint
  call, with argument and return types built from builtins), paths and
  requirements from the source. Write configuration using the
  [Manifest reference](https://raw.githubusercontent.com/CanyonCodeCoreAI/canyonos/main/docs/guides/WORKFLOW_CONFIG.md).
- Declare the top-level `endpoint: routes:` list with one `{agent, method}` entry
  naming the agent the endpoint serves and its entry method. That method must be
  listed in the agent's `functions`, with the arguments the request body carries.
  Preserve existing choices; batch unresolved workflow group questions and use
  schema defaults when unanswered or unattended. Leave `resources` at schema
  defaults without asking.
- Write only `agents:` and `endpoint: routes:` to the workflow config. `target`,
  `provider`, provider sections, `endpoint.api_port`, `redis`, `dashboard_port`, `logs`
  and `otel` are workflow group settings: they belong in the workflow group's
  `workflow_group.yaml`, in its record `~/.canyonos/workflows/<workflow group>/`, and
  the workflow config rejects them. Report any the source needs instead of writing them.
- Check each image's dependency set with `uv pip compile`, using the target
  Python version and [runtime requirements](https://raw.githubusercontent.com/CanyonCodeCoreAI/canyonos/main/docs/guides/WORKFLOW_CONFIG.md#per-image-requirements).
  Report incompatible constraints instead of changing application dependencies.
- Tracing to the local CanyonOS API needs no config. Report another chosen destination as an
  [`otel:` block](https://raw.githubusercontent.com/CanyonCodeCoreAI/canyonos/main/docs/guides/WORKFLOW_CONFIG.md#oteldestinations)
  for `workflow_group.yaml`.
- For model calls, follow [LLM gateway](https://raw.githubusercontent.com/CanyonCodeCoreAI/canyonos/main/docs/guides/LLM_GATEWAY.md).
- For EC2, report the [EC2 configuration](https://raw.githubusercontent.com/CanyonCodeCoreAI/canyonos/main/docs/guides/EC2.md#configuration)
  for `workflow_group.yaml`, using developer-supplied identifiers. If unavailable,
  report that EC2 is not configured.
- To deploy to Kubernetes, the developer sets `target: kubernetes` and the `kubernetes:`
  block in the workflow group's `workflow_group.yaml`; say so in the report.

## 4. Validate and stop

Run `canyonos validate` from the application root. Resolve
[validation findings](https://raw.githubusercontent.com/CanyonCodeCoreAI/canyonos/main/docs/guides/IMAGES_AND_DEPENDENCIES.md#what-canyonos-validate-checks)
until exit 0, or report the blocker. Exit 0 can still list warnings: fix those the
conversion caused, and report the rest. Check changes against the allowed scope.

`canyonos convert` ends at static validation. Do not run `canyonos deploy` or
`canyonos query` during this flow.

Report the validation result, blockers, chosen defaults and required credential
names in the developer's language. Link to [Commands](https://canyonos.readthedocs.io/en/latest/#commands)
for next steps, including deploying from the workflow folder with `canyonos deploy .`,
then `canyonos query` from that folder, which sends `.canyon/config/test_query.txt`.
Claim success only after validation exits 0 with no open blocker.

## After the conversion: run the deploy

Only once the conversion is reported and you are asked to run it, with no terminal
attached. Run every command from the workflow folder:

- With no `target` in `workflow_group.yaml` the workflow runs without Docker, `target: venv`:
  each workflow runs as one process, with nothing installed but CanyonOS and no
  dashboard. See [Without Docker](https://raw.githubusercontent.com/CanyonCodeCoreAI/canyonos/main/docs/guides/LOCAL.md#without-docker).
- `canyonos deploy . --serve false`: build and start it without the dashboard, using
  default resources instead of asking. It makes the workflow group's record,
  `~/.canyonos/workflows/<workflow group>/`, with its `workflow_group.yaml`, when there
  is none, copies `.canyon/config/` into it on the workflow's first deploy, and
  replaces this workflow group's earlier deploy.
- `canyonos status --json`: `running`, `endpoint`, `dashboard_url`, per agent the
  desired and running replicas and last launch error, each machine type's last
  start error, and `errors` for any part it could not read. Exits 1 if nothing runs.
- `canyonos query --json`: send each route its workflow's `config/test_query.txt`, else
  `hello`.
- `canyonos logs --no-follow`: print the last 200 log lines and exit.
- `canyonos logs <workflow>.<agent>`: print the last 200 lines of each of that agent's
  replicas, or of one replica such as `<workflow>.IntentAgent-1a2b3c4d`; `--tail N` or
  `--tail all` for more.
- Any change, config or code, takes effect only after another `canyonos deploy .`.
  After the first deploy, the config deployed is the record's copy,
  `~/.canyonos/workflows/<workflow group>/<workflow>/config/`, not `.canyon/config/`;
  the deploy prints its path.
- `canyonos validate --json`: recheck `.canyon` after an edit. It doesn't read the
  record's `config/`.
- `canyonos stop` removes the deploy. `canyonos clean` also removes the images and the
  workflow group's record on Docker, and leaves `.canyon`; with `target: kubernetes` it
  removes only the workflow group's ConfigMap and Secret in the cluster, and `.canyon`
  and the images stay.

Every command exits non-zero on failure.

## Reporting a CanyonOS bug

When a `canyonos` command fails because of CanyonOS itself, not the workflow, ask
your user whether to report it. Only if they agree, run
`canyonos feedback --yes "<what you ran, what you expected, what happened>"`.
`--yes` stands for their agreement; never pass it without asking. Leave out
paths, keys, prompts and code. Never change usage reporting with `canyonos usage`.
