# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Finished requests' cleanup, which the Global Controller runs on every machine's
Redis once it has delivered the requests' telemetry."""

import logging

import redis

from canyonos_core.llm_gateway.budget import REQUEST_KEYS as BUDGET_KEYS

try:
    from canyonos_core.controller.utils.redis_client import (
        OPEN_REQUESTS_KEY,
        REQUEST_LOCK_SECONDS,
        request_clock_key,
    )
except ImportError:
    # A replica, where the e2e gateway check runs this, has redis_client on its path.
    from redis_client import OPEN_REQUESTS_KEY, REQUEST_LOCK_SECONDS, request_clock_key

logger = logging.getLogger(__name__)

# How long a request's outcome stays in Redis after cleanup. After that, /status reads
# the root span the CanyonOS API's database keeps.
RESULT_TTL_SECONDS = 3600
# A result larger than this is not kept in Redis after cleanup: /status reads it from
# the CanyonOS API's database instead.
RESULT_MAX_BYTES = 1024 * 1024
# The root future's fields its request keeps in request:<request_id>:result.
OUTCOME_FIELDS = ("result", "failed", "error", "error_message", "agent")
# Cleans up one request in one step, so no write lands between locking it and reading its
# futures. Skipped, returning nil, unless its telemetry is delivered (KEYS[7]) and while
# someone holds its cleanup lock (KEYS[1]) with a TTL. Locks it (KEYS[2]) for ARGV[1]
# seconds, keeps the root future's fields ARGV[5..] in KEYS[3] for ARGV[2] seconds,
# leaving out a result over ARGV[3] bytes, removes ARGV[4] from the open requests KEYS[4],
# and deletes its futures, KEYS[1] and KEYS[5..]; returns how many futures it deleted.
# A cleanup lock with no TTL is stale: a Local Controller that cleaned up requests itself,
# before the Global Controller did, set it without one and was stopped before it released
# it. Its request is cleaned up as if it were not there.
_CLEANUP_SCRIPT = """
if redis.call('EXISTS', KEYS[7]) == 0 or redis.call('PTTL', KEYS[1]) >= 0 then
    return false
end
redis.call('SET', KEYS[2], 1, 'EX', ARGV[1])
local root_id = redis.call('GET', KEYS[6])
if root_id then
    local fields = {unpack(ARGV, 5)}
    local values = redis.call('HMGET', 'future:' .. root_id, unpack(fields))
    local outcome = {}
    for i, field in ipairs(fields) do
        if values[i] then
            if field == 'result' and #values[i] > tonumber(ARGV[3]) then
                -- Too large to keep in Redis: /status reads it from the dashboard.
                table.insert(outcome, 'result_omitted')
                table.insert(outcome, '1')
            else
                table.insert(outcome, field)
                table.insert(outcome, values[i])
            end
        end
    end
    if #outcome > 0 then
        redis.call('HSET', KEYS[3], unpack(outcome))
        redis.call('EXPIRE', KEYS[3], ARGV[2])
    end
end
redis.call('ZREM', KEYS[4], ARGV[4])
local future_ids = redis.call('SMEMBERS', KEYS[5])
for _, future_id in ipairs(future_ids) do
    local key = 'future:' .. future_id
    redis.call(
        'DEL', key, key .. ':children', key .. ':consumers', key .. ':logs', key .. ':model'
    )
end
redis.call('DEL', KEYS[1], unpack(KEYS, 5))
return #future_ids
"""
# Registered once on an unconnected client, so each call sends EVALSHA on the pipeline it is given.
_cleanup = redis.Redis().register_script(_CLEANUP_SCRIPT)


def _script_keys(request_id):
    """The cleanup script's KEYS for `request_id`, in its order."""
    return [
        f"request:{request_id}:cleanup_lock",
        f"request:{request_id}:locked",
        f"request:{request_id}:result",
        OPEN_REQUESTS_KEY,
        f"request:{request_id}:futures",
        f"request:{request_id}:future",
        f"telemetry:delivered:{request_id}",
        f"request:{request_id}:context",
        f"request:{request_id}:waiting",
        f"affinity:{request_id}",
        request_clock_key(request_id),
        *(f"request:{request_id}:{part}" for part in BUDGET_KEYS),
    ]


def cleanup_requests(redis_client, request_ids):
    """Lock each of `request_ids` against writes in `redis_client` and delete its keys
    there, keeping its outcome RESULT_TTL_SECONDS for /status, all in one round trip. A
    request is skipped unless the Global Controller has marked its telemetry delivered
    there, and while someone holds its cleanup lock with a TTL; a lock with none is stale,
    and deleted with the request's keys. A request whose cleanup fails is logged and left
    for the next cycle; a Redis that can't be reached raises."""
    request_ids = list(request_ids)
    pipe = redis_client.client.pipeline(transaction=False)
    for request_id in request_ids:
        _cleanup(
            keys=_script_keys(request_id),
            args=[
                REQUEST_LOCK_SECONDS,
                RESULT_TTL_SECONDS,
                RESULT_MAX_BYTES,
                request_id,
                *OUTCOME_FIELDS,
            ],
            client=pipe,
        )
    for request_id, reply in zip(request_ids, pipe.execute(raise_on_error=False)):
        if isinstance(reply, Exception):
            logger.warning("Cleanup failed for request %s: %s", request_id, reply)
        elif reply is None:
            logger.debug(
                "Request %s is not delivered, cleaned up already or held off; skipping.",
                request_id,
            )
        else:
            logger.debug("Deleted %d future(s) for request %s", reply, request_id)
