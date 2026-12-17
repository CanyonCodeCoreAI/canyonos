# Controller

CanyonOS has two controllers, at two scales.

- The **Global Controller** runs once per deploy and owns the workflow group: every workflow
  in it, each agent named `<workflow>.<agent>`. It publishes `workflow_group.yaml`, each
  workflow's config, the policies and each agent's desired replica count to Redis, polls the
  replicas, cleans up finished requests, and keeps the Reconciler (Docker and EC2) and the
  OTel Collector running.
- The **Local Controller** runs inside every agent replica and owns that replica. It
  serves the agent over gRPC, routes the calls the agent makes, and reports the replica's
  health and metrics. The [endpoint](ENDPOINT.md) runs one too, with no agent: the
  CanyonOS API hands it each workflow call.

Neither one starts or removes replicas. That is the orchestrator's job: the
[Reconciler](RECONCILER.md) on Docker and EC2, the [operator](OPERATOR.md) on Kubernetes.

## Where it runs

```text
canyonos CLI
  │ HTTP /v1/workflow-groups, on the API's port (8080)
  ▼
CanyonOS API (canyonos-dashboard-api)
  │ Docker Engine API, through the host's socket
  ▼
┌─ Global Controller container ──────────────────┐
│ python -m canyonos_core.cli run-deploy         │
│  └─ python -m canyonos_core.cli deploy         │
│      └─ GlobalController                       │
│          ├─ Reconciler (Docker and EC2)        │
│          ├─ otel_collector                     │
│          └─ RedisClient ─────────────────┐     │
└──────────────────────────────────────────┼─────┘
                                           │
                                           ▼
┌─ each machine ─────────────────────────────────────────────┐
│ Redis, on redis_port (6379 by default)                     │
│  ├─ agent replica: Local Controller + agent code,          │
│  │    gRPC :50051, LLM Gateway on 127.0.0.1:8081           │
│  ├─ endpoint (on the Global Controller's machine only):    │
│  │    routing-only Local Controller :50051, which the      │
│  │    CanyonOS API calls over gRPC                         │
│  └─ metrics poller (host network)                          │
└────────────────────────────────────────────────────────────┘
```

Containers are named `canyonos-<workflow group>-<role>`, a replica's after its ID with the
`.` of `<workflow>.<agent>` written `--`.

Each machine has its own Redis, and each replica reports to its machine's. The Global
Controller container drives Docker through the host's Docker socket. A replica's
`address`, the one other controllers call, depends on where it runs:

| Replica                                 | `address`                                          | Port published on the machine |
| --------------------------------------- | -------------------------------------------------- | ----------------------------- |
| On the Global Controller's machine      | `<replica id>:50051`, on the workflow group's network  | none                          |
| On another machine (EC2)                | `<private_host>:<host_port>`                       | `<host_port>`                 |
| The endpoint, in a deploy with machines | `<CANYONOS_PRIVATE_IP>:<host_port>`                | `<host_port>`, on that IP     |

On Kubernetes, the operator runs the Global Controller as a pod
(`CANYONOS_TARGET=kubernetes`), and every replica reports to the one workflow Redis. See
[Operator](OPERATOR.md).

## Internal TLS

Every connection inside a workflow group is mutual TLS, signed by a CA the workflow group
has to itself. This holds on Docker, whether every agent runs on this machine or some run
on EC2 machines, and on Kubernetes. The one exception is a Kubernetes project on your own
external Redis: its traffic stays as you configured it.

| Channel | What it takes |
| --- | --- |
| Redis | TLS only (`--port 0 --tls-port <redis_port>`), a client certificate the CA signed, and the password |
| gRPC between controllers | Mutual TLS: the server requires a client certificate, the client checks the server's name |
| CanyonOS API to Redis | TLS with a client certificate the CA signed |

A container reads its certificate in `controller/utils/internal_tls.py` (flat as
`canyonos_internal_tls.py` in agent images), which writes it to files and sets
`CANYONOS_REDIS_TLS`, `CANYONOS_REDIS_CA_FILE`, `CANYONOS_REDIS_CERT_FILE` and
`CANYONOS_REDIS_KEY_FILE` before agent code loads. The CanyonOS API's port and the dashboard's port stay as
they are.

### On Docker

1. The first `canyonos deploy` makes the CA (EC P-256, ten years) in
   `~/.canyonos/workflows/<workflow group>/ca/`, readable only by you. Later deploys
   reuse it. A deploy refuses to start while the workflow group's Redis still runs but
   the CA is gone.
