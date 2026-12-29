# Feature map

One entry per feature: who owns it, what to reuse, and what must change with it. A change
that moves an owner updates its entry in the same diff.

`bun run feature-map:check` fails when a file, function or class named here is gone.
Settings are written with a colon, such as `max_reruns:`, and aren't checked.

## Deploying a workflow group

- **Does:** builds an image per agent, starts the workflow group, and shows its progress.
- **Reach it:** `canyonos deploy <folder>`, or `PUT /v1/workflow-groups/{workflow_group_id}`.
- **Owner:** `packages/core/canyonos_core/cli.py` runs the deploy, and
  `packages/api/src/modules/workflow-groups/workflow-groups.apply.ts` starts it. On Docker
  and EC2, `CanyonOrchestrator` in
  `packages/core/canyonos_core/controller/canyon_orchestrator.py` starts this machine's
  Redis container.
- **Reuse:** `run_sync` to upload, `DeployProgress` for progress. A new progress line is a
  constant in `packages/core/canyonos_core/deploy_progress.py` that the code logs.
- **Change together:** `packages/core/canyonos_core/kubernetes/commands.py`, which builds in
  the cluster, and every module in `packages/cli/canyonos/targets/`.
- **Read:** `docs/architecture/CONTROLLER.md`
- **E2E:** `tests/e2e/cases/test_1_cli.py`

## Reading and checking config

- **Does:** turns `workflow_group.yaml` and each workflow's config into one config, with
  each `${VAR}` filled in, and names every mistake by file and line.
- **Reach it:** `canyonos validate <folder>`; every deploy and sync also runs it.
- **Owner:** `packages/core/canyonos_core/schema/manifest.py`
- **Reuse:** `read_config` for any YAML, `load_workflow_group_config` for the whole config,
  and the field readers in `packages/core/canyonos_core/schema/_checks.py`.
- **Change together:** `_apply_config` for a setting other processes read,
  `packages/core/canyonos_core/kubernetes/manifests.py` for one the operator acts on, and
  `docs/guides/WORKFLOW_CONFIG.md`.
- **Read:** `docs/architecture/CONFIG.md`
- **E2E:** `tests/e2e/scenarios/test_cli.py`

## Applying changes to a running group

- **Does:** takes an edited config into a running workflow group without a redeploy.
- **Reach it:** `canyonos sync`
- **Owner:** `packages/core/canyonos_core/controller/global_controller.py`, in
  `GlobalController.reload_config`.
- **Reuse:** `parse_config` reads every file before anything changes, and `_apply_config`
  publishes them. Never publish a config file from anywhere else.
- **Change together:** `packages/cli/canyonos/sync.py` and
  `packages/api/src/modules/workflow-groups/workflow-groups.apply.ts`, which wait for the
  outcome.
- **Read:** `docs/architecture/CONFIG.md`
- **E2E:** `tests/e2e/cases/test_8_sync.py`

## Sending a request

- **Does:** takes a call from outside, queues it at a replica, and gives back its result.
- **Reach it:** `canyonos query "..."`, `POST /{workflow_id}`, `GET /status/{request_id}`.
- **Owner:** `packages/api/src/modules/runtime/runtime.requests.ts`
- **Reuse:** `submit_call` for every new request, whoever sends it, and `request_status`.
- **Change together:** `packages/core/canyonos_core/controller/future.py`, whose records the
  API writes the same way, and
  `packages/core/canyonos_core/controller/proto/local_controller.proto`.
- **Read:** `docs/architecture/CONTROLLER.md`
- **E2E:** `tests/e2e/cases/test_2_query.py`

## Calls between agents

- **Does:** runs one agent's call to another and hands back a future for its result.
- **Reach it:** agent code calls another agent's method.
- **Owner:** `packages/core/canyonos_core/controller/local_controller.py` queues, runs and
  forwards calls.
- **Reuse:** `Future` for the call, its ID and its result, and the Local Controller's
  `request_queue:` for running it. Never make call IDs, a queue or a result read-back
  elsewhere. `write_unless_locked` writes a request's keys, so a finished one stays gone.
- **Change together:** `packages/core/canyonos_core/controller/local_controller_frontend.py`,
  which accepts calls, and `packages/core/shared/canyonos_shared/agent_image.py`, which
  lists the files agent images get.
- **Read:** `docs/architecture/CONTROLLER.md`
- **E2E:** `tests/e2e/scenarios/test_call_links.py`

## Rerunning a lost call

