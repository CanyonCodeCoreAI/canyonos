# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Model responses kept for a call that may run again on another replica.

A workflow whose `max_reruns` is set runs a call again when its replica is lost
(local_controller._rerun_lost_call, lost_root_calls). So that the run makes the same
calls and pays for no model call twice, each model response the call gets is kept in
the hash `future:<future_id>:model`, as field `model:<digest>:<number>`: the `number`th
call with that request body in this run of the call. A run that sends the same body
gets the kept response back without calling the model.

The hash sits beside the call's record, not in it, so sending the call again and
reading its telemetry never read the responses. It holds the call's `request_id` and
the `bytes` its responses take. Written through write_unless_locked, it expires with
the request's keys, is deleted when cleanup removes the request and is never written
after cleanup locked it. It is also deleted when the call stores its result, since no
run comes after that, and the Global Controller drops it first when Redis is nearly
full (utils/redis_memory.py). A call keeps at most its workflow's input limit
(`max_input_mb`, 20 MB by default) of responses: past it, a run after the first calls
the model again.

The kept responses are in this machine's Redis. A run of the call on another machine
does not find them, and pays for its model calls again.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import threading
import time

try:
    from canyonos_core.controller import governance
except ImportError:
    import canyonos_governance as governance

try:
    from canyonos_core.controller.utils.redis_client import write_unless_locked
except ImportError:
    from redis_client import write_unless_locked

log = logging.getLogger("llm_gateway")

FIELD_PREFIX = "model:"
# How long a workflow's limits are used before they are read again.
LIMIT_CACHE_SECONDS = 30
# How many runs of calls have their numbers kept; the oldest are dropped past it.
MAX_TRACKED_CALLS = 10_000
# The fields of the hash that are not responses.
REQUEST_ID_FIELD = "request_id"
BYTES_FIELD = "bytes"
# Headers not kept: the replayed body is sent whole, and the server sets these again.
_DROPPED_HEADERS = {"content-length", "transfer-encoding", "connection"}


def responses_key(future_id):
    """The hash that holds the model responses call `future_id` keeps."""
    return f"future:{future_id}:model"


class Replay:
    """Keeps and finds the model responses of calls in workflows that run calls again."""

    def __init__(self, redis_client):
        self._redis = redis_client
        self._lock = threading.Lock()
        # (limit key, workflow) -> (value, read at, on time.monotonic())
        self._limits = {}
        # (future_id, run) -> {digest: next number}, oldest first
        self._numbers = {}

    def _limit(self, key, workflow, default):
        """The workflow's limit `key`, read at most once every LIMIT_CACHE_SECONDS."""
        now = time.monotonic()
        with self._lock:
            cached = self._limits.get((key, workflow))
        if cached is not None and now - cached[1] <= LIMIT_CACHE_SECONDS:
            return cached[0]
        value = governance.workflow_limit(self._redis, key, workflow, default)
        with self._lock:
            self._limits[(key, workflow)] = (value, now)
        return value

    def enabled(self, agent_name) -> bool:
        """Whether calls of `agent_name`'s workflow may run again, so their model
        responses are kept."""
        if not self._redis or not agent_name:
            return False
        workflow = agent_name.split(".", 1)[0]
        return self._limit(governance.MAX_RERUNS_KEY, workflow, 0) > 0

    def field(self, future_id, run, body: bytes) -> str:
        """The field this run of the call, `run` ("" on its first), keeps its next model
        call with `body` in. Counted per run, so a run in a process that served an
        earlier one starts at the first response again."""
        digest = hashlib.sha256(body).hexdigest()[:32]
        with self._lock:
            numbers = self._numbers.pop((future_id, run), {})
            number = numbers.get(digest, 0)
            numbers[digest] = number + 1
            # Re-inserted, so the most recent calls are the last dropped.
            self._numbers[(future_id, run)] = numbers
            while len(self._numbers) > MAX_TRACKED_CALLS:
                self._numbers.pop(next(iter(self._numbers)))
        return f"{FIELD_PREFIX}{digest}:{number}"

    def kept(self, future_id, field):
        """The response kept in `field` as (status, headers, body), or None."""
        try:
            raw = self._redis.hget(responses_key(future_id), field)
        except Exception as e:
            log.warning("Could not read a kept model response: %s", e)
            return None
        if raw is None:
            return None
        try:
            kept = json.loads(raw)
            return kept["status"], kept["headers"], base64.b64decode(kept["body"])
        except (TypeError, ValueError, KeyError) as e:
            log.warning("A kept model response could not be read: %s", e)
            return None

    def keep(
        self, request_id, agent_name, future_id, field, status, headers, body: bytes
    ):
        """Keep a successful response in `field` of the call's responses, unless they
        would pass the workflow's input limit."""
        if not 200 <= status < 300:
            return
        value = json.dumps(
            {
                "status": status,
                "headers": {
                    name: value
                    for name, value in dict(headers).items()
                    if name.lower() not in _DROPPED_HEADERS
                },
                "body": base64.b64encode(body).decode("ascii"),
            }
        )
        key = responses_key(future_id)
        try:
            limit = self._limit(
                governance.MAX_INPUT_BYTES_KEY,
                (agent_name or "").split(".", 1)[0],
                governance.DEFAULT_MAX_INPUT_BYTES,
            )
            kept = int(self._redis.hget(key, BYTES_FIELD) or 0)
            if kept + len(value) > limit:
                log.info(
                    "Model response of future %s not kept: its kept responses would "
                    "pass %d bytes",
                    future_id,
                    limit,
                )
                return
            write_unless_locked(
                self._redis,
                request_id,
                (
                    "HSET",
                    key,
                    {field: value, REQUEST_ID_FIELD: request_id},
                ),
                ("HINCRBY", key, BYTES_FIELD, len(value)),
            )
        except Exception as e:
            # Over the value size limit, or Redis down: a run after it calls again.
            log.warning("Model response of future %s not kept: %s", future_id, e)
