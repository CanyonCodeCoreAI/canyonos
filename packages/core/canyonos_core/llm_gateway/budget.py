# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Each request's budget in the main machine's Redis: the Local Controller reserves a
call's worst case before sending it, the gateway settles the call once it ends, and the
Local Controller frees what a call that never reached the gateway reserved.

A reservation expires after RESERVATION_SECONDS, so a call that never settles, because
its gateway exited, stops holding the budget. The gateway also notes each reservation it
holds in OPEN_RESERVATIONS_DIR, inside its container, and frees those left there when it
starts again."""

import json
import os
import re
from typing import NamedTuple, Optional, cast
from urllib.parse import urlsplit

import redis

from canyonos_core.llm_gateway import pricing, routing

try:
    from canyonos_core.controller.utils.redis_client import (
        call_function,
        connection_options,
        write_unless_locked,
    )
except ImportError:
    from redis_client import call_function, connection_options, write_unless_locked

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
# How long a call's reservation holds the budget if the call never settles. Longer than
# the gateway's read timeout (600 s) plus a pause for a spend rule.
RESERVATION_SECONDS = 900
# One empty file per reservation the gateway holds, named `<request_id>.<call_id>`. It
# survives a gateway exit, so the restarted gateway frees what it held.
OPEN_RESERVATIONS_DIR = "/tmp/canyonos-gateway/reservations"
# The keys the reserve_budget function reads, in its keys order. The function, which
# reserves a call's worst case under its id with an expiry, is in
# redis_client.FUNCTION_LIBRARY, which the Global Controller loads into Redis.
_RESERVE_KEYS = ("max_cost", "cost", "reserved", "switched_to", "locked")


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
    machine's), or at `host` and `port` on the main machine itself. A `patient` one
    waits out a Redis outage (redis_client.OUTAGE_WAIT_SECONDS)."""

    def __init__(self, host, port, address=None, patient=False):
        if address:
            host, _, port = address.rpartition(":")
        self.redis = redis.Redis(
            host=host,
            port=int(port),
            decode_responses=True,
            **connection_options(patient=patient),
        )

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
        # An unpriced call reserves nothing; the function still says whether the request switched model.
        worst_case = (
            cast(
                float,
                routing.worst_case_cost(body, model_id, prefix, MAX_OUTPUT_TOKENS),
            )
            if priced
            else 0.0
        )
        keys = [f"request:{request_id}:{part}" for part in _RESERVE_KEYS]
        reply = call_function(
            self.redis,
            "reserve_budget",
            keys,
            [worst_case, call_id, RESERVATION_SECONDS],
        )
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
        keys = [f"request:{request_id}:{part}" for part in _RESERVE_KEYS]
        call_function(
            self.redis,
            "reserve_budget",
            keys,
            [worst_case, call_id, RESERVATION_SECONDS, raise_by],
        )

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

    def settle(self, request_id, call_id, cost, once_key=None):
        """Add a call's `cost` to its request's and free what it reserved, together;
        nothing once cleanup has locked the request, and then None. With `once_key`, a
        second send writes nothing (redis_client.write_unless_locked)."""
        return write_unless_locked(
            self.redis,
            request_id,
            ("INCRBYFLOAT", f"request:{request_id}:cost", cost),
            ("HDEL", f"request:{request_id}:reserved", call_id),
            once_key=once_key,
        )


# The ids a reservation's file name may hold; any other is not noted.
_ID = re.compile(r"[A-Za-z0-9_-]+")


def _open_reservation_path(request_id, call_id):
    if not (_ID.fullmatch(request_id or "") and _ID.fullmatch(call_id or "")):
        raise ValueError("not a request or call id")
    return os.path.join(OPEN_RESERVATIONS_DIR, f"{request_id}.{call_id}")


def hold(request_id, call_id):
    """Note that this gateway holds the reservation `call_id` of the request."""
    try:
        os.makedirs(OPEN_RESERVATIONS_DIR, exist_ok=True)
        open(_open_reservation_path(request_id, call_id), "w").close()
    except (OSError, ValueError):
        pass


def release(request_id, call_id):
    """Note that this gateway no longer holds the reservation."""
    try:
        os.remove(_open_reservation_path(request_id, call_id))
    except (OSError, ValueError):
        pass


def held():
    """The (request_id, call_id) of each reservation this gateway noted and did not
    release, such as those a gateway that exited held."""
    try:
        names = os.listdir(OPEN_RESERVATIONS_DIR)
    except OSError:
        return []
    return [tuple(name.split(".", 1)) for name in names if "." in name]