2. The CLI hands the CA and a client certificate of the Global Controller's own to its
   container in `CANYONOS_TLS_*` variables, copied from the CLI's environment, never on the
   command line.
3. The Global Controller signs a certificate for Redis and the metrics collector, and the
   Reconciler for each replica. Each goes to its container in an env file deleted right
   after `docker run`; a container on an EC2 machine gets a copy there over SSH, as its
   `.env` does. Only the Global Controller's container holds the CA's key.
4. A certificate serves as both server and client. It names the container, its name on
   the workflow group's network, the address its callers dial (on an EC2 machine, the
   machine's private IP) and `localhost`. An EC2 machine's Redis also names
   `host.docker.internal`, where that machine's replicas reach it.
5. The CLI signs the CanyonOS API's client certificate when it registers the workflow
   group, and the API stores it encrypted like the password.

An EC2 machine's Redis that is running but refuses the Global Controller, such as one
started before its workflow group's traffic was TLS, stops the launch with a message
saying to stop the workflow group and deploy again.

### On Kubernetes

The operator makes and keeps each project's CA, so no CA reaches a pod or your machine.

1. The CA is in the project's Secret `<project>-canyonos-tls-ca`, which no pod mounts.
   It is made once and never replaced. Deleting it rotates the CA: every certificate is
   signed again and every pod restarts. Old and new certificates don't trust each
   other, so requests fail until every pod has restarted.
2. Each part gets its certificate, its key and the CA's certificate in a Secret of its
   own: `<project>-canyonos-tls-redis`, `<project>-canyonos-tls-gc`,
   `<project>-canyonos-tls-endpoint`, and `canyonos-tls-agent-<CanyonAgent>` for each
   agent, which goes with the agent.
3. A certificate names the Service names its callers dial (an agent's covers
   `*.<agent>.<namespace>.svc`, every pod of it) and `localhost`. It is valid for a year
   and signed again 30 days before it ends, or when its names or the CA change.
4. Pods read their certificate from their Secret in the same `CANYONOS_TLS_*` variables,
   base64 PEM as on Docker. Redis mounts its Secret. The Secret's version on each pod
   template (`canyonos.canyoncode.ai/tls`) restarts the pods when the certificate
   changes.
5. `<project>-canyonos-tls-client` is the certificate of the project's clients from
   outside it: the operator, which writes replicas and routing to Redis, and the
   CanyonOS API, which gets it with the project's entry in `canyonos-dashboard-projects`.