- **Does:** runs a call again when its replica is gone, or fails it with the reason.
- **Reach it:** `max_reruns:` under `limits:` in a workflow's `policy.yaml`.
- **Owner:** `packages/core/canyonos_core/controller/lost_root_calls.py` for a request's
  first call, and `packages/core/canyonos_core/controller/local_controller.py` for the rest.
- **Reuse:** `LostCalls.find` in
  `packages/core/canyonos_core/controller/utils/request_end.py` to decide which calls are
  lost, for both owners, `may_run_again` to decide whether one runs again, and
  `stopped_message` for the error. Never read a heartbeat or the routing table to decide
  that a call is lost elsewhere.
- **Change together:** both owners, and `packages/core/canyonos_core/llm_gateway/replay.py`,
  which gives a rerun the model responses it already paid for.
- **Read:** `docs/architecture/CONTROLLER.md`
- **E2E:** `tests/e2e/scenarios/test_rerun.py`

## Scaling an agent

- **Does:** changes how many replicas of an agent run.
- **Reach it:** the dashboard's Scaling page, `scaling.yaml`, or
  `PUT /v1/workflow-groups/{workflow_group_id}/workflows/{workflow_id}/scaling`.
- **Owner:** `packages/core/canyonos_core/controller/scaling.py` decides the count; the
  orchestrator carries it out.
- **Reuse:** `gc.orchestrator.set_replicas`. Never write the desired count yourself.
- **Change together:** `packages/core/canyonos_core/kubernetes/orchestrator.py`, and
  `packages/api/src/modules/scaling/scaling.types.ts`, which holds the same policy rules as
  `policy_error`.
- **Read:** `docs/architecture/RECONCILER.md`
- **E2E:** `tests/e2e/cases/test_4_actions.py`

## Starting and removing replicas

- **Does:** keeps each agent at its desired number of healthy replicas, and tells every
  machine where they are.
- **Reach it:** any deploy, scale, crash or stop.
- **Owner:** `packages/core/canyonos_core/reconciler/reconciler.py`
- **Reuse:** `request_reconcile` to ask for a pass, `list_replicas` to read them,
  `publish_routing_snapshot` for routes, and `runtime` for the containers themselves.
- **Change together:** `packages/core/canyonos_core/controller/replica_contract.json` and
  `packages/operator/internal/redisstate/writer.go`, which writes the same records on
  Kubernetes.
- **Read:** `docs/architecture/RECONCILER.md`
- **E2E:** `tests/e2e/cases/test_4_actions.py`

## Cloud machines

- **Does:** starts, checks and terminates the machines a workflow group's config declares.
- **Reach it:** `provider:` with an `ec2-pool:` or `ec2-assign:` section.
- **Owner:** `packages/core/canyonos_core/reconciler/machine_provisioner.py`; each cloud's own
  steps are in `packages/core/canyonos_core/reconciler/providers/`.
- **Reuse:** `providers.get`, `providers.schema`, `providers.on_this_machine`. Never name a
  provider outside that folder.
- **Change together:** `packages/core/canyonos_core/reconciler/providers/README.md` for a new
  provider function.
- **Read:** `docs/guides/EC2.md`
- **E2E:** `tests/e2e/ec2_pool.sh`, by hand.

## Governance rules

- **Does:** refuses a call, holds it for review, or switches its model.
- **Reach it:** the dashboard's Governance page, `policy.yaml`, `governance.yaml`, or
  `PUT /v1/workflow-groups/{workflow_group_id}/workflows/{workflow_id}/governance/agents/{agent_id}`.
- **Owner:** `packages/core/canyonos_core/controller/governance.py` makes every decision.
- **Reuse:** `refuse_call`, `review_for`, `model_for`, `workflow_limit`. The callers only
  act on the answer.
- **Change together:** `packages/api/src/modules/governance/governance.types.ts`, which
  checks the same rules.
- **Read:** `docs/architecture/CONTROLLER.md`
- **E2E:** `tests/e2e/scenarios/test_governance.py`

## Questions to a person

- **Does:** pauses a request until the person who sent it, or a reviewer, answers.
- **Reach it:** `input()` or a framework's own approval in agent code; answers go to
  `POST /v1/workflow-groups/{workflow_group_id}/workflows/{workflow_id}/requests/{request_id}/answers`.
- **Owner:** `packages/core/canyonos_core/controller/utils/human_input.py`
- **Reuse:** `ask_human`, `ask_approval`, and `take_waiting_questions` to close a request's
  questions. Hook the call the framework already has; never add one for agent code to make.
- **Change together:** `_waiting_question` and
  `packages/api/src/modules/runtime/runtime.contract.ts`, which share a question's fields.
- **Read:** `docs/architecture/CONTROLLER.md`
- **E2E:** `tests/e2e/scenarios/test_human_input.py`

