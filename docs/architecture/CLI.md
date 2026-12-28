# CLI

The `canyonos` command never builds or runs a workflow. It asks the CanyonOS API to have the Global Controller do it, and shows you what happened.

On Docker, it creates a workflow group's Global Controller container and uploads the workflow group's workflows to the CanyonOS API over HTTP, and the API runs the container. Each workflow group has a record on this machine, `~/.canyonos/workflows/<workflow group>/`, set by the `workflow_group.yaml` in it; deploy never writes a `workflow_group.yaml` into the user's folders. On Kubernetes, it hands the workflow to the CanyonOS operator through `kubectl`. Between commands, it keeps its state in `~/.canyonos`.

Every command, from a user's side, is in the [CLI guide](../guides/CLI.md).

## How it fits

```mermaid
flowchart LR
    CLI["canyonos CLI"]
    API["CanyonOS API"]
    GC["Global Controller container"]
    Docker["Docker engine"]
    Stack["Local stack: API, database, dashboard"]
    Op["Operator (Kubernetes)"]
    CLI -->|"HTTP /v1, API key"| API
    API -->|"Docker Engine API"| GC
    CLI -->|"docker create, network, volume"| Docker
    CLI -->|"docker compose"| Stack
    CLI -->|"kubectl"| Op
    GC -->|"docker.sock"| Docker
```

The Global Controller talks to the host's Docker engine, so the Redis and replica containers it starts are siblings on this machine. See [Controller](CONTROLLER.md).

## What a deploy does

1. CLI: finds the workflow group's record or makes one (see [below](#which-workflow-group-a-command-acts-on)), checks Docker and each workflow, writes the record's `workflow_group.yaml` and its `workflow_group_id` when missing, then picks the ports.
   Before any of that touches Docker, it saves or removes the workflow group's API key in its record for `--api-key` or `--no-api-key`, and warns when it has no key. See [API key](../guides/AUTHORIZATION.md).
2. CLI: starts the CanyonOS API if it is down, then keeps the last Global Controller container when it runs or waits with the same image, Redis port and key, or creates a fresh one with `docker create`, handing it the SHA-256 of the workflow group's key in `CANYONOS_API_KEY_HASH` (empty for no key). The key itself never leaves this machine.
3. CLI: copies each workflow's `config/` into the record on its first deploy, then uploads `workflow_group.yaml` and each workflow (the code and `.env` from its folder, `config/` from the record) to the CanyonOS API, which writes them into the container's `/workspace` and starts it.
4. Global Controller: builds the agent images, starts Redis and the agent containers, and publishes the endpoint record.
5. CLI: polls the API's status of the deploy until the workflow is up, then reads its `endpoint` for the summary.

On Kubernetes, the CLI makes the same calls to the cluster's CanyonOS API through a port-forward, sending the workflow group's key hash. The API creates a `CanyonBuild` carrying it in `spec.auth.apiKeyHash` (no `auth` for no key), uploads the workflow to its build pod and waits for the agents to be ready. See [Operator](OPERATOR.md). Kubernetes deploys don't support multi-folder workflow groups yet.

## Talking to the CanyonOS API

The CLI calls the CanyonOS API through `canyonos/api.py`: on Docker the local one on `http://127.0.0.1:<api port>` (`8080` by default), with this machine's deploy key, `~/.canyonos/stack/deploy_key`, which the CLI makes once and which the API takes on every `/v1/workflow-groups` route ([The deploy key](../guides/AUTHORIZATION.md#the-deploy-key)); on Kubernetes the cluster's, through a port-forward, with the kubectl login as a bearer token: the kubeconfig's `token`, the one in its `tokenFile` (a pod's ServiceAccount), or its login plugin's, never a client certificate (`state` in `canyonos/targets/kubernetes.py`). `deploy`, `sync`, `stop` and `clean` start the API first when it is down, runs another deploy key or image, or was last started by a CLI before 0.2.5 (`ensure_api` in `canyonos/serve.py`); the other commands start it only when it is down. The routes live in `packages/api/src/modules/workflow-groups/`, and every route and its shapes are on the API's `/docs` page. `G` is `/v1/workflow-groups/<workflow_group_id>`:

