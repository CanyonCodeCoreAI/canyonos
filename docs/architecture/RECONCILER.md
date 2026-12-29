# Reconciler

On Docker and EC2, the Reconciler makes the replica counts in Redis come true. It starts
and stops machines and replicas until each agent runs what Redis says, drains the ones no
longer wanted, and publishes the routing table that calls follow.
On Kubernetes, the [operator](OPERATOR.md) does this work.

Because of it, scaling or replacing a replica is a Redis write and a wake signal. No
caller ever waits on Docker or EC2.

## How it fits

```mermaid
flowchart LR
    GC[Global Controller] -->|desired counts, wake signal| R[(Redis)]
    GC -->|spawns and respawns| RC[Reconciler]
    RC <-->|read desired, write records| R
    RC -->|docker run, remove| M[Machines]
    RC -->|routing, up agents| MR[(Machine Redis)]
    LC[Replica Local Controller] -->|heartbeat| MR
    RC -->|reads heartbeat| MR
```

## How it works

- **Level-triggered.** Every pass compares the desired counts with the
  `agent_instance:*` records and acts on the difference, never on the event that woke
  it. A lost signal or a crash mid-pass costs latency, not correctness, and a periodic
  sweep converges even if every signal is lost.
- **The queue carries wake signals only:** an agent name or `"*"`, never "add 2". The
  count is already durable, and a re-delivered delta would skew it for good. One
  worker runs every reconcile, so two cannot race on one agent.
- **The workflow configs are the source of truth.** Startup and every reload write each
  agent's starting count, its workflow's `min_replicas` or 1 without a policy, over the
  desired count in Redis, except an agent stopped through the API or an autoscaled
  agent that already runs, which keeps its count.