## Model calls

- **Does:** passes each model call to its provider and records its tokens and cost.
- **Reach it:** any model call in agent code; `llms.yaml` sets which models it may use.
- **Owner:** `packages/core/canyonos_core/llm_gateway/core.py`, in `proxy_request`.
- **Reuse:** `build_registry` for providers, `token_prices` for prices.
- **Change together:** for a new provider,
  `packages/core/canyonos_core/llm_gateway/hooks.py` and
  `packages/core/canyonos_core/llm_gateway/pricing.py`.
- **Read:** `docs/architecture/LLM_GATEWAY.md`
- **E2E:** `tests/e2e/cases/test_7_gateway.py`

## Spend limits

- **Does:** stops, asks about, or moves to a cheaper model a request that reaches its max
  cost.
- **Reach it:** the dashboard's Budget page, or `max_cost_per_request:` and `on_max_cost:`
  in `llms.yaml`.
- **Owner:** `packages/core/canyonos_core/llm_gateway/budget.py`
- **Reuse:** `Budget.reserve` before a call and `Budget.settle` after it; `worst_case_cost`
  for the most a call can cost.
- **Change together:** `_spend_cap_and_max_cost_refusal`, and
  `packages/api/src/modules/budget/budget.service.ts`.
- **Read:** `docs/architecture/LLM_GATEWAY.md`
- **E2E:** `tests/e2e/scenarios/test_governance.py`

## Model router

- **Does:** asks a workflow's own router which model and provider a call goes to.
- **Reach it:** `router:` in `workflow_config.yaml`.
- **Owner:** `packages/core/canyonos_core/llm_gateway/routing.py`
- **Reuse:** `ask_router` for a pick, `tell_routers` to register a workflow group.
- **Change together:** `packages/cli/canyonos/routers.py`, which reads the same URL.
- **Read:** `docs/architecture/LLM_GATEWAY.md`
- **E2E:** `tests/e2e/scenarios/test_router.py`

## Prompts

- **Does:** sends the live version of a prompt with each model call.
- **Reach it:** the dashboard's Prompts page, `prompts.yaml`, or
  `PUT /v1/workflow-groups/{workflow_group_id}/workflows/{workflow_id}/prompts/{name}/live`.
- **Owner:** `packages/core/canyonos_core/llm_gateway/prompts.py` applies them, and
  `packages/api/src/modules/prompts/prompts.service.ts` stores and publishes the versions.
- **Reuse:** `write_prompts` to store and publish a change. The file only seeds what the API
  stores.
- **Change together:** `_live_prompts`, which checks the file, and `_sync_api_edits`, which
  copies an edit to every machine.
- **Read:** `docs/architecture/LLM_GATEWAY.md`
- **E2E:** `tests/e2e/cases/test_5_prompts.py`

## Traces

- **Does:** stores each finished call as a span, and sends it to outside receivers.
- **Reach it:** the dashboard's request pages; `otel:` in `workflow_group.yaml`.
- **Owner:** `packages/core/canyonos_core/controller/utils/otel_writer.py`
- **Reuse:** `send_telemetry` and `deliver_completed_requests`. A new span field goes in
  `_span_row`.
- **Change together:** `span_record`, and
  `packages/api/src/modules/telemetry/telemetry.schema.ts` for a new column.
- **Read:** `docs/architecture/OTEL_COLLECTOR.md`
- **E2E:** `tests/e2e/cases/test_3_api.py`

## Metrics

- **Does:** stores samples of each replica, machine and Redis.
- **Reach it:** the dashboard's Metrics and Monitoring pages.
- **Owner:** `packages/core/canyonos_core/schema/otel_metrics.py` lists every metric, and
  `packages/core/canyonos_core/controller/utils/postgres_writer.py` stores them.
- **Reuse:** `store_metrics`. A metric missing from the list is dropped without an error.
- **Change together:** `packages/core/canyonos_core/kubernetes/orchestrator.py`, which samples
  pods.
- **Read:** `docs/architecture/MACHINE_METRICS_POLLER.md`
- **E2E:** `tests/e2e/scenarios/test_external_database.py`

## Logs

- **Does:** keeps the lines each call logs, and each replica's output.
- **Reach it:** the dashboard's Logs page, `canyonos logs`.
- **Owner:** `packages/core/canyonos_core/controller/utils/log_handler.py` for a call's lines,
  and `store_replica_output` for a replica's.
- **Reuse:** `append_log_entry` or `log_commands`, which keep a call's log within its limit.
- **Change together:** `packages/core/canyonos_core/controller/utils/log_entry.py`, whose
  failure entries must not repeat a line the handler wrote.