An operator upgrade turns it on for running projects: it adds the TLS settings to the
`redis.conf` in the Secret `<project>-canyonos-redis`, keeping the password, and Redis
and every pod restart with their certificates. Requests fail for about a minute, until
the CanyonOS API has the client certificate; see
[Upgrading the operator](../guides/KUBERNETES.md#upgrading-the-operator).

## Redis users and passwords

A workflow group's Redis has one user for each kind of client, each with its own
password and only the access it needs. The `agent` user, which the agents run your code
as, reads every key but writes only requests' keys and replicas' status and metrics, so
it can't change routing, budget settings, governance or scaling. It can change a
request's own budget, such as its max cost, because the LLM gateway in the agent's
container keeps it with that user, and any replica's status, because Redis can't limit
a user to its own replica's keys. So your code can get around a request's max cost and
a pausing spend rule, as it can without Redis: they are a
[safety net, not a hard limit](../guides/RUNTIME_CONTRACT.md). No user can run admin or dangerous commands such as
`CONFIG`, `KEYS` or `FLUSHALL`, except the few a rotation needs, and the `default` user
is off. An agent's code gets its user and
password in `CANYONOS_REDIS_USERNAME` and `CANYONOS_REDIS_PASSWORD`.

`canyonos rotate-redis-password` gives every user a new password. Redis doesn't
restart: it accepts the new passwords beside the old ones, the containers move to the
new ones, then Redis stops accepting the old ones and closes the connections opened
before. `canyonos status` reports the rotation as `rotating`, `stalled`, `failed` or
`rotated`, and a new one can't start until the running one ends. A workflow group on an
external Redis can't be rotated this way.

### On Docker

| User         | Used by                                                               |
| ------------ | --------------------------------------------------------------------- |
| `controller` | The Global Controller and its Reconciler                              |
| `agent`      | The agents' replicas                                                  |
| `dashboard`  | The CanyonOS API                                                      |
| `metrics`    | Each machine's metrics collector, which writes only machines' metrics |

1. The first `canyonos deploy` makes the passwords, a file per user in the volume
   `canyonos-<workflow group>-redis-login`. Later deploys keep them, and `canyonos stop`
   removes the volume.
2. The Global Controller mounts the volume at `/run/canyonos/redis` and reads its
   password for each new connection. Every other container gets only its own user's
   password, in an env file deleted right after `docker run`.
3. Redis gets the users as SHA-256 hashes when it first starts, and keeps them in an ACL
   file on its data volume. On EC2 every machine's Redis has the same users and
   passwords. A container whose password the volume doesn't hold isn't started.
4. The CanyonOS API stores the `dashboard` password when the workflow group registers.
   When Redis refuses it after a rotation, the API reads the new one from the Global
   Controller's container and stores that.

The Reconciler moves a rotation on at each pass, through three steps, and keeps its
progress in the Redis hash `reconciler:redis_password_rotation`:

1. Each user gets a new password, which every machine's Redis accepts beside the old
   one. Then the new password becomes current in the volume, so the Global Controller
   and every new container use it.
2. The containers started with the old password are replaced: every metrics collector
   at once, and each agent's replicas one at a time, each drained first. The rotation
   is `stalled` while an agent can't get its replicas back.
3. Every Redis stops accepting the old passwords and closes the connections opened
   before the new ones became current, and every dashboard connection.

A step that fails is reported as `failed` and tried again on the next pass; the
workflow group keeps running on the passwords Redis accepts.

A workflow group an older CanyonOS deployed runs a Redis with one password and no users.
A redeploy usually removes it with the rest of the workflow group. When it still runs,
such as after its Global Controller was removed, the next `canyonos deploy` replaces
this machine's Redis with one that has users and copies its keys over, each with its
time to live. The Global Controller's log says so (`canyonos deploy -v` or
`canyonos logs`). Writes
that reach the old Redis while it is copied are lost. Should the copy fail, the old
Redis runs again as before and the deploy stops. Another EC2 machine's old Redis stops
the deploy with a message: run `canyonos stop`, which loses that Redis's data, then
deploy again.

### On Kubernetes

The operator gives the Redis an `operator` user instead of `metrics`, and runs the
rotation itself; see
[Redis users and passwords](../guides/KUBERNETES.md#redis-users-and-passwords).

## Global Controller

On Docker, the CLI never talks to the Global Controller's container. It creates the
container with `docker create`, publishing no port, and talks to the CanyonOS API: the
dashboard's Bun API (`packages/api`), which runs in `canyonos-dashboard-api` with the
host's Docker socket. `deploy`, `sync`, `stop` and `clean` start the API first, with the
CanyonOS API's database, when it is down or runs another key or image (`ensure_api` in
`packages/cli/canyonos/serve.py`); a command that only reads starts it only when it is
down (`start_api_if_down`). The CLI uploads the workflow group to
`/v1/workflow-groups/<workflow_group_id>` (`src/modules/workflow-groups/`), and the API
starts, restarts, reloads or stops the container to match, through the Docker Engine
API. Every route and its shapes are on the API's `/docs` page, and its OpenAPI spec at
`/docs/json`.

The API keeps each upload's record and the outcome of its last apply in its Postgres
table `workflow_groups`; the files themselves are in the container's `/workspace`
volume. It finds a workflow group's container by its `canyonos.workflow_group_id` label.

The container's main process is `python -m canyonos_core.cli run-deploy`
(`deploy_runner.py`). It runs `deploy` as a child, copies its output to the container's
log, and passes SIGTERM and SIGINT (stop) and SIGHUP (reload) on to it. It keeps the
deploy's phase, steps, error and last reload in `/var/lib/canyonos/progress.json`, which
the API reads with Docker's archive API for the status. The controller log the API
serves is the container's log.

Once the deploy is up, the Global Controller sets its own container's restart policy to
`on-failure`, so Docker starts a crashed controller again and the restarted one takes
over the running replicas and Redis. A deploy that fails to start is not retried. A
`docker kill` counts as a stop for Docker, after which it never restarts the container,
so the API sends SIGHUP from inside the container instead.

The API reads the deploy's endpoint, each agent's replicas and the machine errors from
the workflow group's Redis itself (`workflow-groups.runtime.ts`). `canyonos deploy`
registers that Redis with it (`PUT /v1/workflow-groups/<workflow_group_id>/dashboard`)
right after it creates the container, before the upload starts it; a deploy whose
registration fails stops there, since the API could not read its status.

