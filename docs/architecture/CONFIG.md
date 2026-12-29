# Configuration

How a workflow group's config gets from the files a user edits to the running system, and how
to add a setting. For what each setting means, see
[Workflow config](../guides/WORKFLOW_CONFIG.md).

CLI paths below are under `packages/cli/canyonos/`, and Core paths under
`packages/core/canyonos_core/`.

| Stage                                       | Code                                                                       |
| ------------------------------------------- | -------------------------------------------------------------------------- |
| [Where the files are](#where-the-files-are) | CLI `constants.py`, `sync.py`                                              |
| [Loading](#loading)                         | Core `schema/manifest.py`, `canyonos_shared/config_env.py`                 |
| [Validation](#validation)                   | Core `schema/`                                                             |
| [Applying it](#applying-it)                 | Core `controller/controller_context.py`, `controller/global_controller.py` |
| [Reloading](#reloading)                     | CLI `sync.py`, API `workflow-groups.apply.ts`, Core `controller_status.py` |

## Where the files are

The CLI reads `workflow_group.yaml` in the workflow group's record,
`~/.canyonos/workflows/<workflow group>/`, which every command runs from
(`workflow_group_config_path` in `constants.py`, `records.py`), and each workflow's
`config/` in the record, `~/.canyonos/workflows/<workflow group>/<workflow>/config/`
(`workflow_config_dir` in `records.py`). A workflow's first deploy copies that
`config/` from its folder: from its `.canyon/` when it has one, else from the folder
itself (`workflow_folder`), again on each deploy until one goes through. Then
`mark_deployed` keeps a fingerprint of the folder's `config/` in the record
(`deployed-from.sha256`), and the folder's `config/` is not read, only compared:
`deploy` and `sync` warn when it changed since. Likewise, a
`workflow_group.yaml` in the folder `canyonos deploy` runs from is copied into a new
record once, and not read after; see
[CLI](CLI.md#which-workflow-group-a-command-acts-on). `canyonos validate` and
`canyonos convert` still work on the folder's `config/`.

On Docker, `canyonos deploy` uploads `workflow_group.yaml` and the `.env` beside it to the
Global Controller container's `/workspace` (`PUT /v1/workflow-groups/<workflow_group_id>`), and each workflow, the
code and `.env` from its folder and `config/` from the record, to `/workspace/<workflow>/`
as a gzip tar (`PUT /v1/workflow-groups/<workflow_group_id>/workflows/<workflow_id>`:
`run_sync` in `sync.py`). The CanyonOS API writes each into the container's workspace
volume with a job container (`write_group_files` and `put_workflow` in
`workspace_jobs.py`); see [Global Controller](CONTROLLER.md#global-controller). The
container reads only that copy, so a host-side edit reaches it only through
`canyonos sync`, `canyonos config` or the next deploy.

On Kubernetes, `canyonos deploy` uploads the workflow to the cluster instead. The
in-cluster build renders the config folder as a ConfigMap, plus a CanyonProject and one
CanyonAgent per agent (`kubernetes/manifests.py`). See
[Operator](OPERATOR.md). Kubernetes deploys don't support multi-folder workflow groups yet.

## Loading

Every reader goes through `load_workflow_group_config` in `schema/manifest.py`:

1. Parse `workflow_group.yaml` and each workflow's `config/workflow_config.yaml`.
2. Replace every `${VAR}` with the variable's text, from the process environment, else
   from the `.env` beside the file: the record's for `workflow_group.yaml`, the
   workflow's for its config. Unset references stay as written.
3. Name each agent `<workflow>.<agent>`, start it at its workflow's `min_replicas` from
   `scaling.yaml` (1 without a policy), give each route its workflow, and put every
   workflow's agents and routes in one config.

Expansion is textual, so a reference always yields a string. That is why the schema
allows `${VAR}` only in string fields.

## Validation

`schema/` checks a workflow group before any stub is generated. `check_workflow_group` in
`schema/__init__.py` returns the parsed manifest and every violation of every file, and
never raises. It runs in two places:

- the in-container deploy, before anything is built (`_validate_or_exit` in `cli.py`);
- a reload, before anything changes (`check` in `controller_status.py`, which the
  CanyonOS API runs in the container, then `reload_config`).

`check_workflow` checks one workflow's files the same way. `canyonos validate` (Core
`validate.py`) runs it and adds the checks the schema cannot make, those of each agent's
packages in `package_checks.py`. The in-cluster build
on Kubernetes checks its config with `_validate_or_exit` (`kubernetes/commands.py`).

| Module                 | What it holds                                                                    |
| ---------------------- | -------------------------------------------------------------------------------- |
| `manifest.py`          | The schema of both files, `load_workflow` and `load_workflow_group`              |
| `functions.py`         | An agent's `functions`                                                           |
| `kubernetes_block.py`  | The `kubernetes:` section, read only by a Kubernetes deploy                      |
| `otel_destinations.py` | `otel.destinations`, shared with the OTel Collector's config                     |
| `_checks.py`           | The field readers every module uses, including the `${VAR}` rule                 |
| `yaml_lines.py`        | A YAML loader that keeps line numbers, so each violation names its line          |
| `errors.py`            | `SchemaViolation` and `SchemaError`; each violation renders as one line          |
| `__init__.py`          | `check_workflow` and `check_workflow_group`, which also check every `entrypoint` |

`load_workflow_group` parses `workflow_group.yaml` and every workflow's config into frozen
dataclasses (`Manifest`, `AgentSpec`, `Resources`, `RedisSpec`, `OtelSpec`,
`EndpointSpec`, `RouteSpec`, `WebhookSpec`) and collects every violation before raising
one `SchemaError`. Function names become Python source in the stub, so argument types are
limited to builtins.

The allowed keys are declared once, at the top of `manifest.py`: a workflow's top-level
keys in `_WORKFLOW_KEYS`, `workflow_group.yaml`'s in `_WORKFLOW_GROUP_KEYS`, and entry keys
in `_AGENT_KEYS`. Anything else is rejected, and a workflow group key in a
workflow's config is refused with a message that sends it to `workflow_group.yaml`. A key
that no longer does anything goes in `_RETIRED_KEYS`, with the message to show. A
provider's own section (`ec2-pool:`, `ec2-assign:`) is declared in its schema module
instead; see `packages/core/canyonos_core/reconciler/providers/README.md`.

Cross-field rules live in `_agent`, `_agents`, `_routes`, `_webhooks`, `_router` and
`_check_provider_sections`:

- Two agent names that Docker writes the same way collide, since image and container
  names are lowercased and the `.` of `<workflow>.<agent>` is written `--`.
- A workflow's `endpoint.routes` holds exactly one route, which names an agent in that
  workflow and one of its `functions`.
- Each of its `endpoint.webhooks` names a known provider and a function that takes only
  `event`, and has a secret: its `secret`, or `<PROVIDER>_WEBHOOK_SECRET` in the `.env`.
  An upload to a Kubernetes workflow group whose keys are in `kubernetes.env_secret`
  skips the secret check, since it can't read that Secret.
- `router.url` is set, and each of `router.picks` is `provider` or `model`.
- The section of the workflow group's `provider` must set its required keys:
  `machine_type` for both EC2 providers. In `ec2-pool:` it maps each machine type to a
  count; in `ec2-assign:` it maps each agent to a machine type.

## Applying it

`ControllerContext._load_config` (`controller/controller_context.py`) fails when
`workflow_group.yaml` has no `workflow_group_id`. `canyonos deploy` adds one on the first
deploy, so it stays the same across reloads and redeploys.
`GlobalController._apply_config` then publishes the config to Redis:

| What                                                                         | Redis key                            | Written by                   |
| ---------------------------------------------------------------------------- | ------------------------------------ | ---------------------------- |
| Each agent's spec, and the list of agents                                    | `agent:{name}:spec`, `agents:active` | `write_config_specs`         |
| Desired replicas                                                             | `agent:{name}:desired_replicas`      | `_apply_configured_replicas` |
| Policy rules, most specific first, on every machine's Redis                  | `policy:rules`                       | `_write_policies`            |
| Every other YAML file in each workflow's `config/`, on every machine's Redis  | `<file>:config`, `prompts:yaml`      | `_write_policies`            |
| Each workflow's `router:`, with the workflow group's id, on every machine's Redis | `router:urls`                     | `_write_policies`            |
| Each workflow's `max_cost_per_request` and `on_max_cost` from `llms.yaml`, where none was set through the API | `budget:max_cost_per_request`, `budget:on_max_cost` | `_write_policies` |
| Each workflow's request limits from the `limits:` of `policy.yaml`, on every machine's Redis | `limits:max_input_bytes`, `limits:max_running_seconds`, `limits:max_waiting_seconds`, `limits:max_question_seconds`, `limits:max_reruns` | `_write_policies` |
| Governance rules from `governance.yaml`, for agents none was set for through the API | `governance:config`                  | `_seed_governance`           |
| The workflow group's id, and each workflow's name by its id                  | `controller:identity`                | `_write_identity`            |
| The routes the CanyonOS API serves, and every webhook with its secret        | `endpoint:address`, `endpoint:webhooks` | `_apply_config`           |

Each governed agent's USD spend since its `spend.since` (`governance:spend`) is not
config: the CanyonOS API writes it, every minute by default. Every key is listed in
[Redis keys](CONTROLLER.md#redis-keys).

The spend itself is kept in the CanyonOS API's database, as the cost of each stored span.
`governance:spend` is a copy, so a Redis that loses it gets it back on the API's next
tick. Until then, a replica or gateway that already read the spend keeps it. What can be
lost with Redis's disk is the cost of calls that finished in the last few seconds,
before the Global Controller's next poll (5 s by default) stored their spans.

On Docker and EC2, the YAML always wins: every load overwrites replica counts changed at
runtime, and the Reconciler converges running replicas onto the new desired counts (see
[Reconciler](RECONCILER.md)). On Kubernetes, the orchestrator leaves the
counts alone: each CanyonAgent already carries its configured count.

## Reloading

On Docker, `canyonos sync` and `canyonos config` apply a change to the running workflow group.
`canyonos config` saves the file, then does what `canyonos sync` does
(`run_sync_and_reload` in `sync.py`):

1. Copy the workflows named, with the record's `config/` for each, and
   `workflow_group.yaml` into the container, as a deploy does.
2. The CanyonOS API (`reload` in `workflow-groups.apply.ts`) sees that only config
   changed. It checks the config against the schema and reports every violation in
   `last_apply`, changing nothing, if it finds one. Otherwise it sends `SIGHUP` to the
   container, whose `run-deploy` passes it on to the Global Controller.
3. `reload_config` checks the config again and parses every config file before writing
   anything. It then republishes the config as at startup, deletes the desired count
   of any agent that was removed and wakes the Reconciler, without restarting the
   agents that remain, except those of a workflow whose `.env` changed.

A reload applies the config only: a sync that changes code restarts the deploy instead. With no workflow group running, both commands say so, and the change applies
on the next deploy. A `SIGHUP` that arrives while the deploy is still starting is
ignored.

On Kubernetes, the Global Controller reloads the same way when the files of its
ConfigMap change, which `canyonos deploy` updates. See
[Config reload](CONTROLLER.md#config-reload).

## Adding a setting

1. Add the key to `_WORKFLOW_GROUP_KEYS` or `_AGENT_KEYS` in `manifest.py`, and a field
   with its default to the matching dataclass. A default the CLI fills in too goes in
   `canyonos_shared/config_defaults.py`.
2. Parse it in `load_workflow_group` or `_agent` with the helpers in `schema/_checks.py`.
3. Read it where it's used, and publish it in `_apply_config` if other processes need
   it. On Kubernetes, the Global Controller reads the same file from the ConfigMap; a
   setting the operator acts on, such as an agent's resources, also goes into the
   CanyonProject or CanyonAgent that `kubernetes/manifests.py` renders.
4. Add an E2E schema check, and document the setting in
   [Workflow config](../guides/WORKFLOW_CONFIG.md).
