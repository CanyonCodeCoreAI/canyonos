# Local workflow group

A local deploy with `target: docker` in `workflow_group.yaml` runs the whole workflow as
Docker containers on the machine that runs `canyonos deploy`. Without a `target`, it runs
[without Docker](#without-docker). This page covers what a deploy starts, the ports it
opens, and how to check, change and stop it.

You need CanyonOS [installed](../INSTALLATION.md) and Docker; `canyonos deploy`
starts it when it isn't running. No Docker? [Without Docker](#without-docker) runs the same workflow with
nothing but CanyonOS installed.

## Deploy

From the workflow folder (for a converted workflow, the folder that holds `.canyon`), or
from any folder with its path:

```bash
canyonos deploy . --api-key <your api key>
```

The first deploy makes the workflow group's record, `~/.canyonos/workflows/<workflow
group>/`, with its `workflow_group.yaml`, starting from the one in the folder it runs
from when there is one, and a copy of each workflow's `config/`. Run the other commands, a redeploy included, from the workflow
folder: `canyonos deploy .`. From any folder, `canyonos deploy --workflow-group
<workflow group>` redeploys it.

`--api-key` sets the key every request to this workflow group on the CanyonOS API must
carry. The CLI saves it in the workflow group's record and later
deploys of it reuse it, so pass it once.
Without a key, the deploy warns and anyone who reaches the API can call it. See
[API key](AUTHORIZATION.md).

The deploy then goes through four steps:

1. It checks each workflow: it warns about keys in `.env.example` that `.env` leaves
   missing or empty, and stops on any error `canyonos validate` finds, printing its warnings.
2. It shows each agent's CPU, memory, GPU and replicas. Choose **1. Deploy**, or
   **2. Configure an agent** to change them first.
3. It starts the CanyonOS API and its database if they aren't running yet, builds an
   image per agent, and starts the Global Controller, Redis, the agents' replicas, the
   endpoint and, if it isn't running yet, the [dashboard](DASHBOARD.md).
   With `deploy_mode: toy`, each workflow's agents run in one replica with no image
   build, and the dashboard doesn't start: run `canyonos serve` for it.
4. At **Deploy is live** it prints the dashboard address, `curl` commands to send a
   request, answer its questions and get its result, with the `<your api key>`
   placeholder where the key goes. [Endpoint](RUNTIME_CONTRACT.md#endpoint) covers the
   requests it takes.

| If                                                  | What happens                                                                                                 |
| --------------------------------------------------- | ------------------------------------------------------------------------------------------------------------ |
| You run `canyonos deploy` again                     | It replaces this workflow group's previous deploy                                                                |
| The deploy fails before the workflow is up          | It removes what it started                                                                                   |
| You press Ctrl+C before the Global Controller is up | The same: it removes what it started                                                                         |
| You press Ctrl+C after that                         | It only stops watching. The deploy carries on; `canyonos logs` follows it again and `canyonos stop` stops it |

## Ports

| What         | Port   | When it's taken                                                  |
| ------------ | ------ | ---------------------------------------------------------------- |
| CanyonOS API | `8080` | The next free port                                               |
| Dashboard    | `8081` | The next free port                                               |
| Redis        | `6379` | The next free port, on `127.0.0.1` only                          |
| Agents       | none   | The Global Controller reaches them over a private Docker network |

One CanyonOS API serves every workflow group on the machine: requests to each workflow,
their results, and every read and change of a workflow, from the dashboard or a script.
The CLI runs every workflow group through it.

A port you set in `workflow_group.yaml` is never moved: if it's taken, the deploy stops,
or for `dashboard_port`, only the dashboard doesn't start. The deploy says when a port
moved, and a redeploy tries the last deploy's ports first.
[Ports a deploy opens](WORKFLOW_CONFIG.md#ports-a-deploy-opens) lists every port and the
setting that fixes it.

The API runs in the container `canyonos-api`, its database in `canyonos-db`, with its
data in the Docker volume `canyonos-db-data`, and the dashboard in `canyonos-dashboard`,
all in the Compose project `canyonos-stack`. The CLI keeps their settings, logs, the
database's password and this machine's deploy key in `~/.canyonos/stack/`. It makes the
password once, at random, so only the CanyonOS API and the Global Controllers can log in.

A CLI before 0.2.5 named them `canyonos-dashboard-*`, in the project
`canyonos-dashboard`, and kept that folder in `~/.canyonos/dashboard/`. The first command
that needs the folder moves it, and leaves a link at the old path until v0.2.6. The first
command that starts the CanyonOS API, such as `canyonos serve` or `deploy`, stops the
old project, copies its database into `canyonos-db-data` when CanyonOS runs its own
database and that volume is empty, and removes the old containers. The old database's
volume stays until `canyonos clean --all`. Until v0.2.6, `canyonos stop` and `clean`
also act on a leftover old project.

Before 0.2.5 the database had the same password on every machine. The first start of the
CanyonOS API after the upgrade gives it one of this machine's and keeps its data.
Workflow groups deployed before the upgrade keep answering at first, but their new spans,
logs and metrics don't reach the database. Finished requests then stay in their Redis,
and once it is [nearly full](../architecture/CONTROLLER.md#redis-memory) the CanyonOS API
refuses their new calls. Deploy them again soon, which also moves them to the new names.
`canyonos serve`, `deploy`, `sync`, `stop` and `clean` name those still running, as does a
command like `status` or `query` when it starts the CanyonOS API.

## Run several workflows

`canyonos deploy a b` runs both workflow folders in one workflow group, with one Global
Controller, Redis and endpoint, and the API serves each route at
`POST /<workflow_id>`. Each workflow group deploys on its own, so several can run at
once and share one CanyonOS API and one dashboard.
Their containers and images are named `canyonos-<folder>-<id>-...`, such as
`canyonos-a-1a2b3c4d-global-controller`, where `<folder>` is the folder that held the
`workflow_group.yaml` the workflow group started from, else its first workflow folder,
and `<id>` is the start of its `workflow_group_id`.

## Check it

```bash
canyonos status          # is it running and healthy, and where to send requests
canyonos logs            # follow the Global Controller's logs
canyonos logs <agent>    # the last lines of one agent's replicas, also those that stopped
```

The [dashboard](DASHBOARD.md) shows each request, its traces, logs, errors and cost.

**Estimated time:** one command. A small workflow is live in under a minute once the
CanyonOS images are on the machine. The first deploy on a machine takes longer while
Docker downloads them, and so do agents with large `requirements`.

## Change it

The deploy runs from a copy of the workflow, so an edit changes nothing until you apply
it: `canyonos sync .` from the workflow folder for files in the record's `config/`
(the folder's is no longer read), `canyonos deploy` for code and `.env`. See [Apply a change](CONFIGURE.md#apply-a-change).

## Rotate the Redis passwords

To give each of the workflow group's Redis users a new password, without restarting
Redis:

```bash
canyonos config rotate-redis-password
```

It waits until the old passwords stop working. See
[Redis users and passwords](../architecture/CONTROLLER.md#redis-users-and-passwords).

## Stop

```bash
canyonos stop     # remove this workflow group's containers, keep its images for a quick redeploy
canyonos clean    # stop, then remove the agent images and the workflow group's record
```

With more than one workflow group, each lists them for you to pick, or takes a name:
`canyonos stop my-workflow-1a2b3c4d` works from any folder. The CanyonOS API, its database and
the dashboard stop with the last running workflow group, and the database keeps its
history. Neither command touches the `.env` in
a workflow folder.
[Stop and clean up](CLI.md#stop-and-clean-up) has what each command removes, and
`--all` for every workflow group on the machine.

If something goes wrong, see [Troubleshooting](TROUBLESHOOTING.md).

## Without Docker

The quickest way to run a workflow on your machine, and the default: leave `target` unset
or put `target: venv` in its `workflow_group.yaml`, then `canyonos deploy .` as above. It
needs nothing installed but CanyonOS: no Docker, Postgres or Redis. It runs on macOS and
Linux; on Windows, set `target: docker`.

```yaml
target: venv
```

What differs from a Docker deploy:

- Each workflow runs as one process holding all its agents, as with `deploy_mode: toy`.
  No images are built, and the deploy doesn't show the resources screen.
- `provider` stays `local`, and there's one process per workflow, so `scaling.yaml`
  does nothing.
- There's no web dashboard. The CanyonOS API keeps its records in
  `~/.canyonos/venv/database`, or in the Postgres that `DATABASE_URL` names.
  [`otel:` destinations](WORKFLOW_CONFIG.md#oteldestinations) still get every trace and
  log.
- The first deploy on a machine downloads Redis, the CanyonOS API and the Python
  packages each workflow needs, once.

`canyonos status`, `query`, `logs` and `stop` work as on Docker. `canyonos stop` leaves
the CanyonOS API running; `canyonos stop --all` stops it too.

**Estimated time:** a small workflow is live in about 20 seconds. The first deploy on a
machine also waits for its downloads.

## Where a workflow deploys

Two settings in the workflow group's `workflow_group.yaml`, in its record
`~/.canyonos/workflows/<workflow group>/`, decide where a workflow runs:

- `target` picks what runs it: `docker`, CanyonOS on the machine that runs
  `canyonos deploy`, `venv`, the same machine without Docker (the default with `provider: local`), or
  `kubernetes`, the CanyonOS operator on a cluster.
- `provider` picks where the agents run, and only applies to the `docker` target:
  `local` (the default), or EC2 with `ec2-pool` or `ec2-assign`.

| Deploy to                   | `target`     | `provider`                 | Set it with                       |
| --------------------------- | ------------ | -------------------------- | --------------------------------- |
| Locally, with Docker        | `docker`     | `local`                    | `target` in `workflow_group.yaml` |
| [Locally, without Docker](#without-docker) | `venv` | `local`             | Nothing; it's the default             |
| [EC2](EC2.md)               | `docker`     | `ec2-pool` or `ec2-assign` | `provider` in `workflow_group.yaml`   |
| [Kubernetes](KUBERNETES.md) | `kubernetes` | not used                   | `target` in `workflow_group.yaml`     |

Kubernetes deploys don't support multi-folder workflow groups yet.
