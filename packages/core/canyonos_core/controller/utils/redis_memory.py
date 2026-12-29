# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""How full a workflow group's Redis is, and how the Global Controller makes room in it:
each poll writes MEMORY_KEY, and from CLEANUP_RATIO it drops data already stored
elsewhere until under TARGET_RATIO, sparing requests that wait on a person."""

import logging
import time

import redis

from canyonos_core.controller.utils import redis_users
from canyonos_shared.redis_keys import (
    future_key,
    future_logs_key,
    future_model_key,
    request_result_key,
    request_waiting_key,
    telemetry_delivered_key,
)
from canyonos_shared.values import as_text

logger = logging.getLogger(__name__)

# The hash written every poll: memory used, its limit and ratio, and the drop counters.
MEMORY_KEY = "redis:memory"
# The counters in MEMORY_KEY, and their metric names.
_COUNTER_METRICS = {
    "refused_calls": "canyonos.redis.calls.refused",
    "dropped_results": "canyonos.redis.dropped.results",
    "dropped_inputs": "canyonos.redis.dropped.inputs",
    "dropped_log_lines": "canyonos.redis.dropped.log_lines",
    "dropped_model_responses": "canyonos.redis.dropped.model_responses",
    "dropped_bytes": "canyonos.redis.dropped.bytes",
}
# From this share of the limit the Global Controller drops data.
CLEANUP_RATIO = 0.80
# From this share the CanyonOS API refuses new calls.
REFUSE_RATIO = 0.85
# Dropping stops once Redis is under this share.
TARGET_RATIO = 0.75
# The log lines a finished call keeps in Redis when room is needed.
LOG_LINES_PER_CALL = 100
# The fewest bytes a log line takes, to skip calls with too few `logs_bytes` to trim.
_MIN_LOG_LINE_BYTES = 64
# Keys looked at between two reads of INFO.
_BATCH = 200
_SCAN_COUNT = 500

# Drops KEYS[1]'s field ARGV[1] unless KEYS[2] has a question or KEYS[1] lacks ARGV[2].
_DROP_FIELD_SCRIPT = """#!lua flags=allow-oom
if redis.call('LLEN', KEYS[2]) > 0 then return 0 end
if ARGV[2] ~= '' and redis.call('HEXISTS', KEYS[1], ARGV[2]) == 0 then return 0 end
local size = redis.call('HSTRLEN', KEYS[1], ARGV[1])
if size == 0 then return 0 end
redis.call('HSET', KEYS[1], ARGV[1] .. '_dropped', '1', ARGV[1] .. '_bytes', size)
redis.call('HDEL', KEYS[1], ARGV[1])
return size
"""
# Writes ARGV's pairs to hash KEYS[1], deleting its `ratio` when ARGV has none.
_PUBLISH_SCRIPT = """#!lua flags=allow-oom
redis.call('HSET', KEYS[1], unpack(ARGV))
local has_ratio = false
for i = 1, #ARGV, 2 do
    if ARGV[i] == 'ratio' then has_ratio = true end
