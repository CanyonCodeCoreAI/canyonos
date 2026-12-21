# OTel Collector

The Global Controller stores CanyonOS traces, metrics and logs in the CanyonOS API's
database itself. The OpenTelemetry Collector sends the same telemetry to the other
receivers in [`otel.destinations`](../guides/WORKFLOW_CONFIG.md#oteldestinations). It
runs only when there is at least one.

## How it fits

```mermaid
flowchart LR
    MP["Machine metrics poller"] --> R["Redis (replicas, machines)"]
    R --> GC["Global Controller"]
    GC --> PG[("CanyonOS API's database")]
    GC -->|OTLP on 127.0.0.1:4318| C["OTel Collector"]
    C --> U["Your OTLP endpoints"]
    C -->|Kubernetes| D["CanyonOS API"]
```

The collector is the `otelcol-otlp` binary in the Global Controller's image, started and
restarted by its `ProcessSupervisor`. Replica and machine telemetry (`future:*`,
controller metrics, the [machine metrics poller](MACHINE_METRICS_POLLER.md)'s
`machine:*:metrics`) is written to Redis by the other components.

## How it works

1. Every poll, the Global Controller reads the telemetry from Redis and shapes each
   span, log and metric sample into a record of the CanyonOS API's tables.
2. It inserts the records into Postgres. A span already stored is left as it is, and a
   stored log only gains a service name it was missing, so reading the same future
   twice adds nothing. Each metric sample is also added to
   its five-minute rollup in the same transaction.
3. It posts the same records to the collector as OTLP JSON, and the collector sends
   them to every destination.

A request's spans and logs go to the collector once, when the request completes.
Metrics and the Global Controller's own logs go as they are read.

## Failure model

- The Global Controller runs without the database. If it does not answer after three
  tries, the Global Controller logs it once, skips the writes and tries again 30 seconds
  later. That telemetry is not stored. Cleanup and the collector carry on.
- If the collector does not take a batch after three tries, the Global Controller logs
  it. A request's spans and logs stay in Redis and go again on the next cycle. Metrics
  and the Global Controller's own logs are not sent again.
- A request can reach a destination twice. The CanyonOS API stores a span or log it
  already has only once.
- The collector retries a destination that fails, with its own defaults.
- A collector that exits is restarted by the `ProcessSupervisor`.

## Destinations and the CanyonOS API

The Global Controller builds the collector's config from the list in three steps:

1. Take `otel.destinations` from `workflow_group.yaml`, with `${VAR}` expanded, and
   drop any that points at the local CanyonOS API (`http://canyonos-api:8080`, or
   `http://canyonos-dashboard-api:8080`, its name before 0.2.5, until v0.2.6).
2. Drop destinations the orchestrator says the Global Controller cannot reach: on
   Kubernetes, those on `host.docker.internal`, since a cluster has no way back to the
   laptop.
3. If `CANYONOS_API_OTLP_ENDPOINT` is set (the operator sets it to the cluster's
   CanyonOS API), add a `canyonos-api` destination. Until v0.2.6 the Global Controller
   also reads it as `CANYONOS_DASHBOARD_OTLP_ENDPOINT`, its name before 0.2.5. On
   Kubernetes this is how telemetry reaches the CanyonOS API, which ingests the three
   signals at `POST
   /v1/workflow-groups/<workflow_group_id>/traces`, `/metrics` and `/logs`, with no key,
   and stores only what carries that workflow group's ID. The Global Controller writes
   to the CanyonOS API's database itself only when `DATABASE_URL` names
   one; the operator sets it empty, so on Kubernetes telemetry reaches the API only this
   way.

A config reload that changes the destinations rewrites the config and restarts the
collector. With no destinations left, it stops.

## Code

Paths are under `packages/core/canyonos_core/`.

| Path                                  | What it holds                                         |
| ------------------------------------- | ----------------------------------------------------- |
| `controller/utils/otel_writer.py`     | Reads telemetry from Redis and prices model calls     |
| `controller/utils/postgres_writer.py` | Shapes the records and writes them to Postgres        |
| `controller/utils/otel_collector.py`  | The collector's config, its process, the OTLP posts   |
| `schema/otel_metrics.py`              | Each metric's OTel name and unit                      |
| `schema/otel_destinations.py`         | Destination rules shared by the config schema         |

## Changing it

- New span field: write it in `otel_writer.py`. It lands in the record's attributes
  with no other change.
- New log field: add it to the log entry's `Attributes`. Only those reach the record.
- New machine or agent metric: add its name and unit in `schema/otel_metrics.py`.
- New destination option: change `schema/otel_destinations.py` and map it in
  `otel_collector.py`.
