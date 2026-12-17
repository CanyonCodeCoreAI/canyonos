# Endpoint

The endpoint is the door into a workflow group. The CanyonOS API serves its HTTP routes,
on the API's port (`8080` by default), and hands each call over gRPC to the workflow
group's endpoint: a replica named `endpoint` that runs a Local Controller with no agent.
The API answers with a request ID at once, because a workflow can finish long after the
HTTP response.

No agent code runs in either. The API serves these routes for every workflow group it
runs:

| Route                                                                                     | What it does                                                          |
| ----------------------------------------------------------------------------------------- | --------------------------------------------------------------------- |
| `POST /<workflow_id>`                                                                     | Queues a call to the workflow's route, from its `endpoint: routes:`   |
| `GET /status/<request_id>`                                                                | Reports the result, or the questions the request is waiting on        |
| `POST /v1/workflow-groups/<workflow_group_id>/workflows/<workflow_id>/requests/<request_id>/answers` | Answers the oldest of those questions, or the one `?question=<id>` names |
| `GET /v1/workflow-groups/<workflow_group_id>/workflows/<workflow_id>/questions`           | Lists every question the workflow's requests wait on                  |
| `POST /v1/workflow-groups/<workflow_group_id>/workflows/<workflow_id>/webhooks/<provider>` | Takes an outside service's webhook and queues a call                  |