end
if not has_ratio then redis.call('HDEL', KEYS[1], 'ratio') end
return 1
"""
# Deletes model responses KEYS[1] unless KEYS[2] has a question; returns their bytes.
_DROP_MODEL_RESPONSES_SCRIPT = """#!lua flags=allow-oom
if redis.call('LLEN', KEYS[2]) > 0 then return 0 end
local size = tonumber(redis.call('HGET', KEYS[1], 'bytes') or '0') or 0
if redis.call('DEL', KEYS[1]) == 0 then return 0 end
return math.max(size, 1)
"""
# Registered once on an unconnected client, as redis_client's script.
_drop_field = redis.Redis().register_script(_DROP_FIELD_SCRIPT)
_publish_fields = redis.Redis().register_script(_PUBLISH_SCRIPT)
_drop_model_responses = redis.Redis().register_script(_DROP_MODEL_RESPONSES_SCRIPT)


class RedisMemoryGuard:
    """Watches one Redis's memory for the Global Controller, as its controller user, and
    makes room in it. `stored_futures` returns the ids of finished calls already in the
    CanyonOS API's database; without it, only a delivered request's calls count."""

    def __init__(self, name, redis_client, poll_interval, stored_futures=None):
        self.name = name
        self.redis = redis_client
        self.poll_interval = poll_interval
        self.stored_futures = stored_futures
        self._above = False
        self._no_limit_logged = False
        self._info_refused_logged = False
        self._info_granted = False

    @property
    def _client(self):
        return self.redis.client

    def check(self):
        """One poll: read Redis's memory and publish it, and make room when it is at
        CLEANUP_RATIO. Returns the published numbers, or None when INFO can't be read."""
        memory = self._read()
        if memory is None:
            return None
        used, limit = memory
        self._note_level(used, limit)
        if limit and used / limit >= CLEANUP_RATIO:
            # Publish first so the CanyonOS API refuses calls while room is made.
            self._publish(*memory)
            self.make_room(limit)
            memory = self._read() or memory
            self._note_level(*memory)
        self._publish(*memory)
        return self._published(*memory)

    def _read(self):
        """(used, limit) in bytes from INFO memory; limit 0 when Redis has none. None
        when INFO is refused or Redis doesn't answer."""
        try:
            info = self._client.info("memory")
        except redis.exceptions.NoPermissionError as error:
            if self._grant_info():
                return self._read()
            if not self._info_refused_logged:
                logger.warning(
                    "Redis on %s refuses INFO to the controller user, so its memory is "
                    "not watched: %s",
                    self.name,
                    error,
                )
                self._info_refused_logged = True
            return None
        return int(info.get("used_memory", 0)), int(info.get("maxmemory", 0))

    def _grant_info(self):
        """Give the controller user INFO on a Redis started before it had it, and save
        that in its ACL file. Only once, and only where the user may change users (on
        Docker and EC2). True when it worked."""
        if self._info_granted:
            return False
        self._info_granted = True
        try:
            self._client.execute_command(
                "ACL", "SETUSER", redis_users.CONTROLLER, "+info"
            )
        except redis.exceptions.RedisError:
            return False
        logger.info("Gave the controller user INFO on Redis on %s.", self.name)
        try:
            self._client.execute_command("ACL", "SAVE")
        except redis.exceptions.RedisError as error:
            logger.warning(
                "Could not save the controller user's INFO in the ACL file of Redis on "
                "%s, so it is given again after Redis restarts: %s",
                self.name,
                error,
            )
        return True

    def _published(self, used, limit):
        fields = {
            "used": used,
            "max": limit,
            "observed_at": round(time.time(), 3),
            "poll_interval": self.poll_interval,
        }
        if limit:
            fields["ratio"] = round(used / limit, 4)
        return fields

    def _publish(self, used, limit):
        fields = self._published(used, limit)
        _publish_fields(
            keys=[MEMORY_KEY],
            args=[part for item in fields.items() for part in item],
            client=self._client,
        )

    def metrics(self, published):
        """A metrics sample of `published` (check's return) and the counters in
        MEMORY_KEY, by metric name (schema/otel_metrics.py REDIS_GAUGES, REDIS_SUMS)."""
        values = self._client.hmget(MEMORY_KEY, list(_COUNTER_METRICS))
        sample = {
            "observed_at": published["observed_at"],
            "canyonos.redis.memory.used": published["used"],
            "canyonos.redis.memory.limit": published["max"],
        }
        if "ratio" in published:
            sample["canyonos.redis.memory.utilization"] = published["ratio"]
        for field, value in zip(_COUNTER_METRICS, values):
            sample[_COUNTER_METRICS[field]] = int(value or 0)
        return sample

    def _note_level(self, used, limit):
        """Log once when Redis has no limit, and once each time it crosses CLEANUP_RATIO."""
        if not limit:
            if not self._no_limit_logged:
                logger.warning(
                    "Redis on %s has no memory limit, so it can fill up. To add the "
                    "limit, run `canyonos stop` and deploy again.",
                    self.name,
                )
                self._no_limit_logged = True
            return
        percent = round(100 * used / limit)
        above = used / limit >= CLEANUP_RATIO
        if above and not self._above:
            logger.warning(
                "Redis on %s is at %d%% of its memory limit. CanyonOS is removing stored "
                "results and inputs to free memory. At %d%%, new calls are refused.",
                self.name,
                percent,
                round(100 * REFUSE_RATIO),
            )
        elif self._above and not above:
            logger.info(
                "Redis on %s is back to %d%% of its memory limit.", self.name, percent
            )
        self._above = above

    def make_room(self, limit):
        """Drop what may be dropped, step by step, until Redis is under
        TARGET_RATIO of `limit`. Returns the counts it added, by MEMORY_KEY counter."""
        dropped = {
            "dropped_results": 0,
            "dropped_inputs": 0,
            "dropped_log_lines": 0,
            "dropped_model_responses": 0,
            "dropped_bytes": 0,
        }
        steps = (
            ("dropped_results", self._drop_results),
            ("dropped_inputs", self._drop_inputs),
            ("dropped_log_lines", self._drop_log_lines),
            ("dropped_model_responses", self._drop_model_responses),
            ("dropped_results", self._drop_requests_past_deadline),
        )
        under = False
        for counter, step in steps:
            for count, size in step():
                dropped[counter] += count
                dropped["dropped_bytes"] += size
                memory = self._read()
                if memory:
                    # Keeps the API refusing calls while a long cleanup runs.
                    self._publish(*memory)
                if memory and memory[0] < TARGET_RATIO * limit:
                    under = True
                    break
            if under:
                break
        if any(dropped.values()):
            pipe = self._client.pipeline(transaction=False)
            for counter, count in dropped.items():
                if count:
                    pipe.hincrby(MEMORY_KEY, counter, count)
            try:
                pipe.execute()
            except redis.exceptions.RedisError as error:
                logger.warning("Could not count what was freed in Redis: %s", error)
            logger.warning(
                "Freed memory in Redis on %s: removed %d stored result(s), %d input(s) "
                "of finished calls, %d log line(s) and the kept model responses of %d "
                "call(s), %d bytes in all.",
                self.name,
                dropped["dropped_results"],
                dropped["dropped_inputs"],
                dropped["dropped_log_lines"],
                dropped["dropped_model_responses"],
                dropped["dropped_bytes"],
            )
        return dropped

    def _scan(self, pattern):
        """Batches of up to _BATCH keys matching `pattern`, decoded."""
        batch = []
        for key in self._client.scan_iter(match=pattern, count=_SCAN_COUNT):
            batch.append(as_text(key))
            if len(batch) >= _BATCH:
                yield batch
                batch = []
        if batch:
            yield batch

    def _drop_results(self):
        """Step 1: each cleaned-up request's result. Yields (count, bytes) per batch."""
        for keys in self._scan(request_result_key("*")):
            pipe = self._client.pipeline(transaction=False)
            for key in keys:
                request_id = key.split(":")[1]
                _drop_field(
                    keys=[key, request_waiting_key(request_id)],
                    args=["result", ""],
                    client=pipe,
                )
            sizes = [int(size or 0) for size in pipe.execute()]
            yield sum(1 for size in sizes if size), sum(sizes)

    def _finished_calls(self, field, min_bytes, counted=False):
        """Batches of (future key, request id) of finished calls whose `field` holds at
        least `min_bytes` (with `counted`, as a number) and whose span is stored in the
        CanyonOS API's database (stored_futures) or whose request is delivered."""
        for keys in self._scan(future_key("*")):
            # A call's hash, not its `:children` or `:consumers`.
            keys = [key for key in keys if key.count(":") == 1]
            pipe = self._client.pipeline(transaction=False)
            for key in keys:
                pipe.hmget(key, ("request_id", "finished_at"))
                if counted:
                    pipe.hget(key, field)
                else:
                    pipe.hstrlen(key, field)
            replies = pipe.execute()
            candidates = []
            for index, key in enumerate(keys):
                request_id, finished_at = replies[2 * index]
                size = int(replies[2 * index + 1] or 0)
                if request_id and finished_at and size >= min_bytes:
                    candidates.append((key, as_text(request_id)))
            if not candidates:
                continue
            stored = self.stored_futures() if self.stored_futures else set()
            pipe = self._client.pipeline(transaction=False)
            for _, request_id in candidates:
                pipe.exists(telemetry_delivered_key(request_id))
            delivered = pipe.execute()
            yield [
                (key, request_id)
                for (key, request_id), is_delivered in zip(candidates, delivered)
                if is_delivered or key.split(":")[1] in stored
            ]

    def _drop_inputs(self):
        """Step 2: the input of each finished call already stored."""
        for calls in self._finished_calls("args", 1):
            if not calls:
                continue
            pipe = self._client.pipeline(transaction=False)
            for key, request_id in calls:
                _drop_field(
                    keys=[key, request_waiting_key(request_id)],
                    args=["args", "finished_at"],
                    client=pipe,
                )
            sizes = [int(size or 0) for size in pipe.execute()]
            yield sum(1 for size in sizes if size), sum(sizes)

    def _drop_log_lines(self):
        """Step 3: the oldest log lines of each finished call already stored, past
        LOG_LINES_PER_CALL."""
        min_bytes = LOG_LINES_PER_CALL * _MIN_LOG_LINE_BYTES
        for calls in self._finished_calls("logs_bytes", min_bytes, counted=True):
            count = size = 0
            for key, request_id in calls:
                lines, freed = self._trim_logs(key, request_id)
                count += lines
                size += freed
            if calls:
                yield count, size

    def _trim_logs(self, key, request_id):
        """Trim call `key`'s log stream to its newest LOG_LINES_PER_CALL entries and
        update its `logs_bytes` and `logs_dropped`, unless its request waits on a person
        or the call changes meanwhile. Returns (lines, bytes) dropped."""
        waiting_key = request_waiting_key(request_id)
        stream = future_logs_key(key.split(":")[1])
        with self._client.pipeline(transaction=True) as pipe:
            try:
                pipe.watch(key, stream, waiting_key)
                if pipe.llen(waiting_key):
                    return 0, 0
                extra = pipe.xlen(stream) - LOG_LINES_PER_CALL
                if extra <= 0:
                    return 0, 0
                oldest = pipe.xrange(stream, "-", "+", count=extra)
                freed = sum(
                    len(fields.get(b"e") or fields.get("e") or b"")
                    for _, fields in oldest
                )
                pipe.multi()
                pipe.xtrim(stream, maxlen=LOG_LINES_PER_CALL, approximate=False)
                pipe.hincrby(key, "logs_bytes", -freed)
                pipe.hincrby(key, "logs_dropped", extra)
                pipe.execute()
                return extra, freed
            except redis.exceptions.WatchError:
                return 0, 0

    def _drop_model_responses(self):
        """Step 4: the model responses calls keep for a run after their replica is lost
        (llm_gateway/replay.py), unless their request waits on a person. Yields (count,
        bytes) per batch."""
        for keys in self._scan(future_model_key("*")):
            pipe = self._client.pipeline(transaction=False)
            for key in keys:
                pipe.hget(key, "request_id")
            request_ids = [as_text(request_id) for request_id in pipe.execute()]
            pipe = self._client.pipeline(transaction=False)
            for key, request_id in zip(keys, request_ids):
                _drop_model_responses(
                    keys=[key, request_waiting_key(request_id or "")], client=pipe
                )
            sizes = [int(size or 0) for size in pipe.execute()]
            yield sum(1 for size in sizes if size), sum(sizes)

    def _drop_requests_past_deadline(self):
        """Step 5: nothing; request_deadlines.py ends requests past their deadline."""
        return iter(())
