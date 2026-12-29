# CanyonOS Core — Architecture

## Process layout

```
CanyonOS API (packages/api), on Docker, through the Docker Engine API:
  start and signal the container, read progress.json and its log, exec
  check / health / agent-logs,
  run put-workflow / remove-workflows / write-group-files in a one-off
  container of the core image that mounts only the workspace volume
                                   │
                                   ▼
┌──────────────────────────── GC container ────────────────────────────┐
│                                                                      │
│  cli.py run-deploy (deploy_runner.py, main process)                  │
│       │ spawns, copies     ──▶ /var/lib/canyonos/progress.json       │
│       │ its output to the      (phase, steps, error, last reload)    │
│       │ log, forwards SIGTERM / SIGINT / SIGHUP                      │
│       ▼                                                              │
│  cli.py deploy ──▶ GlobalController                                  │
│                      │  ProcessSupervisor                            │
│                      ├──▶ reconciler      (subprocess)               │
│                      └──▶ otel_collector  (subprocess, only with     │
│                           otel destinations)                         │
│                                                                      │
│  GC writes telemetry to the CanyonOS API's database                     │
└──────────────────────────────────┬───────────────────────────────────┘
                                   │ host docker.sock / ssh
                                   ▼  (sibling containers, one set per host)
┌──────────────────────── GC's host (localhost) ───────────────────────┐
│                                                                      │
│  ┌────────────────────────────────┐   clients                        │
│  │ canyonos-<p>-endpoint-<id>     │◀─ POST                           │
│  │  core image, gunicorn + Flask  │   /<workflow_id>                 │
│  │  :api_port ─▶ 8080             │   GET  /status/<request_id>      │
│  │  LocalController (routing only)│                                  │
│  └───────────────┬────────────────┘                                  │
│                  ▼                                                   │
│  canyonos-<p>-redis-localhost (the endpoint's Redis: root futures)   │
└──────────────────────────────────────────────────────────────────────┘
┌────────────────────────── machine (host) ────────────────────────────┐
│  <p> = the workflow group, the folder `canyonos deploy` ran from         │
│  canyonos-<p>-redis-<host>    canyonos-<p>-metrics-<host>            │
│         ▲  ▲  ▲                 (machine_metrics_poller)             │
│         │  │  │                                                      │
│  ┌──────┴──┴──┴───────────────┐  ┌────────────────────────────────┐  │
│  │ canyonos-<p>-<agent>-<id>  │  │ canyonos-<p>-<target>-<id>     │  │
│  │  LocalController  :50051   │  │  LocalController  :50051       │  │
│  │  agent code (real class)   │  │  target class + agent stubs    │  │
│  │ llm_gateway 127.0.0.1:8081 │  │  llm_gateway  127.0.0.1:8081   │  │
│  └────────────────────────────┘  └────────────────────────────────┘  │
└──────────────────────────────────────────────────────────────────────┘
```

## GC ⇄ reconciler ⇄ LC

```
      GlobalController                 Redis (primary)                 reconciler
      ────────────────                 ───────────────                 ──────────
  YAML ─▶ write_config_specs ───────▶ agent:<n>:spec
                                       agents:active  ───────────────▶ refresh specs
          set_replicas ─────────────▶ agent:<n>:desired_replicas ───▶ get_desired
          stop() ───────────────────▶ reconciler:stopping (TTL) ────▶ desired = 0
          request_reconcile ──LPUSH─▶ reconciler:wake ─────BRPOP────▶ reconcile()
                                                                         │
                                                  ┌──────────────────────┘
                                                  ▼
                                   remove unwanted / unhealthy ─▶ docker rm -f / terminate EC2
                                   ensure_replicas             ─▶ docker run / EC2 + ssh
                                                  │
                                                  ├─▶ agent_instance:<name>-<id>
                                                  └─▶ routing_table:* ──▶ every machine Redis
                                                                               │
                              LocalController (each container)                 │
                              ────────────────────────────────                 │
                              reads routing_table:*, policy:rules  ◀───────────┘
                              writes controller:<ep>:status
                                     controller:<ep>:metrics  ──▶ GC poll, reconciler health


   GC ◀──── Redis reads ──── LC     (status, metrics, future:*)
   GC ───── Redis writes ───▶ LC    (cleanup locks and deletes a request's keys;
                                     the GC never calls an LC directly)
```

## GC poll tick

```
 run()  (every poll_interval)
  │
  ├─ supervisor.check_and_respawn()          reconciler, otel_collector
  │
  ├─ for each agent_instance  (parallel) ─── _poll_one_replica
  │     │
  │     ├─ GET  controller:<ep>:status       ─▶ status transitions
  │     ├─ SCAN future:*   ──▶ send_telemetry ─▶ Postgres otel_spans, otel_logs
  │     └─ HGETALL controller:<ep>:metrics    ─▶ Postgres otel_metrics (kind=agent)
  │
  ├─ poll_machine_metrics
  │     └─ HGETALL machine:<host>:metrics     ─▶ Postgres otel_metrics (kind=machine)
  │
  └─ _trigger_cleanup                       (its own thread, woken after each tick)
        ├─ SMEMBERS request:completed          (every machine Redis)
        ├─ SREM request:completed              (requests whose futures are gone)
        └─ cleanup_requests, one round trip per machine Redis: a script per delivered request
              ├─ SET request:<id>:locked (1 hour) ─▶ LC drops it from open_requests
              ├─ Keep the root outcome (1 hour)
              └─ DEL futures and request bookkeeping
```

