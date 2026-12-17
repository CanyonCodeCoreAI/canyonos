# Architecture

CanyonOS turns workflows of Python agents into containers that call each other, with one HTTP front door and telemetry on every call.

Inside, four jobs keep that running:

1. Builds an image per agent of every workflow in a workflow group, from each workflow's workflow config.
2. Keeps the desired number of replicas of each agent running.
3. Carries calls between agents, and model calls, through every replica.
4. Records each request and sends its telemetry to the dashboard or any OpenTelemetry receiver.

This page is for contributors. For the user's view, see [How it works](../HOW_IT_WORKS.md).

## How it fits

```mermaid
flowchart LR
    cli["CLI"] -->|"deploy"| gc["Global Controller"]
    gc -->|"desired replicas"| orch["Reconciler or Operator"]
    orch -->|"runs"| rep["Agent replicas"]
    caller(["Caller"]) -->|"HTTP"| api["CanyonOS API"]
    api -->|"gRPC"| ep["Endpoint"]
    ep -->|"gRPC"| rep
    rep -->|"telemetry"| gc
    gc -->|"telemetry"| dash(["Dashboard"])
```

One workflow group runs one Global Controller for all its workflows. Every part shares state through the workflow group's Redis: the config, the replica records, the routing table and each call's result.

| Component | What it does | Code |
| --- | --- | --- |
| [CLI](CLI.md) | The `canyonos` command, a thin client of the CanyonOS API | `packages/cli/` |
| [CanyonOS API](CONTROLLER.md#global-controller) | Takes each workflow group's uploads and runs them: on Docker it starts, reloads and stops the Global Controller container; on Kubernetes it creates the CanyonBuild and reads the CanyonProject. Serves every workflow's calls, status, answers and webhooks, on `8080`. Also the dashboard's backend | `packages/api/` |
| [Global Controller](CONTROLLER.md#global-controller) | Publishes the config, polls the replicas, cleans up requests | `packages/core/canyonos_core/controller/`, `cli.py`, `deploy_runner.py` |
| [Local Controller](CONTROLLER.md#local-controller) | Serves one replica over gRPC and routes its calls | `packages/core/canyonos_core/controller/` |
| [Endpoint](ENDPOINT.md) | The workflow group's door: a Local Controller with no agent that the CanyonOS API hands each workflow call to | `packages/core/canyonos_core/endpoint/`, `packages/api/src/modules/runtime/` |
| [LLM Gateway](LLM_GATEWAY.md) | Carries each replica's model calls: prompts, limits, tokens | `packages/core/canyonos_core/llm_gateway/` |
| [Reconciler](RECONCILER.md) | Docker and EC2: keeps each agent at its desired count | `packages/core/canyonos_core/reconciler/` |
| [Operator](OPERATOR.md) | Kubernetes: runs a workflow group's Redis, Global Controller, endpoint and agents | `packages/operator/` (Go), `packages/core/canyonos_core/kubernetes/` |
| [OTel Collector](OTEL_COLLECTOR.md) | Sends traces, metrics and logs to the OTel receivers in `otel.destinations` | `packages/core/canyonos_core/controller/utils/otel_collector.py` |
| [Machine metrics poller](MACHINE_METRICS_POLLER.md) | Samples one machine's CPU, memory, GPU, disk and network | `packages/core/canyonos_core/machine_metrics_poller/` |
| [Dashboard](../guides/DASHBOARD.md) | Shows requests, traces, prompts and spend | `packages/api/`, `packages/web/` |
| Redis | Shared state: config, replica records, routing, futures. On Docker and EC2, each workflow group has one per machine (`canyonos-<workflow group>-redis-<host>`). On Kubernetes, one per workflow group. See [Redis keys](CONTROLLER.md#redis-keys) | `controller/utils/redis_client.py` |

## How a deploy flows

On Docker and EC2:

1. `canyonos deploy` creates the Global Controller's container and uploads `workflow_group.yaml` and each workflow to the CanyonOS API, which writes them into the container and starts it.
2. In the container, the build generates the stubs and Docker contexts and starts building the agent images, while the Global Controller starts.
3. The Global Controller starts Redis and a metrics poller on its machine, publishes the config, and starts the Reconciler and, when `otel.destinations` names a receiver, the OTel Collector as supervised processes.
4. When the images are built, the Reconciler starts any EC2 machines (each with its own Redis and metrics poller), launches the replicas and the endpoint, and publishes the routing table.
5. The Global Controller waits for every replica to report healthy, then polls them until the deploy stops.

On Kubernetes, `canyonos deploy --target kubernetes` uploads the workflow to a build pod. The pod builds and pushes the images, and the operator runs Redis, the Global Controller, the endpoint and one StatefulSet per agent. See [Operator](OPERATOR.md). Kubernetes deploys don't support multi-folder workflow groups yet.

## How a request flows

1. A client sends `POST /<workflow_id>` to the CanyonOS API. It creates the root `Future`, hands the call to the endpoint's Local Controller over gRPC, and answers `202` with a request ID.
2. The endpoint's Local Controller checks governance, picks a replica of the route's agent from the routing table, and forwards the call over gRPC.
3. The replica's Local Controller runs the method. Each call to another agent is a `Future` that takes the same path. Each model call goes through the replica's LLM Gateway.
4. Results go back over gRPC to whoever made each call. The root result lands in Redis, where the API's `GET /status/<request_id>` reads it.
5. The Global Controller stores the request's telemetry in the CanyonOS API's database and hands it to the OTel Collector, then has every replica delete the request's keys. Its result is kept an hour.

[Request lifecycle](CONTROLLER.md#request-lifecycle) follows one call hop by hop.

## For the workflow author

[Workflow design](../guides/WORKFLOW_DESIGN.md), [Workflow layout](../guides/BUILD_ARTIFACT.md) and [What a workflow needs](../guides/WORKFLOW_REQUIREMENTS.md) cover what CanyonOS expects of a workflow.

## For contributors

- [Configuration](CONFIG.md): how the config gets from the files a user edits to the running system, and how to add a setting.
- [Development](../contributing/DEVELOPMENT.md): set up a checkout and try a change.
- [Testing](../contributing/TESTING.md): run the checks and tests.