Every route but the webhook needs its workflow group's API key, when it has one; see
[API key](#api-key).

The request and response contract is in [Runtime contract](../guides/RUNTIME_CONTRACT.md#endpoint).

```mermaid
sequenceDiagram
    autonumber
    participant C as HTTP client
    participant API as CanyonOS API
    participant LC as Endpoint<br/>LocalController
    participant R as Redis
    participant A as Agent replica

    C->>API: POST /{workflow_id}<br/>Authorization: Bearer<br/>{"query": "..."}
    API->>R: HGETALL endpoint:address<br/>(the workflow's route)
    API->>R: SET request:{id}:context<br/>(when _context is sent)
    API->>R: HSET future:{future_id},<br/>SET request:{id}:future
    API->>LC: gRPC Execute<br/>(address from routing_table:addresses)
    API-->>C: 202 {"request_id": {id}}
    LC->>A: gRPC Execute (routed by<br/>routing_table:addresses)
    A->>A: run {method}(**kwargs),<br/>resolve Futures<br/>in the result
    A->>LC: gRPC WriteResult<br/>(result or error)
    LC->>R: HSET future:{future_id}<br/>result / failed
    C->>API: GET /status/{id}
    API->>R: GET request:{id}:future,<br/>HGETALL future:{future_id}
    API-->>C: pending, input_required or<br/>waiting_for_approval + question,<br/>done + result, or error + error
```

## Code

| Path                                                           | What it holds                                                                  |
| -------------------------------------------------------------- | ------------------------------------------------------------------------------ |
| `packages/api/src/modules/runtime/`                            | The routes, the call and its status, answers, questions and webhooks, and the gRPC client |
| `packages/core/canyonos_core/endpoint/__init__.py`             | The CPU count, the Redis keys and the route record's builder                   |
| `packages/core/canyonos_core/endpoint/__main__.py`             | The container's entry point: the Local Controller's `main`                     |
| `packages/core/canyonos_core/controller/controller_context.py` | Adds the endpoint to the agent specs                                           |
| `packages/core/canyonos_core/reconciler/replicas.py`           | The image, command and env the Reconciler launches it with                     |
| `packages/core/canyonos_core/controller/utils/human_input.py`  | `ask_human` and `review`, the agent side of [a question](#answering-a-question) |
| `packages/operator/internal/builders/endpoint.go`              | The endpoint as a StatefulSet on Kubernetes                                    |

## Where it runs

On Docker and EC2, the Global Controller adds the endpoint to the agent list as an entry
named `endpoint` with `type: endpoint`. The Reconciler launches and replaces it like any
other replica.

- One replica, 2 CPUs, always on the Local provider (the Global Controller's machine).
- The image is the Global Controller's image, started as `python -m canyonos_core.endpoint`.
- It publishes no HTTP port. It serves gRPC on `50051`, like any Local Controller, but
  loads no agent and starts no LLM Gateway.
- It is never autoscaled: autoscaling only acts on entries of type `agent`.
- On Kubernetes, the operator runs the same command as a one-replica StatefulSet from
  the `canyonos-core` image, with a Service for its gRPC port only.

The API finds the endpoint's address in `routing_table:addresses`, under `endpoint`, and
answers `503` with `runtime.not_running` while there is none. It sends `Execute` again
while the endpoint doesn't answer, as while it restarts; the endpoint drops a call it
already took. On Docker, the API joins the workflow group's network and calls it with a
client certificate the workflow group's CA signed.

The endpoint's Local Controller forwards each call with the retries described in
[Request lifecycle](CONTROLLER.md#request-lifecycle).

The API records each request it submits, with its workflow and workflow group, in its
Postgres table `workflow_requests`, which `GET /status` reads to find the request's
workflow group. When a request's keys are gone from Redis, or the workflow group's
Redis can't be read, `GET /status` reads its root span from the same Postgres. So it
does an hour after cleanup, when the request's outcome expires, and at once for a
result over 1 MB, which cleanup does not keep in Redis. Those
records are pruned with the metrics' rollup retention.

## API key

Every route but the webhook needs its workflow group's API key, as
`Authorization: Bearer <key>`, checked before the body is read. The API checks it
against the hash it keeps for the workflow group, as it does for the dashboard's
routes (`packages/api/src/modules/auth/`). How a person sets and sends it, and the
refusals, are in [API key](../guides/AUTHORIZATION.md).

A webhook takes no key: the API checks the provider's signature with the webhook's
secret instead, and answers `401` when it doesn't match.

## Answering a question

A call to the agent named `endpoint` is a question for the caller. `input()`, a LangGraph `interrupt()`, an Agents SDK approval and a [review gate](../guides/RUNTIME_CONTRACT.md#review-gates) all become one (`ask_human`, or `review` for a gate).

The endpoint's Local Controller does not run it. It pushes the question on `request:<request_id>:waiting`, as `{"future_id", "question", "asked_at", "expires_at", "agent"}`: the asking call's future ID, which is the question's ID, the question and its `input_schema`, when it was asked and when the asker stops waiting, in epoch milliseconds, and the agent that asked (read from the asking call's parent future; left out when that record isn't in this Redis).

- `GET /status/<request_id>` answers `input_required` while a question waits, or `waiting_for_approval` when the oldest is a budget question (its `question` has `reason` `max_cost` or `spend_cap`). `question` holds the oldest one's `{"question", "input_schema"}`, and `questions` every one, oldest first, each as `{"id", "question", "input_schema", "asked_at", "expires_at", "agent"}`.
- When a budget question arrives, the Local Controller also publishes `{"request_id", "status": "waiting_for_approval", "question"}` on the Redis channel `request:events`, `question` shaped like an entry of `questions`; the CanyonOS API streams them as Server-Sent Events at `GET /v1/workflow-groups/<workflow_group_id>/events`, with no replay.
- `POST .../requests/<request_id>/answers` takes the oldest question off the list and hands the body to the endpoint with `WriteResult`, which returns it to the asking replica as that call's result. With `?question=<id>` it takes that one, removed with `LREM` so two answers at once can't both take it. Either answers `409` `requests.not_waiting` when no such question waits; a question the endpoint could not be handed goes back on the list, with a `503`.
- `GET .../questions` answers `{"questions": [...]}`: the questions the workflow's requests wait on, oldest first, each as in `questions` plus its `request_id`. It reads every `request:*:waiting` list it finds with `SCAN` and lists the oldest 1,000 questions.
- A question past its `expires_at` is no longer waited for: none of the three lists or answers it. Its entry stays until its request finishes.
- While a live question waits, the request's running clock stops, and the expiry of its keys is renewed. The Global Controller ends a request whose waits add up to its workflow's max waiting time, 7 days by default, and closes its waiting questions. See [Time limits](CONTROLLER.md#time-limits).

See [Asking the person](../guides/RUNTIME_CONTRACT.md#asking-the-person) for the caller's side.

## Where callers find it

The Global Controller writes two keys when it applies the config, and deletes them once
teardown has removed every replica:

- The Redis hash `endpoint:address`, whose `routes` holds each route's `workflow`,
  `workflow_id`, `agent`, `method` and its argument names from `functions`.
- `endpoint:webhooks`, a JSON list of every webhook: its workflow, provider, agent,
  method, secret, `events` and `url`.

The CanyonOS API reads both from the workflow group's Redis
(`packages/api/src/modules/runtime/runtime.endpoint.ts`), and reports them as
`endpoint` in `GET /v1/workflow-groups/<workflow_group_id>`, each with its URL, plus
`status_url`. Every URL starts with the API's own public URL, `API_URL`: on Docker,
`http://<this machine's public IP or 127.0.0.1>:<API port>`. The CLI uses them for
`canyonos test`, `canyonos status` and the deploy summary, and the dashboard reads them
at `GET /v1/workflow-groups/:workflow_group_id/workflows/:workflow_id/monitoring/endpoint`.

## Changing the endpoint

- The record's keys and shape are in `packages/core/canyonos_core/endpoint/__init__.py`
  and `packages/api/src/modules/registry/registry.contract.ts`. Change both together.
- The API writes a call's records the way core's `Future` does
  (`packages/api/src/modules/runtime/runtime.requests.ts`), and speaks the Local
  Controller's gRPC service from `controller/proto/local_controller.proto`. A change to
  either side touches the other.
- The operator builds the same container on Kubernetes, so a new environment variable is
  set in `endpoint.go` as well as in the Reconciler's image args.
- The end-to-end suites send requests through the API; see
  [Testing](../contributing/TESTING.md#end-to-end-tests).