## Request lifecycle (endpoint API)

```
 client                 canyonos-<p>-endpoint-<id>         target replica                  agents
 ──────                 ──────────────────────────         ──────────────                  ──────
 POST /<workflow_id>
   {body} ────────────▶ request_id = new
                        SET request:<id>:context
                        Future(<agent>.<method>, body,
                               parent=None)
                        SET request:<id>:future = <fid>
 ◀──── 202 {request_id}   └─ gRPC Execute ─▶ own LC ─────▶ LC
                                                           ├─ <method>(**body)
                                                           │    stub calls ──────────▶ agent LCs
                                                           │    (Futures, see below) ◀─ results
                                                           ├─ resolve every Future in result
                        LC: HSET future:<fid> ◀ WriteResult┤
                                                           └─ SADD request:completed  (GC cleanup)
 GET /status/<id> ────▶ GET request:<id>:future
                        HGETALL future:<fid>
 ◀──── {status, result | error | question}
```

## Future: origin → executor → origin

```
 ORIGIN container                                          EXECUTOR container
 (endpoint or calling agent)                               (target agent)
 ─────────────────────────                                 ──────────────────

 stub.method(args)
   │
   ├─ HSET future:<id> {service, method, args, parent}  ─▶ origin Redis
   ├─ SADD request:<rid>:futures
   └─ gRPC Execute ──▶ own LC (localhost:50051)
                         │
                         ├─ SET NX execute:<addr>:<id>:accepted   (dedup; a root call:
                         │    execute:<id>:taken + taken_by in the main Redis)
                         ├─ policy:rules check
                         ├─ pick address
                         │    route_to ▸ affinity:<rid> (stateful) ▸ random(routing_table:addresses)
                         ├─ for each Future arg: SADD future:<arg>:consumers ← executor
                         │
                         └─ gRPC Execute {origin, route_to} ──────────▶ LC
                                                                         │ queue → thread pool
                                                                         ├─ HSET future:<id>  ─▶ executor Redis
                                                                         ├─ wait for Future args in executor Redis
                                                                         ├─ agent.method(**args)
                                                                         │     └─ LLM calls ─▶ llm_gateway
                                                                         ├─ HSET result | failed/error,
                                                                         │       finished_at, cpu, gpu
                                                                         │
                         ┌───────────── gRPC WriteResult {full hash} ────┤
                         ▼                                               └─ WriteResult ─▶ each consumer
                       LC: HSET future:<id> ─▶ origin Redis                  of future:<id>
                         └─ re-fan to consumers registered here
   │
 future.value()
   └─ poll future:<id> every 10ms until result | failed ◀─ origin Redis
```

## Future chaining (a Future passed as an argument)

```
 caller:     a = AgentA().f(x)          b = AgentB().g(a)          b.value()

   origin LC ──Execute f──▶ AgentA LC
   origin LC ──Execute g──▶ AgentB LC      (future:a:consumers += AgentB)
                              │
                              └─ g waits for future:a in AgentB's Redis
   AgentA LC ── f done ──WriteResult(a)──▶ origin LC ──fan-out──▶ AgentB LC
                                                                     └─ g runs
   AgentB LC ── g done ──WriteResult(b)──▶ origin LC ─▶ b.value() returns
```

## LLM call

```
 agent code (openai / anthropic / boto3 SDK)
   │  header X-Canyonos-Future-ID   ◀─ context variable: current future (httpx patch / boto3 hook)
   │
   ├─ OpenAI-format, Anthropic
   │    HTTPS_PROXY ─▶ proxy 127.0.0.1:8082 ─▶ http://127.0.0.1:8081/{openai|anthropic} ─┐
   └─ Bedrock                                                                            │
        AWS_ENDPOINT_URL_BEDROCK_RUNTIME ────▶ http://127.0.0.1:8081/bedrock ────────────┤
   ┌─────────────────────────────────────────────────────────────────────────────────────┘
   ▼
 llm_gateway  core.proxy_request
   └─ provider.forward ───────────▶ the host the agent addressed / bedrock-runtime
         │ response (or stream)
         ▼
   hooks.on_response
     └─ HSET future:<id> {gen_ai.request.model, input/output/cache token counts, error_count} ─▶ machine Redis
```

## Telemetry

```
  EMITTERS (machine)                     GC process                          STORED AND SENT
  ──────────────────                     ──────────                          ───────────────

  LC _execute_locally ─┐
  LogHandler (logs) ───┼─▶ future:<id> ──┐
  llm_gateway (tokens) ──┘               │ SCAN each tick
                                         ├──▶ otel_writer ──▶ span and log records ──┐
                                         │     (+ token &                            │
                                         │      server cost)                         │
  LC metrics thread ──▶ controller:<ep>:metrics ──▶ metric records (agent) ──────────┤
                                                                                     │
  metrics poller ─────▶ machine:<host>:metrics ───▶ metric records (machine) ────────┤
                                                                                     ▼
                              postgres_writer ──▶ the CanyonOS API's database
                                                   otel_spans, otel_logs, otel_metrics,
                                                   otel_metric_rollups

                              otel_collector  ──▶ otelcol-otlp on 127.0.0.1:4318
                               (only with            │ a request's spans and logs once,
                                otel destinations)   │ when the request completes
                                                     ▼
                                                   OTLP gRPC  <endpoint>
                                                   OTLP HTTP  <endpoint>/v1/{traces,metrics,logs}
```