Everything else the API needs from Core is a `canyonos_core.cli` command that prints one
JSON object:

| Commands                                                | Where they run                                                                                       | What they do                                                                                                                             |
| ------------------------------------------------------- | ---------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------- |
| `write-group-files`, `put-workflow`, `remove-workflows` | A one-off container of the controller's image that mounts only the workspace volume, with no network | Write `workflow_group.yaml` and its `.env`, unpack a workflow once `canyonos validate` passes it and read its agent graph (`graph.py`), remove workflows (`workspace_jobs.py`) |
| `check`, `health`, `agent-logs`                         | `docker exec` in the running container                                                               | The config check before a reload, the health checks, a replica's logs (`controller_status.py`)                                           |

Every `/v1/workflow-groups` request takes this machine's
[deploy key](../guides/AUTHORIZATION.md#the-deploy-key) as `Authorization: Bearer <key>`,
the one whose SHA-256 the API holds in `CANYONOS_DEPLOY_KEY_HASH`, or the workflow
group's own API key, or no key while that workflow group has none. Only the deploy key
creates a workflow group. A missing or wrong key gets `401`. They send no CORS headers, and the dashboard's web port
answers them `404`. An upload over 512 MiB gets `413`.

The exception is what the dashboard and its callers read and set of one workflow: its
`requests`, `futures`, `questions`, `metrics`, `monitoring`, `prompts`, `scaling`,
`governance`, `budget`, `history` and `sample-data` routes, under
`/v1/workflow-groups/<workflow_group_id>/workflows/<workflow_id>/`. These take that
workflow group's API key, on Kubernetes too, never the deploy key, and send CORS
headers. All but `futures` and `questions` also pass the dashboard's web port
(`packages/web/Caddyfile`). The three routes the Global
Controller sends the group's telemetry to, `POST
/v1/workflow-groups/<workflow_group_id>/traces`, `/metrics` and `/logs`, take no key and
answer on the API's own port only. So does a workflow's webhook route, which checks
the provider's signature instead; see [Endpoint](ENDPOINT.md).

On Kubernetes, the CLI reaches the same routes through a `kubectl port-forward` to the
same API, which the operator's chart runs as `canyonos-dashboard-api` with
`CANYONOS_TARGET=kubernetes`. There it checks the caller's kubeconfig token with
Kubernetes instead of the deploy key, creates a CanyonBuild instead of a container, and
runs the commands it needs from Core in its pod's `core` container, from the core image,
which takes them from a queue in the folder both share. See
[Operator](OPERATOR.md#dashboard-deletion-and-install).

Startup on Docker and EC2:

1. Validate the config and start building the images in the background.
2. Start one Redis and one metrics collector per machine. Publish the config, policies and
   desired replica counts.
3. Start the Reconciler and, when `otel.destinations` names a receiver, the OTel Collector.
   Replicas launch once the images are built.
4. Wait up to 360 seconds for every agent's replicas to report `healthy`. A launch error
   or a failed replica fails the deploy at once.

Then it polls every 5 seconds (`poll_interval`): replica status and metrics, telemetry
from each machine, scaling, and a restart of any supervised process that exited or of a
Reconciler that stalled.

Teardown (SIGINT or SIGTERM): remove every replica, stop the supervised processes, remove
the metrics collectors. Redis is removed only if everything went away cleanly. See
[Teardown](RECONCILER.md#teardown). Replica health is in
[Health and liveness](RECONCILER.md#health-and-liveness).

On Kubernetes, `run-gc` builds no images and waits for no replicas. It waits for the
workflow group's Redis, then polls. SIGTERM stops the Global Controller and leaves the agents
running.

## The orchestrator

The Global Controller decides; the orchestrator makes it so.

The Global Controller reaches it through one object, `gc.orchestrator`
(`controller/orchestrator.py`), so no other Global Controller code knows what runs the
replicas. `CANYONOS_TARGET` picks it once:

- `CanyonOrchestrator` (unset: Docker and EC2): CanyonOS runs the replicas itself, through
  the Reconciler.
- `KubernetesOrchestrator` (`kubernetes`, set by the operator): the operator turns each
  CanyonAgent into a StatefulSet and Kubernetes keeps its pods running.

| Job                                                                | `CanyonOrchestrator`                                                                  | `KubernetesOrchestrator`                                                         |
| ------------------------------------------------------------------ | ------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------- |
| Support services (`start_`, `undo_`, `stop_support_services`, `remove_stale_containers`) | one Redis and one metrics collector per machine. Removes stopped leftovers first, and undoes it on a failed startup, keeping a Redis it reused and Redis's data. At stop, removes the collectors, and Redis when everything went away cleanly | connects to the workflow group's Redis (`CANYONOS_REDIS_HOST`, `_PORT`); starts and removes nothing |
| Background processes (`register_background_processes`) | the Reconciler under the process supervisor; `reconciler:images_ready`, set by `canyonos_core.cli deploy` once the images are built, lets it launch | none: there is no Reconciler and no build                                       |
| Replica counts (`set_replicas`, `apply_configured_replicas`, `forget_removed_agents`) | writes the desired count to Redis and wakes the Reconciler; a reload resets every agent to its configured count, except stopped and autoscaled ones | patches the CanyonAgent's `/scale`; the operator mirrors it into Redis. A restart keeps live scaling; the CLI removes unconfigured agents |
| `poll_machine_metrics`, `machine_redis_for_replica`                | each machine's collector sample; the replica's machine's Redis                        | pod usage from the metrics API; the workflow group's Redis                    |
| `replica_log_tail`                                                 | the replica container's last output, read on its machine                              | raises: use `kubectl logs`                                                       |
| `remove_all_replicas`                                              | the Reconciler drains and removes every replica                                       | nothing: the agents keep running, and removing a workflow group is the operator's job |

The methods are only half of the contract. The Global Controller reads desired counts and
the replica list straight from the workflow group's Redis, so every orchestrator must keep these
up to date. The Reconciler writes them on Docker and EC2, the operator on Kubernetes:

| Key                              | Value                                                                                                                                                                                            |
| -------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `agent:<agent>:desired_replicas` | the agent's desired replica count                                                                                                                                                                |
| `agent_instance:<replica_id>`    | one hash per running replica, with at least `agent_name`, `replica_id`, `private_host`, `host_port` and `address`; `address` is written last, so a record without it is a replica still starting |

## Local Controller

An agent image runs `python local_controller.py --port 50051`. The endpoint runs the same
`LocalController` inside `python -m canyonos_core.endpoint`.

Startup:

1. Connects to Redis at `CANYONOS_REDIS_HOST` and `CANYONOS_REDIS_PORT`, and loads the
   governance rules, admitting every call if they can't be read.
2. Starts the gRPC server (`start_server`, 8 threads on `[::]:<port>`) and loads the
   routing table.
3. In an agent replica only, starts the LLM Gateway on `127.0.0.1:8081` and waits up to
   60 seconds for its `/healthz`. A port already taken, or a gateway that exits or never
   answers, sets the status to `failed` and raises.
4. Builds its replica ID from `CANYONOS_REPLICA_AGENT` and `CANYONOS_REPLICA_UID`, and
   with `CANYONOS_LOGS_ENABLED` (default `true`) adds the log handler that copies the
   agent's log lines onto its future.
5. Sets its status to `initializing`, with a first heartbeat in the same transaction,
   and starts the health server when `CANYONOS_HEALTH_PORT` is set.
6. Creates the thread pool calls run on (`CANYONOS_MAX_WORKERS`, default 512) and
   starts the metrics loop, so a slow agent constructor still heartbeats.
7. Imports each file in `CANYONOS_AGENTS` (agent name to file: one agent, or every agent
   of a toy bundle) and instantiates its class, then runs each call on the agent it
   names. If one fails, the replica is marked `failed`, the gateway killed, and the
   process exits. Otherwise the status becomes `healthy`.

Then it takes requests off a queue until the process stops or a drain ends.

On SIGTERM it drains for `CANYONOS_SHUTDOWN_GRACE_SECONDS` (default 10), fails the calls
still running two heartbeats before the deadline with `ReplicaRemovedError`, and sets the
status to `stopped`. See [Draining a replica](RECONCILER.md#draining-a-replica).

On Kubernetes, `controller/health.py` answers the probes from memory, never from Redis.

## Request lifecycle

Every call between agents, and every workflow call the CanyonOS API hands the endpoint,
takes this path:

```mermaid
sequenceDiagram
    autonumber
    participant S as Caller<br/>(agent code<br/>or CanyonOS API)
    participant OL as Caller's<br/>Local Controller
    participant OR as Caller's<br/>machine Redis
    participant TL as Target's<br/>Local Controller
    participant TR as Target's<br/>machine Redis

    S->>OR: HSET future:{id},<br/>SADD request:{rid}:futures
    S->>OL: gRPC Execute
    Note over OL: first hop:<br/>governance check,<br/>then queue
    OL->>OL: pick a replica<br/>(routing table<br/>in memory)
    OL->>TL: gRPC Execute<br/>with origin and route_to
    TL->>TR: HSET future:{id},<br/>run the method,<br/>write result
    TL->>OL: gRPC WriteResult<br/>(the full future hash)
    OL->>OR: HSET future:{id},<br/>fan out to consumers
    S->>OR: first use of the result<br/>reads future:{id}
```

1. `Future(...)` writes `future:<future_id>` and adds it to
   `request:<request_id>:futures` on the caller's machine Redis, then sends gRPC
   `Execute` to its own Local Controller (`CANYONOS_LC_HOST`:`CANYONOS_LC_PORT`,
   default `localhost:50051`). Each `Future` in the arguments, at any depth, travels
   as its ID, listed in `future_refs` with its path and its function's declared
   `returns` type; `future_args` keeps the top-level names. For a workflow call, the
   CanyonOS API writes the root future the same way and sends `Execute` to the
   endpoint's Local Controller (`packages/api/src/modules/runtime/runtime.requests.ts`).
2. `LocalControllerServicer.Execute` drops a call it already accepted
   (`execute:<address>:<future_id>:accepted`, `SET NX` with a 1-hour expiry). On the
   first hop (no `route_to`), it checks governance against its snapshot of the rules:
   a refused call is marked failed and answered with `{"refused": ...}`; it is never
   queued. Anything else goes on the request queue.
3. `_process_request` takes the request's `_context` from the call's baggage, or from
   `request:<request_id>:context`, and `_resolve_address` picks an address from the
   routing table (`routing_table:addresses` and `routing_table:stateful`), held in
   memory, skipping replicas marked down. A stateful agent's replica is bound to the
   request in `affinity:<request_id>`, so every later call of that request lands on
   it; a stateless agent's is picked at random each call.
4. Its own address queues the call, which runs on the thread pool (`_execute_locally`)
   once fewer than the replica's limit are running. Any other is
   forwarded with `Execute`, carrying `origin`, `route_to` and the baggage (context
   and affinities); the target is added to each `Future` argument's consumers.
5. The executing replica writes its record of the call to its own Redis, waits for any
   `Future` arguments and reads each back as its declared type (`convert_result`), asks
   for a review when the agent's governance rules have a
   [review gate](../guides/RUNTIME_CONTRACT.md#review-gates), runs
   the method, writes `result` or the failure, and sends
   `WriteResult` with the full hash back to the origin, which writes it and fans it out
   to the call's consumers (`_fan_out_to_consumers`).
6. The first line that uses the result (`Future.resolved()`, see
   [Results and `.value()`](#results-and-value)), or `Future.value()`, waits on
   `future:<future_id>` on the caller's Redis: the Local Controller wakes it when it
   writes the value, and it rereads Redis every second anyway. For a root future, `GET /status/<request_id>`
   reads the same hash.

Things the diagram does not show:

- A stateful agent keeps one replica for the whole request (`affinity:<request_id>`). A
  stateless agent gets a random replica per call.
- If the picked replica is the caller's own, it runs the call locally and nothing is
  forwarded.
- A call to the agent named `endpoint` is a question for the person who sent the request.
  See [Answering a question](ENDPOINT.md#answering-a-question).

Forwarding failures:

- A forward to an unreachable replica (`UNAVAILABLE`) or one that doesn't accept it within
  2 seconds is retried with backoff, up to 8 times. That replica is skipped for 30 seconds.
  After that the call fails with `SendFailed`.
- A call that a replica took fails with `ReplicaRemovedError` when the caller's replica
  sees one of these at its next heartbeat:
  - The replica left `routing_table:replicas` without draining.
  - The replica restarted. Each replica sends its process start time with every
    `Execute` answer (`canyonos-started-at` trailing metadata) and in its heartbeat
    (`started_at`). A different start time at the same address means a new process.
    This happens on Kubernetes, where a restarted container or a recreated pod keeps
    its address.
  - The replica missed 6 heartbeats (30 s by default).

  The caller also drops its cached channel to a restarted replica, so the next call
  looks up its address again. A replica whose heartbeat is in another machine's Redis
  is checked by its routing entry only.
- The `error_name` values are constants in `controller/local_controller.py`,
  `controller/future.py`, `controller/governance.py` and `controller/utils/human_input.py`.
  The CanyonOS API's `FAILURE_CODES` (`modules/requests/requests.types.ts`) lists them
  too, and reports any other value as `null`.

### Futures

A future is one call's record: a Redis hash, `future:<future_id>`, that every controller on
the path writes into. Its fields are in `controller/FUTURE_SCHEMA.md`.

- The caller creates it. The executing Local Controller writes the `result` or the failure.
  The [LLM Gateway](LLM_GATEWAY.md#telemetry) adds its telemetry.
- When a request's root call finishes, its ID goes into `request:completed`.
- The Global Controller's cleanup thread collects those, stores their telemetry in the
  CanyonOS API's database and hands it to the OTel Collector, then cleans each one up in
  every machine's Redis itself (`controller/utils/request_cleanup.py`), in one round trip per
  machine: a script per request locks it against writes, keeps its root result and replica for
  a day, and deletes its other keys.
- A stateful agent's replica holds each request it ran a call of (`open_requests` in its
  heartbeat), which keeps its drain waiting, until its metrics thread finds the request's
  `request:<request_id>:locked`.

### Results and `.value()`

Agent code uses a call's result as if the call had returned it. The Local Controller loads
the agent's code through the rewrite in `controller/lazy_values.py`, which waits on the
future at the first use. `.value()` still works, for backward compatibility. What agent
authors see is in [Runtime contract](../guides/RUNTIME_CONTRACT.md#results-of-agent-calls).

Two switches turn the rewrite off: a `# canyonos: no-rewrite` line loads that file as
written, and `CANYONOS_LAZY_VALUES=0` in an agent's environment turns it off for every file.

## Redis keys

The keys another component or a contributor needs. The Reconciler's are in
[Redis schema](RECONCILER.md#redis-schema). The `future:` fields are in
`controller/FUTURE_SCHEMA.md`.

| Key                                                               | What it holds                                                   | Lifetime                                           |
| ----------------------------------------------------------------- | --------------------------------------------------------------- | -------------------------------------------------- |
| `agent:<name>:spec`, `agents:active`                              | agent specs, published by the Global Controller                 | rewritten on each config publish                   |
| `agent:<name>:desired_replicas`, `agent_instance:<replica_id>`    | the orchestrator contract above                                 | no expiry                                          |
| `agents:stopped`                                                  | agents stopped in the dashboard, which the Global Controller holds at 0 replicas | no expiry; a reload drops removed agents |
| `<file>:config`, `policy:rules`, `llm_prices:models`              | config published to every machine's Redis                       | rewritten on each config publish                   |
| `prompts:config`, `governance:config`, `governance:spend`         | live prompt and governance state, also edited in the dashboard  | no expiry; a config publish keeps dashboard edits to prompts, and only seeds governance for agents it lacks |
| `endpoint:address`, `endpoint:webhooks`                           | the routes and webhooks the CanyonOS API serves ([ENDPOINT](ENDPOINT.md#where-callers-find-it)) | deleted at teardown |
| `router:urls`                                                     | each workflow's `router:`, which its LLM gateways ask before each model call | rewritten on each config publish |
| `routing_table:addresses`, `:stateful`, `:replicas`, `:up`        | where each agent's replicas are                                 | kept current by the Reconciler or operator         |
| `controller:<host>:<port>:status`, `:metrics`, `:draining`        | replica status, heartbeat, drain flag                           | no expiry on status; heartbeat every `CANYONOS_POLL_INTERVAL` (5 s) |
| `future:<future_id>`, `:consumers`                                | one call's record, and the replicas waiting on it               | deleted at cleanup |
| `request:<request_id>:futures`, `:context`, `:future`, `:waiting` | a request's futures, context, root future and open questions; each `:waiting` entry is `{"future_id", "question", "asked_at", "expires_at", "agent"}`, times in epoch ms ([ENDPOINT](ENDPOINT.md#answering-a-question)) | deleted at cleanup                         |
| `request:<request_id>:max_cost`, `:cost`, `:reserved`, `:switched_to`, `:spend_approved` | the request's budget, in the main machine's Redis, which other machines reach at `CANYONOS_BUDGET_REDIS`: its max cost, LLM cost, the most each of its calls in flight can cost (a hash by call), the model on_max_cost switched it to, and the answer to going past a pausing spend rule | deleted at cleanup |
| `request:<request_id>:result`                                     | the root future's outcome and replica, read by the CanyonOS API's `GET /status` | 1 day                                          |
| `request:<request_id>:locked`                                     | set on every machine by cleanup; while it exists, writes to the request's keys are skipped, and a stateful replica stops holding the request | 1 day |
| `telemetry:delivered:<request_id>` | the Global Controller has delivered the request's telemetry | deleted at cleanup or expires a day after its last write |
| `request:completed`                                               | requests whose root call finished                               | removed once no machine holds a future of the request |
| `reconciler:wake`, `:stopping`, `:images_ready`                   | signals from the Global Controller to the Reconciler            | `:stopping` expires after 60 s; the rest cleared at startup |

## Config reload

On Docker, an upload that changes only config makes the CanyonOS API run `check` in the
container, then send it SIGHUP, which `run-deploy` passes on to the Global Controller;
the API reads the outcome from the progress file. On Kubernetes, a change to the
mounted ConfigMap does the same.

It does two things:

1. Validates the edited workflow group first. If it is invalid, nothing changes.
2. Publishes the new config as at startup, which resets every agent to its configured
   replica count except stopped and autoscaled agents, and forgets the agents no longer
   configured.

## gRPC services

| Method        | Called by                                                  | Does                                                     |
| ------------- | ---------------------------------------------------------- | -------------------------------------------------------- |
| `Execute`     | the caller's `Future` (local), a Local Controller (remote), the CanyonOS API (a workflow call, to the endpoint) | admits the call and puts it on the request queue |
| `WriteResult` | a Local Controller (to origin or consumer), the CanyonOS API (an answer, to the endpoint) | `HSET future:<future_id>`, then fans out to its consumers |

Every method takes and returns a `JsonResponse`, a single `string response`. The service is
defined in `controller/proto/local_controller.proto`.

## Code

All paths are under `packages/core/canyonos_core/`.

| Path                                      | What it holds                                                            |
| ----------------------------------------- | ------------------------------------------------------------------------ |
| `cli.py`                                  | `deploy`: the build, then `GlobalController`; the commands the API runs  |
| `deploy_runner.py`, `deploy_progress.py`  | `run-deploy`, the container's main process, and its progress file        |
| `workspace_jobs.py`, `controller_status.py` | The commands the CanyonOS API runs in a job container or by `docker exec` |
| `graph.py`                                | Which agents each agent of an upload can call, and where its code asks a person (`asks`), read from its code without running it; `put-workflow` keeps it for `GET .../workflows/<workflow_id>/graph` |
| `job_worker.py`, `kubernetes/commands.py` | On Kubernetes, the CanyonOS API's `core` container: its job queue, and the Kubernetes-only commands it runs |
| `controller/global_controller.py`         | `GlobalController`: config publishing, poll loop, cleanup, teardown      |
| `controller/orchestrator.py`              | The `Orchestrator` Protocol, and `orchestrator_for`                      |
| `controller/canyon_orchestrator.py`       | `CanyonOrchestrator`                                                     |
| `kubernetes/orchestrator.py`, `run_gc.py` | `KubernetesOrchestrator`, and the Global Controller as a pod             |
| `controller/local_controller.py`          | `LocalController`: startup, routing, execution, forwarding, drain        |
| `controller/local_controller_frontend.py` | The gRPC server: admission, deduplication                                |
| `controller/utils/request_cleanup.py`     | Delivered requests' cleanup, run by the Global Controller                |
| `controller/future.py`                    | `Future` and its results                                                 |
| `controller/lazy_values.py`               | The rewrite that lets agent code skip `.value()`                         |
| `controller/proto/`                       | The gRPC definitions                                                     |
| `controller/utils/internal_ca.py`, `internal_tls.py`, `grpc_options.py` | [Internal TLS](#internal-tls): signing, reading a certificate, mTLS channels and ports |
| `controller/` (rest)                      | Governance, Kubernetes probes, the process supervisor, shared config     |

`controller/gateway_headers.py` belongs to the [LLM Gateway](LLM_GATEWAY.md), and
`controller/scaling.py` to [Autoscaling](../guides/SCALING.md).

## Changing the controllers

- The end-to-end suites cover the controllers: a deploy, calls between agents, errors and
  questions to a person. [Testing](../contributing/TESTING.md#end-to-end-tests) says how to
  run them.
- Agent images carry only the files in `_AGENT_FLAT_SOURCES` (`stub_generator.py`) as flat
  modules, plus the `canyonos_core.llm_gateway` package. Those files import from
  `canyonos_core` first and fall back to the flat name; keep both, and give a new import a
  flat copy too.
- A new orchestrator method needs both implementations, and any Redis key the Global
  Controller reads needs a writer on both targets: the Reconciler and the operator.
