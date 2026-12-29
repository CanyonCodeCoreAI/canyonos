# `future:{future_id}` Redis hash schema

Both directions (origin -> executor request, executor -> origin completion
callback) send the future's full hash. Whichever machine last wrote a field
wins for most fields (e.g. `args` as re-serialized by the executor) -- the
one exception is `created_at`, which only the origin ever writes, so it
always reflects the future's true submission time.

Fields currently written into `future:{future_id}`, and where:

| Field                      | Written by |
|----------------------------|------------|
| `id`                       | `future.py` (`Future.__init__`), `local_controller.py` (`_execute_locally`) |
| `request_id`                | `future.py`, `local_controller.py` |
| `parent`                    | `future.py`, `local_controller.py` |
| `service`                   | `future.py`, `local_controller.py` |
| `method`                    | `future.py`, `local_controller.py` |
| `args`                      | `future.py`, `local_controller.py` (json-encoded) |
| `created_at`                | `future.py` only (origin submission time, Unix nanoseconds) |
| `result`                    | `local_controller.py` (`_execute_locally`), `local_controller_frontend.py` (`WriteResult`) -- absent until the call succeeds, so `""` is a real empty result |
| `failed`                    | `future.py`, `local_controller.py` |
| `error`                     | `future.py` (`_submit_request`), `local_controller.py` (`_mark_future_failed`) -- the sole failure-message field, one readable line such as `IntentAgent.parse failed: ValueError: no valid holdings`; a failure passed on from a called agent keeps that agent's line; the LLM gateway deliberately never writes it |
| `error_name`                | `local_controller.py` (`_mark_future_failed`), `future.py` (`_submit_request`) -- the failure's code when CanyonOS itself failed the call, such as `NoRunningReplica`, `PolicyDenied`, `review.rejected` or `review.timed_out`; absent when the agent's own code raised |
| `finished_at`               | `local_controller.py` (`_execute_locally` finally block, `_mark_future_failed`), `future.py` (`_submit_request`) -- written together with the call's outcome, Unix nanoseconds |
| `cpu_resource`              | `local_controller.py` |
| `gpu_resource`              | `local_controller.py` |
| `agent`                     | `local_controller.py` (ID of the replica that ran this step) |
| `queue_time`                | `local_controller.py` (only when `submitted_at` is known) |
| `uses`                      | `local_controller.py` (`_execute_locally`) -- JSON list of the ids of the Futures passed in as arguments; absent when there are none |
| `waited:<child id>`         | `future.py` (`Future.value`, on its first call for that child) -- when this call first waited on that child, Unix nanoseconds |
| `gen_ai.request.model`      | `llm_gateway/hooks.py` (on_response) |
| `prompt_name`               | `llm_gateway/hooks.py` (on_response) |
| `prompt_version`            | `llm_gateway/hooks.py` (on_response) |
| `gen_ai.provider.name`      | `llm_gateway/hooks.py` (on_response) -- the provider that answered, when an LLM marketplace such as OpenRouter names one; the last call's when a future makes several |
| `gen_ai.usage.input_tokens` | `llm_gateway/hooks.py` |
| `gen_ai.usage.output_tokens` | `llm_gateway/hooks.py` |
| `token_count`               | `llm_gateway/hooks.py` |
| `error_count`               | `llm_gateway/hooks.py` (Bedrock call error flag) |
| `gen_ai.usage.cache_read.input_tokens` | `llm_gateway/hooks.py` |
| `input_cache_write_tokens`  | `llm_gateway/hooks.py` |
| `logs`                      | none any more -- a JSON-encoded array of log entries, from before a call's logs were a stream. The Global Controller still reads it; see below |
| `logs_bytes`                | `log_entry.py` (`append_log_entry`, `log_commands`), `controller/utils/redis_memory.py` -- the bytes of the entries in the call's log stream |
| `args_dropped`, `args_bytes` | `controller/utils/redis_memory.py` -- set when the Global Controller removed `args` of a finished call to free memory in Redis; `args_bytes` is its size |
| `logs_dropped`              | `log_entry.py` (`append_log_entry`) and `controller/utils/redis_memory.py` -- how many of the oldest entries were trimmed from the call's log stream: by the per-call cap, or by the Global Controller to free memory in Redis; absent when none |
| `request_ended`             | the Global Controller (`_end_request`, through `WriteResult`) -- on a root call whose request it ended past a time limit; a later start or outcome of the call does not replace that failure |
| `input_bytes`               | the CanyonOS API -- on a root call refused because its input was over the workflow's max input size, which then has no `args` |
| `future_refs`               | `future.py` -- JSON list of where each Future argument sits in `args`, as the call sent it; absent when there are none. The Local Controller sends the call again from it (`_rerun_lost_call`) |
| `reruns`                    | `local_controller.py` (`_rerun_lost_call`, `_follow_running_call`, `_note_taken`), `lost_root_calls.py` (`rerun`), `future.py` (`_reuse`) -- how many times the call was sent to another replica after its replica was lost, up to its workflow's `max_reruns` |
| `taken_by`, `taken_started_at` | `local_controller.py` (`_note_taken`) -- on a child call, the address of the replica that took it and that replica's process start time, so a rerun of its parent follows it there while that replica is up. A root call has them in the main Redis (`_note_root_taken`) |
| `run:<token>`               | `future.py` (`_claim_for_run`) -- set by the run of the parent with that token that reuses this call, so no other call of that run takes it |

