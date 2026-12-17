# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""How a call ends before it finishes, the same way wherever it is checked.

A call is lost when the replica that took it can no longer finish it (`why_lost`).
The Local Controller checks the calls it sent to another replica. The Global
Controller checks each request's root call, which the CanyonOS API sent. Both fail a
lost call with REPLICA_REMOVED_ERROR and `stopped_message`, so a caller reads the same
words whichever call was lost.

A request that ends closes the questions it still waits on (`take_waiting_questions`).
They are listed in the main machine's Redis, each with the address of the replica
that asked it, which is where its failure is sent.
"""

import json
import logging
import time

logger = logging.getLogger(__name__)

# Heartbeats a replica may miss before the calls it took are failed: it was killed and
# nothing has replaced it yet.
HEARTBEAT_MISSED_LIMIT = 6
# Heartbeat intervals a replica must stay out of routing_table:replicas, with Redis
# reachable and no new heartbeat from it, before the calls it took fail as gone. A table
# republished without a replica that still runs, as around a Redis restart, fails nothing.
GONE_AFTER_HEARTBEATS = 3

# The error_name of a call whose replica was lost. The dashboard API's FAILURE_CODES
# lists it too.
REPLICA_REMOVED_ERROR = "ReplicaRemovedError"
# The error_name of a question whose request ended before anyone answered it.
REQUEST_FINISHED = "RequestFinished"
QUESTION_NOT_ANSWERED = "Request finished before the question was answered"

# The fields a root call's record gets in the main Redis when a replica takes it: the
# address of that replica and the start time of its process, as in its heartbeat.
TAKEN_BY_FIELD = "taken_by"
TAKEN_STARTED_AT_FIELD = "taken_started_at"


def why_lost(gone, taken_started_at, heartbeat, stale_before):
    """Why a replica can no longer finish a call it took, or None when it still can.
    `gone` says whether it left routing_table:replicas for good (GoneFromRouting).
    `taken_started_at` is the start time of its process when it took the call, None
    when unknown. `heartbeat` is its (started_at, observed_at), both None when it has
    none. The caller passes the later of observed_at and when it reached that Redis
    again, so time Redis was down counts as no missed heartbeat. Lost when the replica:
    - left the routing table without draining and stopped reporting, such as one on a
      machine that died;
    - restarted: another process runs at its address, as when Kubernetes restarts an
      OOM-killed container or recreates a pod under the same name;
    - last reported before `stale_before`, HEARTBEAT_MISSED_LIMIT heartbeats ago: it
      was killed and nothing has replaced it yet."""
    started_at, observed_at = heartbeat
    if gone:
        return "its replica is gone (its machine may have stopped)"
    if taken_started_at and started_at and started_at != taken_started_at:
        return "its replica restarted"
    if observed_at is not None and observed_at < stale_before:
        return "its replica stopped responding"
    return None


def stopped_message(agent_name, method, why):
    """The error of a call lost for the reason `why` (why_lost)."""
    return f"{agent_name}.{method} stopped before it finished: {why}."


class GoneFromRouting:
    """Which replicas left routing_table:replicas for good. A replica counts as gone
    once it stayed out of the table on every pass for GONE_AFTER_HEARTBEATS heartbeat
    intervals, with its Redis reachable all that time, and sent no new heartbeat
    meanwhile. A replica that still reports runs, so the calls it took still finish,
    whatever one read of the table says."""

    def __init__(self):
        # By address: (since when, on the monotonic clock; when its Redis was reachable
        # from, then; its heartbeat's observed_at, then).
        self._missing_since = {}

    def reset(self):
        """Forget every replica, as when nothing has published the table."""
        self._missing_since = {}

    def update(self, missing, observed_at, reachable_since, interval):
        """The addresses in `missing`, those not in routing_table:replicas this pass,
        that are gone. `observed_at` and `reachable_since` give, by address, its last
        heartbeat (None without one) and since when the Redis holding it was
        reachable (None while it is not). `interval` is the heartbeat interval, in
        seconds."""
        now = time.monotonic()
        tracked = {}
        for address in missing:
            seen = observed_at.get(address)
            reachable = reachable_since.get(address)
            first = (now, reachable, seen)
            since, was_reachable, was_seen = self._missing_since.get(address, first)
            # Count again from now after a Redis outage or a new heartbeat.
            if was_reachable != reachable or was_seen != seen:
                since, was_reachable, was_seen = first
            if since == now:
                logger.info(
                    "The replica at %s is not in routing_table:replicas; its calls "
                    "fail if it stays out and stops reporting.",
                    address,
                )
            tracked[address] = (since, was_reachable, was_seen)
        self._missing_since = tracked
        wait = GONE_AFTER_HEARTBEATS * interval
        return {
            address
            for address, (since, reachable, _) in tracked.items()
            if reachable is not None and now - since >= wait
        }


def heartbeats(client, addresses):
    """The heartbeat each of `addresses` has in the Redis of `client`, a redis-py
    client, as (started_at, observed_at): the start time of the process at that
    address and when it last reported. An address with none there, such as a replica
    on another machine, is left out."""
    addresses = sorted(addresses)
    if not addresses:
        return {}
    pipe = client.pipeline(transaction=False)
    for address in addresses:
        pipe.hmget(f"controller:{address}:metrics", "started_at", "observed_at")
    found = {}
    for address, (started_at, observed_at) in zip(addresses, pipe.execute()):
        if started_at is None or observed_at is None:
            continue
        if isinstance(started_at, bytes):
            started_at = started_at.decode()
        found[address] = (started_at, float(observed_at))
    return found


def take_waiting_questions(main, request_id):
    """Take every question `request_id` still waits on off its list in the main Redis,
    `main`, a RedisClient, and yield each as (future_id, address): the address of the
    replica that asked it, None for an entry that names none. Each pop is sent once,
    so a lost reply never takes a question twice."""
    while (raw := main.rpop(f"request:{request_id}:waiting")) is not None:
        try:
            entry = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(entry, dict) and entry.get("future_id"):
            yield entry["future_id"], entry.get("address")