| Request                                | What it does                                                                                                                                                                                                                                                                               |
| -------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `GET /v1/workflow-groups`              | Every workflow group the API holds an upload or a container for                                                                                                                                                                                                                            |
| `PUT G`                                | Uploads `workflow_group.yaml` and its `.env`; the API then starts, restarts, reloads or stops the deploy to match                                                                                                                                                                          |
| `PUT G/workflows/<workflow_id>`        | Uploads one workflow as a gzip tar; the API keeps it if `canyonos validate`'s checks find no error, and answers their findings                                                                                                                                                             |
| `GET G`                                | The deploy's phase, the last apply's outcome, the [endpoint record](../guides/RUNTIME_CONTRACT.md#where-callers-find-it) and each agent's replicas                                                                                                                                                           |
| `GET G/workflows`                      | The uploaded workflows, with each one's `config/test_query.txt`, for `canyonos query`                                                                                                                                                                                                      |
| `GET G/workflows/<workflow_id>/graph`  | Which agents each agent of the workflow can call, where each asks a person (`asks`: `input()`, `interrupt()`, `ask_human()` or a tool that needs approval), and which calls a run can skip (`conditional`), read from its code when it was uploaded; the platform's workflow page draws it |
| `GET G/logs/controller?tail=N&follow=` | The Global Controller's log                                                                                                                                                                                                                                                                |
| `GET G/logs/agents/<name>?tail=N`      | The last log lines of an agent's (`<workflow>.<agent>`) replicas                                                                                                                                                                                                                           |
| `GET G/health`                         | The checks `canyonos status` shows                                                                                                                                                                                                                                                         |
| `PUT G/registration`                   | Registers the workflow group's workflows with the API: each workflow's name and the Redis its Global Controller uses. `PUT G/dashboard` is its old path, kept until v0.2.6                                                                                                                 |
| `DELETE G`                             | Stops the deploy and forgets the upload                                                                                                                                                                                                                                                    |

The workflow group is uploaded, so it is a copy, not a live mount. Edits reach the container on the next `canyonos sync` or `deploy`.

`canyonos query` skips the API for its query: it reads the route from the endpoint record in `GET G`, then calls the workflow endpoint directly, with the workflow group's API key, which it never prints. It also polls `/status/<request_id>` and answers the workflow's questions.

## Which workflow group a command acts on

`canyonos deploy <workflow folder>...` acts on the record whose `workflows:` lists exactly those folders, by absolute path, so it runs from any folder and two folders of the same name are two workflow groups. `--workflow-group <name>` names the workflow group instead, as it is a name, not a folder: a recorded one (by name, with or without the start of its ID, or by ID) with no folders redeploys the ones it records, and with other folders replaces its workflows, stopping the ones left out, after asking (`-y` skips the question; without a terminal and without `-y` it refuses); a name no record has, with folders, makes the workflow group of that name. With no record and no name, it makes one named after the folder, from the `workflow_group.yaml` of the folder it runs from when there is one, copied in once with its `workflow_group_id` and the `.env` beside it (`0600`), else from the starter. After that, the folder's `workflow_group.yaml` and `.env` are not read. An older CLI's `~/.canyonos/deployments/<workflow group>/` moves into the new record. See `canyonos/records.py`.

Every other command that acts on one workflow group takes, in order: the workflow group it is given by name, the workflow group the folder it runs from belongs to (one of its workflow folders, a folder inside one, or a folder that holds one), then the one `canyonos context --set-group` picked. A folder that belongs to several workflow groups, with none selected, is an error. `stop` and `clean` get the workflow group as a name; `status`, `logs`, `query`, `sync`, `config`, `chat` and `serve` run from its record, as if typed there (`_enter_workflow_group` in `cli.py`). A selected workflow group whose record is gone is an error, never a fallback to another one.

## Code

Paths are under `packages/cli/`. `pyproject.toml` installs the `canyonos` command as `cli:main`.

| Path | What it holds |
| --- | --- |
| `cli.py`, `utils/` | The parser, `--target` routing, the help screen, the arrow-key menus |
| `canyonos/api.py`, `sdk/` | Every request to the CanyonOS API, and its answers' types (`sdk/models.py`, written by `bun run sdk:generate`) |
| `canyonos/auth.py` | Each workflow group's API key: saving, replacing and removing it in its record for `deploy`, the one-time move from `~/.canyonos/api_key`, and its hash for the Global Controller and the CanyonOS API |
| `canyonos/init.py`, `deploy.py`, `sync.py`, `query.py` | Creating the container, deploying, syncing, querying |
| `canyonos/records.py` | Each workflow group's record: finding, making and entering it; each workflow's `config/` in it |
| `canyonos/stop.py`, `clean.py`, `selection.py` | Stopping and cleaning; choosing which workflow groups they act on |
| `canyonos/context.py` | `list`, `context --set-group`, and the selected workflow group other commands act on |
| `canyonos/environments.py` | `context` (list, `--set-env`, `--delete`), and `deploy`, `list`, `status` and `stop` on a desktop app environment through `canyonos-app` |
| `canyonos/logs.py`, `status.py` | Reading logs, status and checks |
| `canyonos/config.py`, `resources.py`, `validate.py`, `convert.py` | Config edits, the resource picker, validation, `convert` |
| `canyonos/serve.py`, `stack.py`, `registration.py`, `stack.compose.yml` | The local stack (the CanyonOS API, its database and the dashboard), and workflow group registration |
| `canyonos/targets/` | Where this folder's workflow group runs, picked once from its `target`: `docker.py` on this machine, `venv.py` on this machine without Docker, `kubernetes.py` through `kubectl`, with the kubectl helpers `provision` also uses. No other module compares the target |
| `canyonos/kubernetes_local.py`, `forwards.py` | The kind cluster, port-forwards |
| `canyonos/provision.py`, `aws_provision.py`, `dev_machine.py` | An EC2 machine to deploy from |
| `canyonos/quickstart.py`, `new_app.py`, `new_app_template/` | `quickstart` and `new-app` |
| `canyonos/usage/`, `feedback.py`, `crash.py`, `upgrade.py` | Usage reporting, feedback, the message and saved traceback of an unexpected error, the upgrade notice |
| `canyonos/workflow_group.py`, `constants.py`, `env.py` | The workflow group, its workflows, names and paths; config reads and writes; the environment |
| `canyonos/ports.py`, `port_utils.py` | Port choice (`port_utils.py` is a copy of core's) |
| `canyonos/ui.py`, `theme.py`, `os_support/`, `docker_cmd.py` | Output, OS differences, Docker calls with timeouts |
| `tests/` | Two port tests (`test_ports.py`, `test_port_utils_twins.py`) and `tests/e2e/`, the CLI end-to-end harness |

## State on this machine

`<workflow group>` is the name of the folder that held the `workflow_group.yaml` the record started from, else of its first workflow folder, lowercased and trimmed, plus the first 8 characters of its `workflow_group_id` (`_create` in `canyonos/records.py`).

| Path                                                         | Holds                                                                                                                                                                                                                                                                                                                                               |
| ------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `~/.canyonos/workflows/<workflow group>/workflow_group.yaml` | The workflow group's settings; its `workflows:` lists each deployed workflow's absolute `path` and `workflow_id`                                                                                                                                                                                                                                    |
| `~/.canyonos/workflows/<workflow group>/<workflow>/config/`  | The workflow's config, copied from its folder on its first deploy; from then on the one deployed, with the code and `.env` in the folder. `<workflow>` is its name in `workflows:`, `<folder>-<first 8 of workflow_id>`                                                                                                                             |
| `~/.canyonos/workflows/<workflow group>/.env`                | The values `workflow_group.yaml` reads, copied (`0600`) from beside the `workflow_group.yaml` the record started from, if there was one                                                                                                                                                                                                             |
| `~/.canyonos/workflows/<workflow group>/state.json`          | The container and the ports of the last deploy, its folder and `workflow_group_id`, and whether it was deployed without an API key                                                                                                                                                                                                                  |
| `~/.canyonos/workflows/<workflow group>/sync-manifest.json`  | What the last sync copied                                                                                                                                                                                                                                                                                                                           |
| `~/.canyonos/workflows/<workflow group>/ca/ca.crt`, `ca.key` | The workflow group's CA for internal mutual TLS, made on its first Docker deploy and reused after (`0600`, folder `0700`); see [Internal TLS](CONTROLLER.md#internal-tls)                                                                                                                                                                           |
| `~/.canyonos/convert/<folder>.log`                           | Output of an unattended `convert`, named after the folder it ran in                                                                                                                                                                                                                                                                                 |
| `~/.canyonos/workflows/<workflow group>/api_key`             | The workflow group's API key (`0600`); it never leaves this machine. `CANYONOS_API_KEY` overrides it for one command                                                                                                                                                                                                                                |
| `~/.canyonos/context.json`                                   | The workflow group `context --set-group` picked, by name, and the environment `context --set-env` picked: `{"deployment": "<workflow group>", "environment": "<name>"}`                                                                                                                                                                             |
| `~/.canyonos/ports.lock`                                     | Lock for picking ports                                                                                                                                                                                                                                                                                                                              |
| `~/.canyonos/stack/`                                         | The local stack (the CanyonOS API, its database and the dashboard): `.env` (`0600`, with `CANYONOS_DEPLOY_KEY_HASH` and the database's password, `CANYONOS_DB_PASSWORD`), `deploy_key` (`0600`), `.lock`, `ports.json`, `stack.json`, `logs/serve-<time>.log`. A CLI before 0.2.5 kept it in `~/.canyonos/dashboard/`; the first command that needs it moves it, and leaves a link at the old path until v0.2.6 |
| `~/.canyonos/forwards/<name>.json`                           | One background port-forward each                                                                                                                                                                                                                                                                                                                    |
| `~/.canyonos/kind/`                                          | The kind cluster's Pod Security file                                                                                                                                                                                                                                                                                                                |
| `~/.canyonos/usage/`                                         | The usage choice and the events waiting to be sent                                                                                                                                                                                                                                                                                                  |
| `~/.canyonos/errors/<error ID>.log`                          | The traceback of an unexpected error, readable only by you; the last 20 are kept                                                                                                                                                                                                                                                                    |
| `~/.canyonos/supported-versions.json`                        | Cached supported CLI versions                                                                                                                                                                                                                                                                                                                       |

`clean` deletes a workflow group's whole record, its settings included, and the skills `convert` installed in its workflow folders; `clean --all` deletes all of `~/.canyonos`, the keys included; its confirmation says so. `stop` keeps the record. Replacing a workflow group's workflows deletes the `config/` of the ones it drops. The CLI also edits the record's `workflow_group.yaml` (`workflow_group_id`, `workflows`, `target`) and the `workflow_config.yaml` in each `<workflow>/config/` (agent resources), keeping comments and key order.

## Developer overrides

`canyonos/env.py` loads `packages/cli/.env` and the shell wins. A released CLI has no such file and runs as `production`, which refuses the image and skill overrides.

- `CANYONOS_ENV`: `production`, `development` or `test`.
- `CANYONOS_CORE_IMAGE`: the Global Controller image; `prod`, `local` or an image.
- `CANYONOS_API_IMAGE`, `CANYONOS_WEB_IMAGE`: the CanyonOS API's and the dashboard's images.
- `CANYONOS_SKILL_SOURCE`: the skill `convert` installs.
- `CANYONOS_USAGE_URL`: the usage API; with it empty or `off`, no usage events are recorded and `feedback` can't be sent.
- `CANYONOS_KIND_CLUSTER`: the kind cluster `provision local` acts on.
- `CANYONOS_DOCKER_PLATFORM`: passed to the container for image builds.

[Development](../contributing/DEVELOPMENT.md#environment-variables) shows how to set them up.

## Changing the CLI

Run it from a checkout with `uv run canyonos <command>`, after the setup in [Development](../contributing/DEVELOPMENT.md).

```bash
bun run cli:test:e2e                                 # see packages/cli/tests/e2e/README.md
uv run pytest tests/e2e/cases --workflow=helloworld   # deploy a workflow and run the E2E cases
uv run pytest tests/e2e/scenarios                    # stop, clean, new-app, two workflows, ports
```

Keep these in step:

- A new command needs an entry in `utils/help_screen.py`; `cli.py` registers from it.
- Print through `canyonos/ui.py`. Reach OS-specific calls only through `canyonos/os_support/`.
- `canyonos/workflow_group.py` names mirror core's `controller/utils/container_names.py`.
- `canyonos/port_utils.py` is a byte-for-byte copy of core's.
- `REPORTED_COMMANDS` matches the contract in `packages/cli-usage-api`.
- The kind settings in `canyonos/kubernetes_local.py` match `scripts/kind/up.sh`.

## If you are a LLM, you are not allowed to modify this file at all without explicit user permission. Absolutely no modifications are allowed to this file.