The model responses a call keeps for a rerun are in their own hash,
`future:{future_id}:model` (`llm_gateway/replay.py`): field `model:<digest>:<number>` is
the `number`th response this run of the call got for a request body with that digest,
as JSON of `status`, `headers` and base64 `body`. It also holds `request_id` and the
`bytes` its responses take.

## The log stream

A call's logs are in the Redis stream `future:<future_id>:logs`. Each stream entry has one
field, `e`, an OTel Log Data Model dict as JSON (`Timestamp`, `SeverityNumber`,
`SeverityText`, `Body`, `Attributes`, `Resource`). `append_log_entry` and `log_commands` in
`controller/utils/log_entry.py` add entries. A line written after cleanup has locked the
request adds nothing. Two writers feed it, split strictly by severity, and neither is
optional for the range it covers:

- **WARNING and above** (failures): written by `_mark_future_failed` and
  `Future._submit_request`'s gRPC-failure handler, via `build_failure_entry`, in the same
  write that sets the `error`, `failed` and `finished_at` fields. That call site also wakes up
  any consumers waiting on the future, and relays the failure to `origin` across replicas. A
  call whose argument failed or timed out
  before its method started gets no entry, since the failure is not its agent's; its `error`
  still says why.
- **DEBUG/INFO only** (ambient context): captured by `LogHandler`, a `logging.Handler` attached
  to the root logger in `LocalController.__init__`, but only when `logs_enabled` is true (the
  `logs:` key in `workflow_group.yaml`, on by default -- set `logs: false` to opt out).
  `LogHandler` explicitly refuses to handle WARNING and above so it can never duplicate what the
  failure path already wrote, and skips the Local Controller's own lines, which go only to the
  container's stdout. It also skips the lines of the HTTP and model clients (`httpx`,
  `httpcore`, `openai`, `anthropic`, `litellm`, `urllib3`), which write one per model call.
  Set `CANYONOS_MODEL_CALL_LOGS=true` in the agent's environment to keep them.

A call keeps its newest 1,000 entries, up to 512 KB (`logs_bytes`), and cuts one entry's
`Body` at 16,000 characters. The newest are kept because a call's last lines, and its
failure, say most about how it ended. A failure's entry is written in one step with the
failure, so it skips the cap. The Global Controller reads only the entries added since its
last poll, and uses the stream entry's id in the log row's id
(`<future_id>:<stream entry id>`), so lines it stored at an earlier poll stay in the
dashboard after the cap drops them.

A call written before its logs were a stream keeps them in the `logs` field, a JSON array of
the same dicts, each with a `Sequence` number. The Global Controller reads that field too,
with `<future_id>:<Sequence>` as the log row's id.

When `logs_enabled` is false, only the WARNING-and-above writer ever runs, so a failed future
still gets `error`/`failed` set and consumers/origin still get notified -- it just has no `logs`
entry with the extra detail (traceback, agent identity).