- **Each pass removes, then fills.** A replica that is no longer wanted drains before
  it is removed. An unhealthy replica is removed at once, unless it stopped itself
  and its container is still exiting: that one is removed once it has exited. A
  replica draining itself on SIGTERM counts as draining, so its replacement starts at
  once, and is removed once it has exited (see [On SIGTERM](#on-sigterm)).
- **Scale-down drains the newest.** Replicas are sorted by `created_at`, so going from
  5 to 2 keeps the two oldest. A draining replica no longer counts, so its replacement
  starts in the same pass.
- **New code or a new `.env` rolls out one replica at a time.** Each agent's published
  spec carries its workflow's code version, a hash of its code and `.env`, and each
  replica records the version it started from. While an agent has replicas on other code, it runs one extra replica,
  and an old one drains only once every new one is up, one that isn't up first, so it
  never has fewer replicas up than desired. New code that never comes up leaves the old
  replicas serving. A scale-down meanwhile keeps the oldest old replicas, up to the
  desired count, and new ones only for the rest and the extra one. With a machine per
  replica, no machine with a replica on it is terminated until the last old replica
  is gone.

A pass wakes on one of three triggers: `"*"` on `reconciler:wake` (config reload, full
pass), agent names on `reconciler:wake` (a pass over those agents), or the sweep
interval (`poll_interval`, full pass). A burst of signals is one pass.

A full pass does this:

1. Adopts the agent specs the Global Controller published, drops dead machines, and
   restarts a dead Redis on each other machine that is up and a dead metrics collector
   on every machine.
2. Removes or drains replicas that are unwanted, unhealthy, unfinished or next to move
   to new code.
3. Publishes which agents are up.
4. Starts missing machines, terminates surplus ones, and launches missing replicas once
   `reconciler:images_ready` is set.

Each machine has a `machine_record:{launch_id}`, saved before the provider starts it, so
it can always be found and terminated. A new replica goes to the least loaded machine of
its provider. A launch is recorded before it starts, and `address` is written last, so a
half-started replica is removed on the next pass, never left running and forgotten.

## Redis schema

| Key                                                 | Written by                                                    | Read by                                       |
| --------------------------------------------------- | ------------------------------------------------------------- | --------------------------------------------- |
| `agent_instance:{replica_id}`                       | Reconciler, `address` last; `draining_at` when a drain starts | Reconciler, Global Controller                 |
| `machine_record:{launch_id}`                        | Reconciler, before the machine starts; `private_host` after   | Reconciler                                    |
| `routing_table:agents` / `:addresses` / `:stateful` | Reconciler, on every machine's Redis, draining ones left out  | routing clients                               |
| `routing_table:replicas`                            | Reconciler, every replica with a record, draining included    | Local Controller                              |
| `routing_table:up`                                  | Reconciler, every pass, on every machine's Redis              | governance, CanyonOS API, Global Controller   |
| `controller:{address}:metrics`                      | the replica's Local Controller (the heartbeat)                | Global Controller, Reconciler                 |
| `controller:{address}:status`                       | the replica's Local Controller                                | Global Controller, Reconciler (`up` only)     |
| `controller:{address}:draining`                     | Reconciler, the removal time                                  | the replica's Local Controller                |

The full list of Reconciler keys is in `reconciler/state.py`, `canyonos_shared/routing.py`
and `canyonos_shared/redis_keys.py`.

Desired state and records live on the primary Redis. `controller:*` and `routing_table:*`
live on each machine's own Redis. The records, and the env each replica starts with,
follow core's replica contract, `controller/replica_contract.json`, which
`tests/e2e/replica_contract.py` checks on Docker and Kubernetes; see
[The Redis contract](OPERATOR.md#the-redis-contract). The controllers' own
keys are in [Controller](CONTROLLER.md#redis-keys).

## Process layout

The Reconciler is a separate OS process, not a thread. Provisioning is slow, blocking and
failure-prone (Docker, SSH, EC2), and must not stall the Global Controller's health
polling. The Global Controller's process supervisor spawns it, respawns it on every poll
tick unless the controller is stopping, and stops it last. The Reconciler writes
`reconciler:heartbeat` at the start of every pass; when it is 15 minutes old, the Global
Controller kills the Reconciler and starts it again. At startup the Reconciler clears
`reconciler:launch_errors` and `:machine_errors`, and the deploy reads launch errors only
after its first heartbeat.

Only the Reconciler creates or removes a replica's container, and only it starts or
terminates a machine.

## Health and liveness

A replica is alive while it keeps writing a heartbeat.

- **What it is.** The `controller:{address}:metrics` hash. The replica's Local Controller
  rewrites it every `CANYONOS_POLL_INTERVAL` seconds (5 by default), with an
  `observed_at` timestamp.
- **Who reads it.** The Reconciler, every pass. The Global Controller reads the same hash
  to poll metrics.
- **Why not the status key.** `controller:{address}:status` reads `healthy` from startup,
  has no TTL, and is only set to `stopped` on a graceful exit. A killed container reads
  `healthy` forever.
- **When a replica is dead.** When its address does not accept a TCP connection, or its
  `observed_at` is older than 3 times `poll_interval` and has stayed that way for 3 times
  `poll_interval` by the reconciler's clock. Both checks must pass. The second wait
  covers a Redis outage: no replica can report then, so every heartbeat is old until
  its replica writes the next one.
- **Startup grace.** A replica that has not written a heartbeat yet is forgiven for
  `max(30, 3 * poll_interval)` seconds from `created_at`. One whose container exits
  sooner is still replaced on the next pass, which logs the last lines of its container's
  log first, as for an `unhealthy` one.
- **A Redis read error is not unhealthy.** An outage says nothing about the replica.

A dead replica is removed at once, with no drain, and a replacement starts in the same
pass, unless it stopped itself and its container is still exiting (see
[On SIGTERM](#on-sigterm)): that one is removed once it has exited. One that reports
`stopped` exited cleanly, so it is logged as `stopped`; any other is logged as
`unhealthy`, with the last lines of its container's log and its failure recorded for the
CanyonOS API. A replica is counted as up in `routing_table:up` when it is not draining,
reports `healthy` and has a fresh heartbeat.

## Draining a replica

A drain stops new work and waits for the work in flight: mark the replica, wait until it
is idle, then remove it.

```mermaid
sequenceDiagram
    participant RC as Reconciler
    participant R as Primary Redis
    participant MR as Replica's machine Redis
    participant L as Replica (Local Controller)

    RC->>R: HSET agent_instance draining_at
    RC->>MR: SET controller:address:draining = removal time
    L->>MR: GET draining, then refuse new calls
    L->>MR: heartbeat with canyonos.agent.draining=1 and open work counts
    RC->>MR: HGETALL controller:address:metrics
    Note over RC: idle, or 180 s since draining_at
    RC->>RC: remove container, delete record, republish routing
```

- Marking writes `draining_at` once and the removal time every pass, so a failed write
  is retried. Routing leaves out any replica with `draining_at`.
- A replica is idle when it has seen the flag and has nothing queued, running, bound to
  it, or waiting to send.
- The limit is 180 s (`DRAIN_TIMEOUT_SECONDS`). A call still waiting then is failed.
- Once started, a drain runs to the end even if the replica is wanted again.
- A drain removes the replica, never its machine.

### On SIGTERM

A replica also starts the same drain when it receives SIGTERM, with no Reconciler
involved. Docker sends it on `docker stop`, Kubernetes when it rolls or scales down a pod.

`CANYONOS_SHUTDOWN_GRACE_SECONDS` tells the replica how long it has. The Reconciler
starts containers with a matching `--stop-timeout` of 180 s, and the operator sets it
from the pod's grace period. The replica drains until idle or until that time, then exits.
It reports `stopped` and closes its port before its process ends.

On Docker and EC2, from its first heartbeat after SIGTERM, while it still drains, it
reports `canyonos.agent.draining=1`, but its record has no `draining_at`, which every
drain the Reconciler starts writes first. The
Reconciler's next pass marks the record with `draining_at` and `draining_itself`, so
routing leaves the replica out and its replacement starts at once. It then leaves the
container to finish its drain and exit, and only then removes it, logged as `stopped`.
`docker rm -f` would kill it mid-drain or mid-exit. One still running 180 s after it was
marked is removed anyway. A launch clears the heartbeat left at its address, so a new
replica is never taken for an old one draining itself.

On spot machines, set the operator's `maxDrainSeconds` below the cloud's notice before it
takes a machine back (for example 90 on AWS, which gives 120). The operator then gives
each agent replica a shorter drain, counted from the pod's deletion. The replica fails
its unfinished calls and exits before the machine stops. The pod's grace period does
not change. The cap counts from the pod's deletion, which on a spot notice something on
the cluster, such as a node termination handler or the autoscaler's drain, must issue:
CanyonOS does not delete the pod itself.

## Teardown

A stop is a drain of everything, converged through the loop, so the Reconciler is never
fighting the process tearing the fleet down. In order:

1. The Global Controller sets `reconciler:stopping` and wakes the Reconciler. It renews
   the flag every second, because it expires after 60 s.
2. While the flag is set, each pass drains every replica and terminates each machine
   once no replica is left on it, the last machine after the others. It never fills. The
   provider is told which machine is the last, and frees what they shared: on EC2, the
   key pair they launched with.
3. The Global Controller waits up to 240 s for every `agent_instance:*` and
   `machine_record:*` to go.
4. It stops the Reconciler, then clears the flag, then removes Redis if all of that
   succeeded.

The flag expires so that a controller killed mid-stop cannot hold the next run at zero.
Startup also clears it. The Global Controller's side is in [Controller](CONTROLLER.md).

## Config and spec handoff

Both processes resolve the config the same way: parse each file's YAML, then expand
`${VAR}` from the `.env` beside it (`load_workflow_group_config`). The `agents:` list does not get read twice. The Global
Controller publishes each spec as JSON, then the name list last, and the Reconciler
adopts them every pass, so a reload needs no signal handler there.

## Code

| Path                                        | What it holds                                              |
| ------------------------------------------- | ---------------------------------------------------------- |
| `reconciler/reconciler.py`                  | The loop, one pass, removal, drain steps, health           |
| `reconciler/replica_provisioner.py`         | Launching replicas, the drain, unfinished launches         |
| `reconciler/machine_provisioner.py`         | Machine records: start missing, find dead and surplus      |
| `reconciler/state.py`                       | Desired counts, wake queue, code versions, stopping flags  |

## Changing it

A change to the Redis records or a replica's env must keep
`controller/replica_contract.json` and the operator's writer
(`internal/redisstate/writer.go`) in step; see
[The Redis contract](OPERATOR.md#the-redis-contract).
