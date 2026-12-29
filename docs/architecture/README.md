# Architecture

CanyonOS turns workflows of Python agents into containers, or processes without Docker, that call each other, with one HTTP front door and telemetry on every call.

Inside, four jobs keep that running:

1. Builds an image per agent, or without Docker a virtualenv per workflow, for every workflow in a workflow group, from each workflow's workflow config.
2. Keeps the desired number of replicas of each agent running.
3. Carries calls between agents, and model calls, through every replica.
4. Records each request and sends its telemetry to the CanyonOS API's database or any OpenTelemetry receiver.

This page is for contributors. For the user's view, see [How it works](../HOW_IT_WORKS.md).

## How it fits

```mermaid
flowchart LR
    cli["CLI"] -->|"deploy"| gc["Global Controller"]
    gc -->|"desired replicas"| orch["Reconciler or Operator"]
    orch -->|"runs"| rep["Agent replicas"]
    caller(["Caller"]) -->|"HTTP"| api["CanyonOS API"]
    api -->|"gRPC"| rep
    rep -->|"telemetry"| gc
    gc -->|"telemetry"| db[("Database")]
    api --> db
    dash(["Dashboard (optional)"]) -->|"HTTP"| api
```

One workflow group runs one Global Controller for all its workflows. Every part shares state through the workflow group's Redis: the config, the replica records, the routing table and each call's result.

| Component | What it does | Code |
| --- | --- | --- |
| [CLI](CLI.md) | The `canyonos` command, a thin client of the CanyonOS API | `packages/cli/` |
| [CanyonOS API](CONTROLLER.md#request-lifecycle) | Takes each workflow group's uploads and runs them: on Docker it starts, reloads and stops the Global Controller container, or without Docker its process; on Kubernetes it creates the CanyonBuild and reads the CanyonProject. Serves every workflow's calls, status, answers and webhooks, on `8080`, and every read and change of a workflow, for the dashboard or any other client | `packages/api/` |
| [Global Controller](CONTROLLER.md#global-controller) | Publishes the config, polls the replicas, cleans up requests | `packages/core/canyonos_core/controller/`, `cli.py`, `deploy_runner.py` |
| [Local Controller](CONTROLLER.md#local-controller) | Serves one replica over gRPC and routes its calls | `packages/core/canyonos_core/controller/` |
| [LLM Gateway](LLM_GATEWAY.md) | Carries each replica's model calls: prompts, limits, tokens | `packages/core/canyonos_core/llm_gateway/` |
| [Reconciler](RECONCILER.md) | Docker, EC2 and venv: keeps each agent at its desired count | `packages/core/canyonos_core/reconciler/` |
| [Operator](OPERATOR.md) | Kubernetes: runs a workflow group's Redis, Global Controller and agents | `packages/operator/` (Go), `packages/core/canyonos_core/kubernetes/` |
| [OTel Collector](OTEL_COLLECTOR.md) | Sends traces, metrics and logs to the OTel receivers in `otel.destinations` | `packages/core/canyonos_core/controller/utils/otel_collector.py` |
| [Machine metrics poller](MACHINE_METRICS_POLLER.md) | Samples one machine's CPU, memory, GPU, disk and network | `packages/core/canyonos_core/machine_metrics_poller/` |
| [Database](../guides/DASHBOARD.md#use-your-own-postgres) | The CanyonOS API's Postgres: workflow groups, requests, traces, logs and metrics. The chart's or the local stack's own, a folder on this machine without Docker, or yours | `packages/api/src/db/` |
| [Dashboard](../guides/DASHBOARD.md) | Optional web app on the CanyonOS API: shows requests, traces, prompts and spend | `packages/web/` |
| Redis | Shared state: config, replica records, routing, futures. On Docker and EC2, each workflow group has one per machine (`canyonos-<workflow group>-redis-<host>`). On Kubernetes and without Docker, one per workflow group. See [Redis keys](CONTROLLER.md#redis-keys) | `controller/utils/redis_client.py` |

## How a deploy flows

On Docker and EC2:

1. `canyonos deploy` creates the Global Controller's container and uploads `workflow_group.yaml` and each workflow to the CanyonOS API, which writes them into the container and starts it.
2. In the container, the build generates the stubs and Docker contexts and starts building the agent images, while the Global Controller starts.
3. The Global Controller starts Redis and a metrics poller on its machine, publishes the config, and starts the Reconciler and, when `otel.destinations` names a receiver, the OTel Collector as supervised processes.
4. When the images are built, the Reconciler starts any EC2 machines (each with its own Redis and metrics poller), launches the replicas, and publishes the routing table.
5. The Global Controller waits for every replica to report healthy and for the Reconciler to count every agent up, then polls them until the deploy stops.

On Kubernetes, `canyonos deploy --target kubernetes` uploads the workflow to a build pod. The pod builds and pushes the images, and the operator runs Redis, the Global Controller and one StatefulSet per agent. See [Operator](OPERATOR.md). Kubernetes deploys don't support multi-folder workflow groups yet.

Without Docker (`target: venv`, the default with `provider: local`), every part runs on the machine that runs `canyonos deploy`, with no containers:

1. `canyonos deploy` starts the CanyonOS API as a process unless it already runs, from the checkout or from the CLI's release. The API keeps its records in `~/.canyonos/venv/database`, or in the Postgres `DATABASE_URL` names.
2. The CLI writes the Global Controller's env file, registers the workflow group with the API and uploads its workflows. The API then starts the Global Controller as a process.
3. The Global Controller builds a `uv` virtualenv for each workflow, and no images, while it starts Redis as a process. It runs the Reconciler and the metrics poller as threads.
4. The Reconciler starts one replica process per workflow, which runs all of the workflow's agents from its virtualenv. The Global Controller then waits for the replicas and polls them, as on Docker. There is no dashboard.

See [Without Docker](../guides/LOCAL.md#without-docker) for the user's view.

## How a request flows

1. A client sends `POST /<workflow_id>` to the CanyonOS API. It creates the root `Future`, sends the call over gRPC to a random replica of the route's agent, and answers `202` with a request ID.
2. The replica's Local Controller checks governance and runs the call itself. It records on the root `Future` that it took the call.
3. The replica runs the method. Each call to another agent is a `Future` that takes the same path. Each model call goes through the replica's LLM Gateway.
4. Results go back over gRPC to whoever made each call. The root result lands in Redis, where the API's `GET /status/<request_id>` reads it.
5. The Global Controller stores the request's telemetry in the CanyonOS API's database and hands it to the OTel Collector, then has every replica delete the request's keys. Its result is kept an hour.

[Request lifecycle](CONTROLLER.md#request-lifecycle) follows one call hop by hop.

## For the workflow author

[Workflow design](../guides/WORKFLOW_DESIGN.md), [Workflow layout](../guides/BUILD_ARTIFACT.md) and [What a workflow needs](../guides/WORKFLOW_REQUIREMENTS.md) cover what CanyonOS expects of a workflow.

## For contributors

- [Configuration](CONFIG.md): how the config gets from the files a user edits to the running system, and how to add a setting.
- [Development](../contributing/DEVELOPMENT.md): set up a checkout and try a change.
- [Testing](../contributing/TESTING.md): run the checks and tests.
