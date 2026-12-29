# Controller

CanyonOS has two controllers, at two scales.

- The **Global Controller** runs once per deploy and owns the workflow group: every workflow
  in it, each agent named `<workflow>.<agent>`. It publishes `workflow_group.yaml`, each
  workflow's config, the policies and each agent's desired replica count to Redis, polls the
  replicas, cleans up finished requests, and keeps the Reconciler (Docker and EC2) and the
  OTel Collector running.
- The **Local Controller** runs inside every agent replica and owns that replica. It
  serves the agent over gRPC, routes the calls the agent makes, and reports the replica's
  health and metrics. The CanyonOS API sends each workflow call straight to a replica
  of the route's agent. See [Request lifecycle](#request-lifecycle).

Neither one starts or removes replicas. That is the orchestrator's job: the
[Reconciler](RECONCILER.md) on Docker and EC2, the [operator](OPERATOR.md) on Kubernetes.

## Where it runs

```text
canyonos CLI
  │ HTTP /v1/workflow-groups, on the API's port (8080)
  ▼
CanyonOS API (canyonos-api)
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
   own: `<project>-canyonos-tls-redis`, `<project>-canyonos-tls-gc`, and
   `canyonos-tls-agent-<CanyonAgent>` for each agent, which goes with the agent.
3. A certificate names the Service names its callers dial (an agent's covers
   `*.<agent>.<namespace>.svc`, every pod of it) and `localhost`. It is valid for a year
   and signed again 30 days before it ends, or when its names or the CA change.
4. Pods read their certificate from their Secret in the same `CANYONOS_TLS_*` variables,
   base64 PEM as on Docker. Redis mounts its Secret. The Secret's version on each pod
   template (`canyonos.canyoncode.ai/tls`) restarts the pods when the certificate
   changes.
5. `<project>-canyonos-tls-client` is the certificate of the project's clients from
   outside it: the operator, which writes replicas and routing to Redis, and the
   CanyonOS API, which gets it with the project's entry in `canyonos-api-projects`.

An operator upgrade turns it on for running projects: it adds the TLS settings to the
`redis.conf` in the Secret `<project>-canyonos-redis`, keeping the password, and Redis
and every pod restart with their certificates. Requests fail for about a minute, until
the CanyonOS API has the client certificate; see
[Upgrading the operator](../guides/KUBERNETES.md#upgrading-the-operator).

## Redis users and passwords

A workflow group's Redis has one user for each kind of client, each with its own
password and only the access it needs. No user can run admin or dangerous commands such
as `CONFIG`, `KEYS` or `FLUSHALL`, except the few a rotation needs, and the `default`
user is off. The `controller` user may also run `INFO`, to watch Redis's memory (see
[Redis memory](#redis-memory)). An agent's code gets its user and password in
`CANYONOS_REDIS_USERNAME` and `CANYONOS_REDIS_PASSWORD`.

`canyonos config rotate-redis-password` gives every user a new password. Redis doesn't
restart: it accepts the new passwords beside the old ones, the containers move to the
new ones, then Redis stops accepting the old ones and closes the connections opened
before. `canyonos status` reports the rotation as `rotating`, `stalled`, `failed` or
`rotated`, and a new one can't start until the running one ends. A workflow group on an
external Redis can't be rotated this way.

### The agent user

The agents run your code as the `agent` user, so it gets the least access:

- It writes only requests' keys, replicas' status, metrics and output, and agents'
  replica failures: `future:*`, `request:*`, `affinity:*`, `execute:*`,
  `telemetry:delivered:*`, `controller:*:status`, `controller:*:metrics`,
  `replica:*:output` and `replica_failures:*`. It can't change routing,
  governance, workflow budgets or scaling.
- It can still write the keys of any request in the workflow group, and any replica's
  status. That includes a request's max cost and its lock, because the LLM gateway in
  the agent's container keeps the budget with this user. So your code can get around a
  request's max cost and a pausing spend rule, as it can without Redis: they are a
  [safety net, not a hard limit](../guides/RUNTIME_CONTRACT.md). All agents of a
  workflow group run code from the same owner, so this is not a boundary between
  customers.
- It reads only those keys and the configuration agents act on: `routing_table:*`,
  `controller:*:draining`, `controller:identity`, `policy:rules`, `governance:config`,
  `governance:spend`, `budget:on_max_cost`, `limits:*`, `llms:config`,
  `llm_prices:models`, `prompts:config` and `router:urls`. It can't read replica records, API key hashes or
  webhook secrets.
- It publishes only to `request:events`.
- It can't run scripts: `EVAL`, `SCRIPT LOAD` and `FUNCTION LOAD` are refused. A
  script that never ends would block Redis for the whole workflow group. The agent user
  can only call (`FCALL`) the functions of the `canyonos` library. These functions do
  the writes that must be atomic, such as a request write that stops once cleanup has
  locked the request, and the budget check before a model call.
- The `canyonos` functions refuse a value over 64 MB (`MAX_VALUE_BYTES` in
  `controller/utils/redis_client.py`) and write nothing. The error starts with `VALUE_TOO_LARGE`.

The Global Controller loads the `canyonos` library as the `controller` user, at start
and before the Reconciler starts a replica on a machine. Redis keeps the library on its
disk. When a Redis comes back without it, the Global Controller loads it again on its
next poll. Until then, a call to a function waits up to 60 seconds.

The `agent` user's access is in `controller/utils/redis_users.py`, and on Kubernetes in
the operator's `redis_acl.go`. Keep the two the same. On Docker and EC2, Redis gets
these rules when it is created and at each password rotation. A Redis created by an
earlier version keeps its earlier rules until you run `canyonos config rotate-redis-password`.
On Kubernetes, the operator rewrites the Redis config when the rules change, so an
existing project gets them too.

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

## Redis outages

A workflow group's Redis can stop for a while: it restarts after a crash, or its pod
moves to another node. Agents wait it out, then reconnect. The settings are in
`controller/utils/redis_client.py`.

- **Timeouts.** Every runtime client, the LLM gateway's included, gives a connect or a
  command 5 seconds (`SOCKET_TIMEOUT_SECONDS`). Without one, a command sent to a Redis
  that moved waits for the kernel to give up, about 15 minutes.
- **Idle connections.** TCP keepalive is on, and a connection idle for 15 seconds is
  pinged before it is used again.
- **Work a caller waits on.** The Local Controller, its gRPC server, `Future` and the
  budget check use patient clients. These retry for up to 180 seconds
  (`OUTAGE_WAIT_SECONDS`), counted from when Redis stopped answering. A call running
  during a shorter outage still finishes. A caller waiting on a result keeps waiting
  until its own timeout.
- **The heartbeat loop.** It never waits: each pass ends at the first command that
  can't reach Redis. A replica fails its liveness check (`/livez`) when no pass has
  finished for 60 seconds (`HEARTBEAT_STUCK_SECONDS`). A pass that ends in a Redis error
  still counts, so an outage alone restarts nothing.
- **Other clients.** The Global Controller and the gateway retry twice, then report the
  error. The gateway then keeps its cost and token writes and sends them again for up to
  5 minutes. See [Missing cost](LLM_GATEWAY.md#missing-cost). `Execute`'s duplicate check gives Redis 1 second, within the sender's 2 second
  forward timeout. When Redis doesn't answer, the call is queued anyway.
- **Never retried.** A refused login, and a pop from a list. A pop that reached Redis but
  lost its answer must not be sent again.
- **Model calls with a budget.** A call that needs a max cost or a pausing spend rule
  checked is refused when Redis stays out past the outage wait. Sending it would spend
  with no check.
- **A failure the caller must hear about.** Writing a call's failure is retried for up to
  180 seconds when Redis refuses it, such as when it is out of memory, as well as when it
  is out. The failure goes to a caller on another replica over gRPC even if Redis never
  takes it. A Redis error in the bookkeeping after a call (metrics, final numbers) is
  logged and never stops the caller from getting the outcome.
- **Heartbeats after an outage.** No replica can report while Redis is down or full. A
  replica judges another's heartbeat only from when it reached Redis again. The
  reconciler counts a heartbeat as stale once it has stayed stale for 3 poll intervals by
  its own clock. See [Health and liveness](RECONCILER.md#health-and-liveness).

## Redis memory

A workflow group's Redis has a memory limit, so it can't grow until its container is
killed. The code is in `controller/utils/redis_memory.py`.

- **The limit.** Redis's `maxmemory` is 300 MB, 60% of its container's 512 MiB, on
  Docker, EC2 and Kubernetes. The rest is headroom for the copy Redis makes when it
  rewrites its AOF. At the limit Redis refuses writes and never evicts a key
  (`noeviction`). The CanyonOS API answers a change it refuses with `503`
  `runtime.redis_full`, or `runtime.redis_disk_failed` when Redis can't write to its
  disk. Persistence stays on.
- **Watching it.** Every poll, the Global Controller reads `INFO memory` and writes
  the hash `redis:memory`. It also records it as the metrics
  `canyonos.redis.memory.used`, `.limit` and `.utilization`. The `controller` user is
  the only one that may run `INFO`.
- **At 80%.** The Global Controller logs a warning and removes data that is already
  stored elsewhere, until Redis is under 75%. It logs again when Redis is back under
  80%. It works on its own thread, so polling and calls go on.
- **At 85%.** The CanyonOS API refuses new calls with `503` and the error
  `runtime.redis_full`: "Redis is 87% full. New calls are refused. Try again in a few
  minutes." Running calls and the calls they make are never refused. The API
  ignores a reading older than 3 polls, so a Global Controller that stopped never
  blocks calls. Each refusal is logged and counted.

What the Global Controller removes, in this order:

1. The result in `request:<request_id>:result` of a request already cleaned up. `GET
   /status` then reads the result from the request's root span in the CanyonOS API's
   database.
2. The input (`args`) of a finished call whose span is already stored.
3. The oldest log lines of a finished call past 100, once stored. They are trimmed from
   its log stream, and the others keep their ids.
4. The model responses a call keeps for a rerun (`future:<id>:model`). They are stored
   nowhere else, so a rerun after this pays for its model calls again.
5. Requests past their deadline. Not done yet: requests have no deadline.

It never removes anything of a request that waits on a person (`request:<id>:waiting`
not empty). It keeps the status, error, times and sizes, and notes what it removed in
the record (`result_dropped`, `args_dropped`, `logs_dropped`) and on the span. It counts
what it removed in `redis:memory` and in the metrics `canyonos.redis.dropped.*`. A span
counts as stored once the Global Controller wrote it to the CanyonOS API's database. On
Kubernetes, which has no such database here, it counts only once its request is
delivered.

A Redis started before this limit existed has none until its container is made again.
On Docker, run `canyonos stop`, then deploy. The Global Controller logs a warning until
then. On Kubernetes, the new operator restarts Redis once to give it the limit.

## Global Controller

On Docker, the CLI never talks to the Global Controller's container. It creates the
container with `docker create`, publishing no port, and talks to the CanyonOS API: the
Bun API in `packages/api`, which runs in `canyonos-api` with the host's Docker socket. `deploy`, `sync`, `stop` and `clean` start the API first, with the
CanyonOS API's database, when it is down, runs another key or image, or was last started
by a CLI before 0.2.5 (`ensure_api` in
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
registers that Redis with it (`PUT /v1/workflow-groups/<workflow_group_id>/registration`)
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

The exception is what the dashboard and the API's other clients read and set of one
workflow: its `requests`, `futures`, `questions`, `metrics`, `monitoring`, `prompts`,
`scaling`, `governance`, `budget`, `history` and `sample-data` routes, under
`/v1/workflow-groups/<workflow_group_id>/workflows/<workflow_id>/`. These take that
workflow group's API key, on Kubernetes too, never the deploy key, and send CORS
headers. All but `futures` and `questions` also pass the dashboard's web port
(`packages/web/Caddyfile`). The three routes the Global
Controller sends the group's telemetry to, `POST
/v1/workflow-groups/<workflow_group_id>/traces`, `/metrics` and `/logs`, take no key and
answer on the API's own port only. So does a workflow's webhook route, which checks
the provider's signature instead; see [Webhooks](../guides/WORKFLOW_CONFIG.md#webhooks).

On Kubernetes, the CLI reaches the same routes through a `kubectl port-forward` to the
same API, which the operator's chart runs as `canyonos-api` with
`CANYONOS_TARGET=kubernetes`. There it checks the caller's kubeconfig token with
Kubernetes instead of the deploy key, creates a CanyonBuild instead of a container, and
runs the commands it needs from Core in its pod's `core` container, from the core image,
which takes them from a queue in the folder both share. See
[Operator](OPERATOR.md#the-canyonos-api-deletion-and-install).

Startup on Docker and EC2:

1. Validate the config and start building the images in the background.
2. Start one Redis and one metrics collector per machine. Publish the config, policies and
   desired replica counts.
3. Start the Reconciler and, when `otel.destinations` names a receiver, the OTel Collector.
   Replicas launch once the images are built.
4. Wait up to 360 seconds for every agent's replicas to report `healthy`, and for the
   Reconciler to put every agent in `routing_table:up`, so a first call to an agent with
   `requires` isn't refused with `DependencyDown`. A launch error or a failed replica
   fails the deploy at once. An agent still starting after 10 seconds is logged by name,
   and again with how long it took (`controller/utils/slow_starts.py`);
   `deploy_progress.py` shows both in the deploy's output. A deploy that adds a workflow
   to a running workflow group waits for its agents the same way.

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

An agent image runs `python canyonos_replica_output.py local_controller.py --port 50051`,
which runs the Local Controller as its child (see [Replica output](#replica-output)).

Startup:

1. Connects to Redis at `CANYONOS_REDIS_HOST` and `CANYONOS_REDIS_PORT`, and loads the
   governance rules, admitting every call if they can't be read.
2. Starts the gRPC server (`start_server`, 8 threads on `[::]:<port>`) and loads the
   routing table.
3. Starts the LLM Gateway on `127.0.0.1:8081` and waits up to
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
   names. The agent it loads now is `loading_agent` in its metrics hash. If one fails, the
   replica prints the traceback and an `AgentStartError:` line with the agent, its error
   and the line of the workflow's code it came from, which becomes the deploy's Root
   Cause. It records the same text in `replica_failures:<agent>`, is marked `failed`,
   kills the gateway and exits. Otherwise the status becomes `healthy`.

Then it takes requests off a queue until the process stops or a drain ends.

On SIGTERM it drains for `CANYONOS_SHUTDOWN_GRACE_SECONDS` (default 10), fails the calls
still running two heartbeats before the deadline with `ReplicaRemovedError`, and sets the
status to `stopped`. See [Draining a replica](RECONCILER.md#draining-a-replica).

On Kubernetes, `controller/health.py` answers the probes from memory, never from Redis.

### Replica output

A replica's stdout and stderr are kept after its container or machine is gone, so a
crashed replica's last lines, its traceback among them, can still be read
(`controller/utils/replica_output.py`).

- The container's first process runs the Local Controller as a child. It passes the
  child's output through unchanged, so `docker logs` and the pod's log read as before.
- Once a second, it appends the new lines to `replica:<replica_id>:output` in the
  replica's Redis. When the child stops, even on a kill it can't catch, it ends what the
  child started, such as its LLM gateway, reads the pipes to their end, sends the last
  lines and exits with the child's exit code.
- At each poll, the Global Controller stores the lines in `otel_logs`, with the
  replica's ID as the service name and `canyonos.log.source` set to `replica_output`,
  and forwards them to the OTel destinations. Only then does it delete them from Redis.
  They follow the retention of every other log line.
- `GET /logs/agents/<agent_id>`, and so `canyonos logs <agent>`, lists in `stopped` the
  last lines of up to 5 replicas that stopped in the last 24 hours. For an agent of a toy
  bundle, on venv or with `deploy_mode: toy`, these are its bundle's replicas, as its
  running ones are. The dashboard's log views leave these lines out: they repeat what the
  calls log.
- On Kubernetes, a replica whose container restarted in place also shows its log from
  before the restart.

With `logs: false` nothing is kept: the container runs the Local Controller directly.

## Request lifecycle

Every call between agents takes this path. A workflow call from the CanyonOS API starts
at step 2, on a replica of the route's agent.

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
   CanyonOS API writes the root future the same way in the main Redis. It sends
   `Execute` to a replica of the route's agent, picked at random from
   `routing_table:addresses`, with the request's `_context` as `baggage.context`
   (`packages/api/src/modules/runtime/runtime.requests.ts`). On `UNAVAILABLE` the API
   tries another replica. On `DEADLINE_EXCEEDED` or `ABORTED` it sends the call to the
   same replica again. Any replica drops a call that a replica already took. With no replica up, the API answers
   `503` `runtime.not_running`. On Docker, the API joins the workflow group's network.
   It calls the replica with a client certificate the workflow group's CA signed.
2. `LocalControllerServicer.Execute` takes a root call in one step on the main Redis
   (`write_unless_locked` with a once key): it writes `taken_by` (its address) and
   `taken_started_at` (its process start time) on the root future, and sets
   `execute:<future_id>:taken`, or `execute:<future_id>:<rerun>:taken` for a send
   with a `rerun` token. A send that finds that key was already taken, by this
   replica or another, and is answered OK without running again. A new send with a
   new `rerun` token has its own key, so a replica takes it again. When the main Redis
   does not answer, Execute returns `ABORTED`. A draining replica refuses a root call
   no replica took with `UNAVAILABLE` ("Replica is draining"), and answers OK for one
   already taken. Other calls are dropped when this replica already accepted them
   (`execute:<address>:<future_id>:accepted`, `SET NX` with a 1-hour expiry), checked
   before a drain refuses them. On the first hop (no `route_to`), it checks governance
   against its snapshot of the rules: a refused call is marked failed and answered
   with `{"refused": ...}`; it is never queued. Anything else goes on the request
   queue.
3. `_process_request` takes the request's `_context` from the call's baggage, or from
   `request:<request_id>:context`, and `_resolve_address` picks an address from the
   routing table (`routing_table:addresses` and `routing_table:stateful`), held in
   memory, skipping replicas marked down. A stateful agent's replica is bound to the
   request in `affinity:<request_id>`, so every later call of that request lands on
   it; a stateless agent's is picked at random each call. A root call runs on the
   replica that received it. A root call another replica passed on writes `taken_by`
   and `taken_started_at` here, on the replica that runs it.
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
- A call to the pseudo-agent named `person` is a question for the person who sent the
  request. The asking replica's Local Controller keeps it. See
  [Answering a question](#answering-a-question).
- The main Redis is the Redis of the Global Controller's machine, which the CanyonOS
  API reads. On one machine and on Kubernetes, it is the replica's own Redis. On
  another machine, it is the address in `CANYONOS_BUDGET_REDIS`. When a root call ends
  on another machine, its replica copies the root future to the main Redis. It skips
  the copy when the Global Controller already ended the request there
  (`request_ended`).
- The CanyonOS API records each request it submits, with its workflow and workflow
  group, in its Postgres table `workflow_requests`. `GET /status` reads it to find the
  request's workflow group. When a request's keys are gone from Redis, or the workflow
  group's Redis can't be read, `GET /status` reads the request's root span from the same
  Postgres. So it does an hour after cleanup, when the request's outcome expires. It
  does so at once for a result over 1 MB, which cleanup does not keep in Redis. Those
  records are pruned with the metrics' rollup retention.
- A workflow group deployed before calls went straight to agents has a replica named
  `endpoint` in its routing table. The API keeps sending that group's calls and answers
  through it until the group is redeployed.

Forwarding failures:

- A forward to an unreachable replica (`UNAVAILABLE`) or one that doesn't accept it within
  2 seconds is retried with backoff, up to 8 times. That replica is skipped for 30 seconds.
  After that the call fails with `SendFailed`.
- A call that a replica took fails with `ReplicaRemovedError` when the caller's replica
  sees one of these at its next heartbeat:
  - The replica left `routing_table:replicas` without draining and stayed out for 3
    heartbeats (15 s by default). Redis was reachable that whole time, and the replica
    sent no new heartbeat. A replica that still sends heartbeats keeps its calls, so a
    routing table written without it for a moment fails nothing.
  - The replica restarted. Each replica sends its process start time with every
    `Execute` answer (`canyonos-started-at` trailing metadata) and in its heartbeat
    (`started_at`, written with every heartbeat). A different start time at the same
    address means a new process.
    This happens on Kubernetes, where a restarted container or a recreated pod keeps
    its address.
  - The replica missed 6 heartbeats (30 s by default) while Redis was reachable. Time
    Redis was down doesn't count, so an outage fails no call. See
    [Redis outages](#redis-outages).

  The caller fails these calls on a small pool of threads, not in its heartbeat loop, so
  a slow caller or Redis never holds up its heartbeat. Each send of a result to a caller
  has a deadline of 210 seconds. The caller also drops its cached channel to a restarted
  replica, so the next call looks up its address again. A replica whose heartbeat is in
  another machine's Redis is checked by its routing entry only.
- The `error_name` values are constants in `canyonos_shared/failure_codes.py`. The
  CanyonOS API's `FAILURE_CODES` (`modules/requests/requests.types.ts`) lists them too,
  and reports any other value as `null`; `bun run copied-values:check` checks the two
  lists match.

### Futures

A future is one call's record: a Redis hash, `future:<future_id>`, that every controller on
the path writes into. Its fields are in `controller/FUTURE_SCHEMA.md`.

- The caller creates it. The executing Local Controller writes the `result` or the failure.
  The [LLM Gateway](LLM_GATEWAY.md#telemetry) adds its telemetry.
- When a request's root call finishes, its ID goes into `request:completed`.
- The Global Controller's cleanup thread collects those, stores their telemetry in the
  CanyonOS API's database and hands it to the OTel Collector
  (`otel_writer.deliver_completed_requests`, a few round trips per machine, all machines at
  once, and a few more per 200 calls of a backlog), then cleans each one up in every machine's Redis itself
  (`controller/utils/request_cleanup.py`), in one round trip per machine.
- The Global Controller marks a request delivered (`telemetry:delivered:<request_id>`)
  only after the CanyonOS API's database stored its spans and logs. While that database
  does not answer, the request stays in Redis and is tried again each cycle. A database
  that refuses the records, rather than not answering, is logged and the request is
  delivered anyway: the same records would be refused again. On Kubernetes there is no
  such database (`DATABASE_URL` is empty) and records go to the collector only.
- A script per request locks it against writes for an hour, keeps its root result and
  replica for an hour, and deletes its other keys. A result over 1 MB is not kept:
  `GET /status` then reads it from the root span in the CanyonOS API's database.
- A stateful agent's replica holds each request it ran a call of (`open_requests` in its
  heartbeat), which keeps its drain waiting, until its metrics thread finds the request's
  `request:<request_id>:locked`.
- A call that finishes after its request was locked stores nothing. Its result is
  dropped, and the call is reported failed to its caller: "Request already finished, so
  this call's result was dropped" (`RequestFinished`). The replica logs a warning and
  counts it in `canyonos.agent.results.dropped` in its metrics hash. A result or failure
  that arrives by `WriteResult` for a locked request is dropped and counted the same way.
- A request whose telemetry is not delivered within 10 minutes, as when the OTel
  Collector is down, does not wait forever, but nothing is removed before it is
  stored. On Docker and EC2, where the Global Controller writes the CanyonOS API's
  database itself, a request whose spans and logs that database already stored is
  cleaned up anyway, with a warning: only the export to the collector is missing.
  While the database does not answer, nothing is lost: the request stays in Redis, one
  warning is logged per outage, and Redis grows until the memory guard frees what is
  already stored ([Redis memory](#redis-memory)). On Kubernetes, where the dashboard
  gets data only through the collector, each call's `args` and `logs` are dropped from
  Redis, and its result and other fields stay until delivery. The orchestrator's
  `telemetry_only_through_collector` says which applies.

### Answering a question

A call to the pseudo-agent named `person` is a question for the person who sent the
request. `input()`, a LangGraph `interrupt()`, an Agents SDK approval and a
[review gate](../guides/RUNTIME_CONTRACT.md#review-gates) all become one (`ask_human`,
or `review` for a gate). The caller's side is in
[Asking the person](../guides/RUNTIME_CONTRACT.md#asking-the-person).

No agent runs it. The Local Controller of the replica that asked keeps the question. It
writes the question's record and its consumer in its own Redis. It pushes the question
on `request:<request_id>:waiting` in the main Redis, as
`{"future_id", "question", "asked_at", "expires_at", "agent", "address"}`.

| Field        | What it holds                                                |
| ------------ | ------------------------------------------------------------ |
| `future_id`  | The asking call's future ID, which is the question's ID      |
| `question`   | The question and its `input_schema`                          |
| `asked_at`   | When it was asked, in epoch milliseconds                     |
| `expires_at` | When the asker stops waiting, in epoch milliseconds          |
| `agent`      | The agent that asked                                         |
| `address`    | The address of the replica that asked, where the answer goes |

- `GET /status/<request_id>` reads this list. A budget question is one whose `question`
  has `reason` `max_cost` or `spend_cap`.
- When a budget question arrives, the asking replica's Local Controller also publishes
  `{"request_id", "status": "waiting_for_approval", "question"}` on the Redis channel
  `request:events` in the main Redis. `question` is shaped like an entry of `/status`'s
  `questions`.
- An answer takes the oldest question off the list. With `?question=<id>` it takes that
  one, removed with `LREM` so two answers at once can't both take it. The API sends the
  answer with `WriteResult` to the question's `address`. That replica returns it to the
  asking agent as the call's result. A question whose replica can't be reached goes back
  on the list, and the API answers `503`.
- To list a workflow's questions, the API reads every `request:*:waiting` list it finds
  with `SCAN`.
- A question past its `expires_at` is no longer waited for. Its entry stays until its
  request finishes.
- When a request ends, its waiting questions are taken off the main Redis. Each asking
  replica gets a failed `WriteResult` with `error_name` `RequestFinished`, as in
  [Time limits](#time-limits).
- A question listed by an `endpoint` replica has no `address`. Its answer goes to that
  replica.

### Time limits

Each request may run for its workflow's max running time, 1 hour by default. Time while
a question waits on a person does not count: `input()`, a review gate, or a budget
approval. Each question waits at most its workflow's max question time, 1 hour by
default, and a review gate its own `timeout_seconds`. All the time a request waits on a
person may add up to its workflow's max waiting time, 7 days by default, which is also
the most a question may wait. A workflow sets these in the `limits:` of its
`policy.yaml` ([Request limits](../guides/RUNTIME_CONTRACT.md#request-limits)).

- The CanyonOS API adds each request to `request:open` when it sends it.
- At each poll, the Global Controller's cleanup thread checks every open request
  (`controller/request_deadlines.py`). A question waits while it is in
  `request:<request_id>:waiting` and its `expires_at` has not passed. The clock is kept in
  `request:<request_id>:clock` on every machine's Redis: `waited_ms` and `waiting`.
- Past a limit, the Global Controller ends the request (`_end_request`). It writes the
  failure of the root call straight into the main Redis, with `error_name`
  `RequestTimedOut` and an error such as `Request ran over 1 hour` or
  `Request waited for an answer for over 7 days`. The root call's hash gets
  `request_ended`, so a result that arrives later does not replace the failure. A
  replica writes a root call's start and outcome with the `write_unless_ended` Redis
  function, which checks `request_ended` and writes in one step. A root call whose
  request ended while it waited in line does not run. The request goes into
  `request:completed`.
- Then the Global Controller takes the request's waiting questions off the main Redis.
  It sends each asking replica a failed `WriteResult` (`RequestFinished`, "Request
  finished before the question was answered"), so each agent that asked stops waiting.
  A send to a replica that is unreachable (`UNAVAILABLE`) is retried, 8 tries in all.
- At each cleanup pass, the Global Controller also checks the replica that took each
  open request's root call (`controller/lost_root_calls.py`). It ends the request with
  `ReplicaRemovedError` when that replica left `routing_table:replicas` for good,
  restarted, or missed 6 heartbeats while its Redis was reachable. These are the same
  rules as for a forwarded call (`LostCalls` in `controller/utils/request_end.py`). The
  error reads `<agent>.<method> stopped before it finished: <why>.` As for a timeout,
  the failure goes straight into the main Redis with `request_ended`, and the request's
  waiting questions fail.
- When the workflow sets `max_reruns`, a lost call runs again instead, until it has run
  `max_reruns` more times. See [Running a call again](#running-a-call-again).
- A call that waits on another call's result (a Future argument, or a Future a root
  call returns) waits up to its workflow's max running time plus 5 minutes. Time the
  request waits on a person does not count there either: the wait reads the request's
  clock, and never times out while a question waits.
- While a request is open, the Global Controller renews the expiry of its keys every
  hour. A long review keeps its data, and so does a request allowed to run over a day.

### Running a call again

A workflow whose `limits:` sets `max_reruns` sends a lost call to another replica instead
of failing it.

- **Who sends it.** The Global Controller sends a lost root call
  (`lost_root_calls.py`, `rerun`). The Local Controller that forwarded a lost child call
  sends that one (`_rerun_lost_call`). Each adds 1 to the call's `reruns` and gives the
  send a `rerun` token. The receiving replica's duplicate check counts the token, so a
  restarted replica at the same address takes the call again.
- **No replica up.** A lost call stays on its lost replica while its agent has no
  other replica, and no new process answers at the lost replica's address. The next pass tries again, until the request's time limit ends it. This
  holds for root calls and child calls.
- **Whether it may.** `request_end.may_run_again` decides it for every lost call: the call
  has run again fewer than `max_reruns` times, and its agent is not stateful. A stateful
  agent's state stayed on the lost replica, so its lost call fails with
  `ReplicaRemovedError`.
- **A drain that times out** leaves a call that may run again unfailed, so its caller
  sends it on (`_fail_unfinished`).
- **Fixed call IDs.** In a workflow with `max_reruns`, a call's ID is a hash of its
  parent, its agent, method and arguments, and how many such calls the parent made
  before (`future.call_id`). It is claimed with `HSETNX`, so two identical calls in
  different processes take different numbers. A run after the first gets the same IDs.
  Other workflows keep random IDs.
- **Reuse.** In a rerun (the context's run token, `get_run`), a call whose ID is already
  recorded for the same agent and method is not written again. Each run claims the
  record with `HSETNX` on its `run:<token>` field, so two identical calls of one run
  never share it.
  - A finished call returns its outcome.
  - A call that failed only because its replica was lost or no replica ran
    (`ReplicaRemovedError`, `NoRunningReplica`) is opened again and sent when it may run
    again. Otherwise it returns that failure.
  - An open call is sent again with its own `rerun` token. A question is taken over.
    Any other call goes to the parent's Local Controller first
    (`_follow_running_call`). The replica that takes a child call records itself on the
    call as `taken_by` and `taken_started_at` (`_note_taken`). The Local Controller
    follows the call there as it does a call it forwarded, and adds itself to the
    call's consumers. While that replica is up, the call is not run again. When its
    check finds that replica lost (`request_end.LostCalls`), the call runs again when it
    may, or fails. A call no replica took yet is sent.
- **Count of runs.** The send carries the call's `reruns`, and the replica that takes
  it records them. So a drain that times out on any machine knows whether the call may
  run again (`_may_run_again`).
- **Questions.** A question taken over replaces its entry in `request:<id>:waiting`,
  matched by `future_id`, in one write. It keeps `asked_at` and `expires_at` and names
  the new replica. When an answer's send to the old replica fails, the CanyonOS API
  looks for the question listed again and sends the answer there.
- **Model calls.** The LLM gateway keeps each response of a call in a workflow with
  `max_reruns` in `future:<id>:model` (`llm_gateway/replay.py`). A rerun that sends the
  same body gets it back without calling the model. The gateway counts each run's model
  calls apart, by the `x-canyonos-run` header. The hash is deleted when the call stores
  its result. It holds at most the workflow's `max_input_mb` of responses. The Global
  Controller drops it when Redis is nearly full ([Redis memory](#redis-memory)).
- **One machine.** Call records and kept responses are in the Redis of the machine
  where the call ran. On a workflow group with several EC2 machines, a rerun on another
  machine finds none of them. It runs every call again and pays for its model calls
  again. It still finishes correctly. Kubernetes and a single machine are not affected.

### Key lifetimes

A workflow group's Redis keeps persistence on, so nothing a request writes may live
forever:

- Every key a request writes expires 24 hours after its first write.
  `write_unless_locked`, the budget's reserve script and the CanyonOS API set it. A later
  write does not extend it, so a call that keeps writing cannot keep its keys alive.
  Only the Global Controller renews it, while the request is open.
- A root call's input over its workflow's max input size, 20 MB by default, is refused
  with 413 before anything else is written. Its id, size, time and reason are kept as
  a failed root call with `error_name` `InputTooLarge`, without the input. A Local
  Controller checks a root call's input again when it admits it.
- A call keeps its newest 1,000 log entries, up to 512 KB, in its log stream
  `future:<future_id>:logs`. Older entries are dropped and counted in `logs_dropped`.
  Adding a line is one stream entry, so it costs the same however long the call runs.
  At each poll the Global Controller stores only the entries written since its last
  poll. The stream entry's id is part of the log row's id, so lines it already stored
  stay in the dashboard after the cap drops them.
- When a replica is removed, the Reconciler (on Kubernetes, the operator) deletes its
  `controller:<host>:<port>:status`, `:metrics` and `:draining` keys, and its
  `agent:<replica_id>:hourly_cost` expires a day later.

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
`controller/FUTURE_SCHEMA.md`. A key that two or more core files use is named in
`canyonos_shared/redis_keys.py`.

| Key                                                               | What it holds                                                   | Lifetime                                           |
| ----------------------------------------------------------------- | --------------------------------------------------------------- | -------------------------------------------------- |
| `agent:<name>:spec`, `agents:active`                              | agent specs, published by the Global Controller                 | rewritten on each config publish                   |
| `agent:<name>:desired_replicas`, `agent_instance:<replica_id>`    | the orchestrator contract above                                 | no expiry                                          |
| `agents:stopped`                                                  | agents stopped through the API, as the dashboard does, which the Global Controller holds at 0 replicas | no expiry; a reload drops removed agents |
| `<file>:config`, `policy:rules`, `llm_prices:models`              | config published to every machine's Redis                       | rewritten on each config publish                   |
| `prompts:config`, `governance:config`, `governance:spend`         | live prompt and governance state, also edited through the API. `governance:spend` is a copy: the CanyonOS API rebuilds it from the span costs in its database every tick ([CONFIG](CONFIG.md)) | no expiry; a config publish keeps API edits to prompts, and only seeds governance for agents it lacks |
| `endpoint:address`, `endpoint:webhooks`                           | the routes and webhooks the CanyonOS API serves, written when the Global Controller applies the config. The hash `endpoint:address` has `routes`: each route's `workflow`, `workflow_id`, `agent`, `method` and its argument names from `functions`. `endpoint:webhooks` is a JSON list of every webhook: its workflow, provider, agent, method, secret, `events` and `url`. The API reads both ([Where callers find it](../guides/RUNTIME_CONTRACT.md#where-callers-find-it)) | deleted once teardown has removed every replica |
| `workflow_group:finishing`                                        | set while the workflow group [finishes](../guides/RUNTIME_CONTRACT.md#finishing-a-workflow-group) its open requests: the CanyonOS API sets it and ends it | deleted when the Global Controller applies a deploy that changed `workflow_group:applied_deploy` |
| `workflow_group:applied_deploy`                                   | a SHA-256 of the files of the deploy the Global Controller last applied (`workflow_group.yaml`, the `.env` files, each workflow's `code` and `config` fingerprints as the CanyonOS API counts them) and its API key hash. A start that applies the same one is a restart and keeps `workflow_group:finishing`. A deploy that changes nothing never reaches the Global Controller | rewritten when a deploy changes it |
| `router:urls`                                                     | each workflow's `router:`, which its LLM gateways ask before each model call | rewritten on each config publish |
| `routing_table:addresses`, `:stateful`, `:replicas`, `:up`        | where each agent's replicas are                                 | kept current by the Reconciler or operator         |
| `controller:<host>:<port>:status`, `:metrics`, `:draining`        | replica status, heartbeat and counters (`canyonos.agent.results.dropped` among them), the agent it loads while it starts (`loading_agent`), drain flag | deleted when the replica is removed; heartbeat every `CANYONOS_POLL_INTERVAL` (5 s) |
| `replica:<replica_id>:output`                                    | a stream of the replica's stdout and stderr lines not stored yet, at most 5,000. The process the agent's container starts runs the Local Controller as a child and appends each line once a second, and the last ones after the child stops, even on a crash ([Replica output](#replica-output)) | the Global Controller deletes each line once the CanyonOS API's database took it; expires 24 h after its last write |
| `replica_failures:<agent>`                                        | the agent's last 50 replica failures, newest first, each `{"at", "replica_id", "reason"}` (`at` in epoch seconds): written by a replica that gives up, and by the Reconciler for one that stopped reporting or ran on another machine; the CanyonOS API reports the last hour | expires a day after its last write |
| `limits:max_input_bytes`, `limits:max_running_seconds`, `limits:max_waiting_seconds`, `limits:max_question_seconds`, `limits:max_reruns` | each workflow's request limits from the `limits:` of its `policy.yaml`, by workflow name, on every machine's Redis | rewritten on each config publish |
| `future:<future_id>`, `:children`, `:consumers`, `:logs`          | one call's record, the replicas waiting on it, and its logs. A root future in the main Redis also has `taken_by` and `taken_started_at`: the address of the replica that took it and that replica's process start time. In a workflow with `max_reruns`, a child call has them too, in the Redis of the machine that runs it | deleted at cleanup; expires 24 h after its first write |
| `future:<future_id>:model`                                        | the model responses a call in a workflow with `max_reruns` keeps for a rerun, with its `request_id` and their `bytes` ([Running a call again](#running-a-call-again)) | deleted when the call stores its result, at cleanup, or when Redis is nearly full; expires 24 h after its first write |
| `request:<request_id>:futures`, `:context`, `:future`, `:waiting` | a request's futures, context, root future and open questions. `:waiting` is in the main Redis. Each entry is `{"future_id", "question", "asked_at", "expires_at", "agent", "address"}`, times in epoch ms. `address` is the asking replica's address, where the answer goes ([Answering a question](#answering-a-question)) | deleted at cleanup; expires 24 h after its first write, renewed while the request is open |
| `request:<request_id>:max_cost`, `:cost`, `:reserved`, `:switched_to`, `:spend_approved` | the request's budget, in the main machine's Redis, which other machines reach at `CANYONOS_BUDGET_REDIS`: its max cost, LLM cost, the most each of its calls in flight can cost (a hash by call, each `<usd> <expires at>`), the model on_max_cost switched it to, and the answer to going past a pausing spend rule | deleted at cleanup; expires 24 h after its first write; a reservation expires after 15 minutes, and so does `:reserved` after its newest one |
| `request:cost_gaps:<workflow>`, `:hosts`                          | in the main machine's Redis, the workflow's model calls whose cost was not fully recorded, by reason, and the hosts the proxy did not check ([LLM Gateway](LLM_GATEWAY.md#missing-cost)) | no expiry |
| `request:written:<id>`                                            | marks one gateway write as done, so a write sent again is not counted twice | 15 minutes |
| `affinity:<request_id>`                                           | the replica each stateful agent of the request is bound to      | deleted at cleanup; expires 24 h after its first write |
| `request:<request_id>:clock`                                      | the request's time spent waiting on a person (`waited_ms`), and `waiting`, written by the Global Controller to every machine's Redis | deleted at cleanup; expires 24 h after its last write |
| `request:<request_id>:result`                                     | the root future's outcome and the replica that ran it, read by the CanyonOS API's `GET /status`. Without its result when it was over 1 MB at cleanup (`result_omitted`), or when the Global Controller removed it to free memory (`result_dropped`, `result_bytes`) | 1 hour                                          |
| `request:<request_id>:locked`                                     | set on every machine by cleanup; while it exists, writes to the request's keys are skipped, a late result is dropped and counted, and a stateful replica stops holding the request | 1 hour |
| `telemetry:delivered:<request_id>`                                | set by the Global Controller once the request's spans and logs are stored; cleanup runs only after it | deleted at cleanup or expires a day after its last write |
| `request:open`                                                    | requests not finished yet, scored by when they were sent, for the [time limits](#time-limits) | removed once the root call has an outcome, or at cleanup |
| `request:completed`                                               | requests whose root call finished                               | removed once no machine holds a future of the request |
| `redis:memory`                                                    | how full Redis is, from the Global Controller every poll: `used`, `max`, `ratio`, `observed_at`, `poll_interval`, and the counters `refused_calls`, `dropped_results`, `dropped_inputs`, `dropped_log_lines`, `dropped_bytes` ([Redis memory](#redis-memory)) | rewritten every poll; the counters are kept |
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

## gRPC service

| Method        | Called by                                                  | Does                                                     |
| ------------- | ---------------------------------------------------------- | -------------------------------------------------------- |
| `Execute`     | the caller's `Future` (local), a Local Controller (remote), the CanyonOS API (a workflow call, to a replica of the route's agent), the Global Controller (a root call sent again) | admits the call and puts it on the request queue |
| `WriteResult` | a Local Controller (to origin or consumer), the CanyonOS API (an answer, to the replica that asked), the Global Controller (a failed question, to the replica that asked) | `HSET future:<future_id>`, then fans out to its consumers |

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
| `controller/canyon_orchestrator.py`       | `CanyonOrchestrator`, with this machine's Redis container; `VenvOrchestrator` |
| `kubernetes/orchestrator.py`, `run_gc.py` | `KubernetesOrchestrator`, and the Global Controller as a pod             |
| `controller/local_controller.py`          | `LocalController`: startup, routing, execution, forwarding, drain        |
| `controller/local_controller_frontend.py` | The gRPC server: admission, deduplication                                |
| `controller/utils/request_cleanup.py`     | Delivered requests' cleanup, run by the Global Controller                |
| `controller/future.py`                    | `Future` and its results                                                 |
| `controller/request_deadlines.py`         | The Global Controller's check of each open request's [time limits](#time-limits) |
| `controller/lost_root_calls.py`           | The Global Controller's check of the replica that took each open request's root call |
| `controller/utils/request_end.py`         | The shared rules for whether a call has ended, for a lost call and for closing a request's questions |
| `controller/utils/human_input.py`         | `ask_human` and `review`, the agent side of [a question](#answering-a-question) |
| `endpoint/__init__.py`                    | The `endpoint:` Redis keys and the route record's builder                |
| `controller/lazy_values.py`               | The rewrite that lets agent code skip `.value()`                         |
| `controller/proto/`                       | The Local Controller's gRPC definition                                   |
| `controller/utils/redis_memory.py`      | [Redis memory](#redis-memory): watching it, and making room in it        |
| `controller/utils/internal_ca.py`, `internal_tls.py`, `grpc_options.py` | [Internal TLS](#internal-tls): signing, reading a certificate, mTLS channels and ports |
| `controller/` (rest)                      | Governance, Kubernetes probes, the process supervisor, shared config     |

`controller/gateway_headers.py` belongs to the [LLM Gateway](LLM_GATEWAY.md), and
`controller/scaling.py` to [Autoscaling](../guides/SCALING.md).

The CanyonOS API's side is in `packages/api/src/modules/runtime/`. It holds the routes,
a call and its status, answers, questions and webhooks, and the gRPC client.

## Changing the controllers

- The end-to-end suites cover the controllers: a deploy, calls between agents, errors and
  questions to a person. They send requests through the CanyonOS API.
  [Testing](../contributing/TESTING.md#end-to-end-tests) says how to run them.
- The `endpoint:` record's keys and shape are in `packages/core/canyonos_core/endpoint/__init__.py`
  and `packages/api/src/modules/registry/registry.contract.ts`. Change both together.
- The API writes a call's records the way core's `Future` does
  (`packages/api/src/modules/runtime/runtime.requests.ts`). It speaks the Local
  Controller's gRPC service from `controller/proto/local_controller.proto`. A change to
  either side touches the other.
- The fields of a waiting question are in `WaitingQuestionSchema`
  (`packages/api/src/modules/runtime/runtime.contract.ts`) and in the Local Controller's
  `_waiting_question`. Change both together.
- Agent images carry only the files in `FLAT_SOURCES` (`canyonos_shared/agent_image.py`)
  as flat modules, plus the `canyonos_core.llm_gateway` and `canyonos_shared` packages.
  Those files import from `canyonos_core` first and fall back to the flat name; keep both,
  and give a new import a flat copy too. A value they share with the rest of core goes in
  `canyonos_shared`, which they import the same way in both.
- A new orchestrator method needs both implementations, and any Redis key the Global
  Controller reads needs a writer on both targets: the Reconciler and the operator.