- **Read:** `docs/architecture/CONTROLLER.md`
- **E2E:** `tests/e2e/scenarios/test_logs.py`

## Redis memory

- **Does:** makes room in a workflow group's Redis before it fills up.
- **Reach it:** nothing to set; the API refuses new calls with 503 while Redis is too full.
- **Owner:** `packages/core/canyonos_core/controller/utils/redis_memory.py`
- **Reuse:** `RedisMemoryGuard.make_room`; a new kind of data to drop is one more step in it.
- **Change together:** `packages/api/src/modules/runtime/runtime.requests.ts`, which refuses
  calls at the same `REFUSE_RATIO`, `packages/api/src/modules/core/redis.ts`, which answers a
  write a full Redis refuses with the same error code, and the counters in
  `packages/core/canyonos_core/schema/otel_metrics.py`.
- **Read:** `docs/architecture/CONTROLLER.md`
- **E2E:** `tests/e2e/cases/test_9_redis_memory.py`

## Webhooks

- **Does:** checks a provider's signed event and queues it as a request.
- **Reach it:** `webhooks:` under `endpoint:`, and
  `POST /v1/workflow-groups/{workflow_group_id}/workflows/{workflow_id}/webhooks/{provider}`.
- **Owner:** `packages/api/src/modules/runtime/runtime.webhook-providers.ts`
- **Reuse:** `WEBHOOK_PROVIDERS` for a provider's checks, then `submit_call`.
- **Change together:** the provider names in `packages/core/canyonos_core/schema/manifest.py`.
- **Read:** `docs/guides/WORKFLOW_CONFIG.md`
- **E2E:** `tests/e2e/scenarios/test_webhooks.py`

## Running on Kubernetes

- **Does:** runs a workflow group's agents as pods the operator keeps up.
- **Reach it:** `target: kubernetes`
- **Owner:** `packages/core/canyonos_core/kubernetes/orchestrator.py`, and `packages/operator/`
  for the pods.
- **Reuse:** the `Orchestrator` methods. Kubernetes steps stay in `kubernetes/`.
- **Change together:** `packages/core/canyonos_core/kubernetes/manifests.py` with the
  operator's types, and `packages/operator/internal/redisstate/writer.go` with any Redis
  record the Global Controller reads.
- **Read:** `docs/architecture/OPERATOR.md`
- **E2E:** `scripts/kind/e2e.sh`

## Running without Docker

- **Does:** runs each workflow as one process on this machine.
- **Reach it:** `target: venv`
- **Owner:** `packages/core/canyonos_core/reconciler/venv_runtime.py`
- **Reuse:** the `Runtime` functions, reached through `runtime`, and `VenvOrchestrator`.
- **Change together:** `packages/core/canyonos_core/reconciler/docker_runtime.py`, for a new
  runtime function.
- **Read:** `docs/architecture/RECONCILER.md`
- **E2E:** `tests/e2e/venv.sh`

## Stopping and cleaning up

- **Does:** drains and removes a workflow group's replicas, machines and containers.
- **Reach it:** `canyonos stop`, `canyonos clean`.
- **Owner:** `packages/cli/canyonos/stop.py` and `packages/cli/canyonos/clean.py`; core's part
  is `remove_all_replicas` and `stop_support_services` in
  `packages/core/canyonos_core/controller/canyon_orchestrator.py`.
- **Reuse:** `stop_workflow_group` for one workflow group. A new container, volume or network
  carries the workflow group's label, so a stop finds it.
- **Change together:** the `stop` and `clean` of every module in
  `packages/cli/canyonos/targets/`.
- **Read:** `docs/architecture/RECONCILER.md`
- **E2E:** `tests/e2e/scenarios/test_stop_and_clean.py`

## Unexpected errors

- **Does:** turns an error no code expects into its cause, what to do about it and a
  `canyonos feedback` command that reports it.
- **Reach it:** any `canyonos` command that crashes, or a 500 from the CanyonOS API.
- **Owner:** `packages/cli/canyonos/crash.py` for the CLI and
  `packages/api/src/modules/core/errors.ts` for the API.
- **Reuse:** `translate_errors` for a library's error that has a known fix, and `causes` to
  look under the error Drizzle throws. In the CLI, raise a `CommandError` instead.
- **Change together:** `feedback_command` in `packages/cli/canyonos/ui.py`, which finds the
  command only at the end of a message, on a line of its own.
- **Read:** `docs/guides/CLI.md`
- **E2E:** `packages/cli/tests/e2e/test_unexpected_error.py`
