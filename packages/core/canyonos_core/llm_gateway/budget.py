# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Each request's budget in the main machine's Redis: the Local Controller reserves a
call's worst case before sending it, the gateway settles the call once it ends, and the
Local Controller frees what a call that never reached the gateway reserved."""

import json
from typing import NamedTuple, Optional, cast
from urllib.parse import urlsplit

import redis

from canyonos_core.llm_gateway import pricing, routing

try:
    from canyonos_core.controller.utils.redis_client import (
        connection_options,
        write_unless_locked,
    )
except ImportError:
    from redis_client import connection_options, write_unless_locked

# Each workflow's default max cost of a request, in USD, by workflow name.
MAX_COST_PER_REQUEST_KEY = "budget:max_cost_per_request"
# Each workflow's action when a request reaches its max cost, as JSON by workflow name.
ON_MAX_COST_KEY = "budget:on_max_cost"
# The model to send the call on instead, because its request reached its max cost.
MAX_COST_MODEL_HEADER = "x-canyonos-max-cost-model"
# The id of what the call's max cost check reserved of its request's budget, freed when the call ends.
RESERVATION_HEADER = "x-canyonos-reservation"
# The parts of a request's budget, each at request:<id>:<part>, which expire with its futures.
REQUEST_KEYS = ("max_cost", "cost", "reserved", "switched_to", "spend_approved")
# The output tokens a call's worst case counts when nothing else bounds them.
MAX_OUTPUT_TOKENS = 100_000
# The keys the reserve script reads, in its KEYS order.
_SCRIPT_KEYS = ("max_cost", "cost", "reserved", "switched_to", "locked")
# Reserves a call's worst case under its id when it fits, or, given a raise, after raising the max cost to fit it.
_RESERVE_SCRIPT = """
local max_cost, cost, reserved, switched_to, locked = KEYS[1], KEYS[2], KEYS[3], KEYS[4], KEYS[5]
local worst_case, call_id, raise = tonumber(ARGV[1]), ARGV[2], tonumber(ARGV[3])
-- A request cleanup locked has finished: write nothing.
if redis.call('EXISTS', locked) == 1 then
    return {}
end
local spent = tonumber(redis.call('GET', cost) or '0')
for _, amount in ipairs(redis.call('HVALS', reserved)) do
    spent = spent + tonumber(amount)
end
if raise then
    -- Another approval may have raised it further meanwhile.
    local raised = spent + worst_case + raise
    if raised > tonumber(redis.call('GET', max_cost) or '0') then
        redis.call('SET', max_cost, tostring(raised))
    end
else
    local model = redis.call('GET', switched_to)
    if model then
        return {model}
    end
    if spent + worst_case > tonumber(redis.call('GET', max_cost)) then
        return {false, redis.call('GET', max_cost), redis.call('GET', cost) or '0'}
    end
end
if worst_case > 0 then
    redis.call('HSET', reserved, call_id, ARGV[1])
end
return {}
"""


class Check(NamedTuple):
    """What reserving a call's worst case found: the model the request was switched to,
    whether CanyonOS prices the call's model, and the request's max cost and cost when
    the call doesn't fit (nothing was reserved then)."""

    worst_case: float
    switched_to: Optional[str] = None
    priced: bool = True
    over: Optional[tuple[float, float]] = None


def on_max_cost(machine_redis, workflow) -> dict:
    """What a request of `workflow` does at its max cost, from this machine's Redis: ask
    when its workflow sets nothing."""
    return json.loads(
        machine_redis.hget(ON_MAX_COST_KEY, workflow) or '{"action": "ask"}'
    )


class Budget:
    """Every request's budget, in the Redis at `address` (`host:port`, the main
    machine's), or at `host` and `port` on the main machine itself."""

    def __init__(self, host, port, address=None):
        if address:
            host, _, port = address.rpartition(":")
        self.redis = redis.Redis(
            host=host, port=int(port), decode_responses=True, **connection_options()
        )
        self._reserve = self.redis.register_script(_RESERVE_SCRIPT)

    def reserve(self, request_id, call_id, model_id, url, body) -> Optional[Check]:
        """Reserve, under `call_id`, the most the call to `url` with `body` on `model_id`
        can cost when it fits the request's max cost. None when the gateway never sees the
        call, so the budget can't count it."""
        parts = urlsplit(url)
        host = pricing.llm_host(parts.hostname)
        if host is None and not parts.path.startswith("/bedrock/"):
            return None
        prefix = pricing.LLM_HOSTS.get(host)
        priced = pricing.token_prices(model_id, prefix) is not None
        # An unpriced call reserves nothing; the script still says whether the request switched model.
        worst_case = (
            cast(
                float,
                routing.worst_case_cost(body, model_id, prefix, MAX_OUTPUT_TOKENS),
            )
            if priced
            else 0.0
        )
        keys = [f"request:{request_id}:{part}" for part in _SCRIPT_KEYS]
        reply = self._reserve(keys=keys, args=[worst_case, call_id])
        # [] when the call fits, [model] when the request switched, [None, max_cost, cost] when it doesn't fit.
        if reply and reply[0]:
            return Check(worst_case, switched_to=reply[0])
        if reply:
            return Check(
                worst_case, priced=priced, over=(float(reply[1]), float(reply[2]))
            )
        return Check(worst_case, priced=priced)

    def raise_and_reserve(self, request_id, call_id, worst_case, raise_by):
        """Raise the request's max cost to what it has spent and reserved, plus
        `worst_case` and `raise_by`, unless it is already higher, and reserve `worst_case`
        under `call_id`."""
        keys = [f"request:{request_id}:{part}" for part in _SCRIPT_KEYS]
        self._reserve(keys=keys, args=[worst_case, call_id, raise_by])

    def switch_model(self, request_id, model) -> bool:
        """Send the request's calls on `model` from now on; False when it already was or
        the request finished."""
        return bool(
            write_unless_locked(
                self.redis,
                request_id,
                ("SETNX", f"request:{request_id}:switched_to", model),
            )
        )

    def spend_approved(self, request_id) -> Optional[bool]:
        """The person's answer to the request going past a pausing spend rule; None
        before they gave one."""
        answer = self.redis.get(f"request:{request_id}:spend_approved")
        return None if answer is None else json.loads(answer)

    def set_spend_approved(self, request_id, approve):
        """Record the person's answer to the request going past a pausing spend rule."""
        write_unless_locked(
            self.redis,
            request_id,
            ("SET", f"request:{request_id}:spend_approved", json.dumps(approve)),
        )

    def free(self, request_id, call_id):
        """Free what `call_id` reserved of the request's budget; nothing when it already was."""
        self.redis.hdel(f"request:{request_id}:reserved", call_id)

    def settle(self, request_id, call_id, cost):
        """Add a call's `cost` to its request's and free what it reserved, together;
        nothing once cleanup has locked the request."""
        write_unless_locked(
            self.redis,
            request_id,
            ("INCRBYFLOAT", f"request:{request_id}:cost", cost),
            ("HDEL", f"request:{request_id}:reserved", call_id),
        )
