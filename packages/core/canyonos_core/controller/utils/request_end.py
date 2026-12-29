# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Whether a call has ended (`call_ended`), and how one ends before it finishes, the same
way wherever it is checked: a failed call is recorded with `failure_record`, a lost one
(`LostCalls`) runs again (`may_run_again`) or fails with REPLICA_REMOVED_ERROR and
`stopped_message`, and an ended request's waiting questions are closed
(`take_waiting_questions`)."""

import json
import logging
import time

from canyonos_shared.redis_keys import controller_metrics_key, request_waiting_key
from canyonos_shared.routing import ROUTING_REPLICAS_KEY
from canyonos_shared.values import as_text

logger = logging.getLogger(__name__)

# Heartbeats a replica may miss before the calls it took fail.
HEARTBEAT_MISSED_LIMIT = 6
# Heartbeat intervals out of routing_table:replicas before a replica's calls fail.
GONE_AFTER_HEARTBEATS = 3

# The error of a question whose request ended first; its error_name is REQUEST_FINISHED.
QUESTION_NOT_ANSWERED = "Request finished before the question was answered"

# A root call's taker: the replica's address and its process's start time.
TAKEN_BY_FIELD = "taken_by"
TAKEN_STARTED_AT_FIELD = "taken_started_at"


def call_failed(failed):
    """Whether a call failed, given the `failed` field of its record in Redis."""
    return str(failed) == "1"


def call_ended(result, failed):
    """Whether a call has ended, given the `result` and `failed` fields of its record in
    Redis. An empty result counts, since a call has none until it succeeds."""
    return result is not None or call_failed(failed)


def failure_record(error, error_name, finished_at=None):
    """The fields that say a call failed, in its record and in each message about it.
    `error_name` is None for an error the agent raised itself; `finished_at` is now unless
    the call already has one."""
    record = {
        "failed": 1,
        "error": error,
        "finished_at": finished_at or time.time_ns(),
    }
    if error_name:
        record["error_name"] = error_name
    return record


def why_lost(gone, taken_started_at, heartbeat, stale_before):
    """Why a replica can no longer finish a call it took, or None: it left the routing
    table for good (`gone`), restarted since `taken_started_at`, or last reported in
    `heartbeat` (started_at, observed_at) before `stale_before`."""
    started_at, observed_at = heartbeat
    if gone:
        return "its replica is gone (its machine may have stopped)"
    if taken_started_at and started_at and started_at != taken_started_at:
        return "its replica restarted"
    if observed_at is not None and observed_at < stale_before:
        return "its replica stopped responding"
    return None


def may_run_again(reruns, max_reruns, stateful):
    """Whether a lost call that already ran again `reruns` times may run once more on
    another replica: within its workflow's `max_reruns`, and never for a `stateful`
    agent, whose state was in the lost replica's memory."""
    return not stateful and reruns < max_reruns


def stopped_message(agent_name, method, why):
    """The error of a call lost for the reason `why` (why_lost)."""
    return f"{agent_name}.{method} stopped before it finished: {why}."


class GoneFromRouting:
    """Which replicas left routing_table:replicas for good: out of it on every pass for
    GONE_AFTER_HEARTBEATS heartbeat intervals, with their Redis reachable all that time
    and no new heartbeat meanwhile."""

    def __init__(self):
        # address: (first missing, monotonic; its reachable_since and observed_at then)
        self._missing_since = {}

    def update(self, missing, observed_at, reachable_since, interval):
        """Which addresses in `missing` from routing_table:replicas are gone, given each
        one's last heartbeat in `observed_at` and since when its Redis was reachable in
        `reachable_since`. `interval` is the heartbeat interval, in seconds."""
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
            address for address, (since, _, _) in tracked.items() if now - since >= wait
        }


def heartbeats(client, addresses):
    """The heartbeat each of `addresses` has in the Redis of `client`, a redis-py
    client, as (started_at, observed_at); an address with none there, such as a replica
    on another machine, is left out."""
    addresses = sorted(addresses)
    pipe = client.pipeline(transaction=False)
    for address in addresses:
        pipe.hmget(controller_metrics_key(address), "started_at", "observed_at")
    found = {}
    for address, (started_at, observed_at) in zip(addresses, pipe.execute()):
        if started_at is None or observed_at is None:
            continue
        found[address] = (as_text(started_at), float(observed_at))
    return found


class LostCalls:
    """Finds the calls whose replica can no longer finish them, by the same rules for the
    calls a Local Controller forwarded and the root calls the Global Controller checks.
    Keeps, across passes, which replicas left routing_table:replicas and since when each
    Redis has answered on every pass."""

    def __init__(self):
        # The calls' replicas that left the routing table for good, as of the last pass.
        self.gone = set()
        # The start time in each replica's heartbeat, by address, as of the last pass.
        self.started_at = {}
        # What the last pass judged replicas by: their heartbeats, and when one is stale.
        self._heartbeats = {}
        self._stale_before = 0
        self._gone_from_routing = GoneFromRouting()
        # By Redis (id of its RedisClient): since when it answered, on time.time().
        self._reachable_since = {}

    def redis_unreachable(self):
        """Count every Redis as reachable only from the next `find` on, after a pass that
        Redis failed: replicas could not report then either."""
        self._reachable_since = {}

    def find(self, main, clients, calls, interval, connected=()):
        """Which of `calls` lost their replica, by call ID, each with why (why_lost).
        `calls` has each call's replica address and the start time of the process that
        took it, None when that is unknown or none has yet. The routing table is in
        `main`, a RedisClient; the heartbeats, sent every `interval` seconds, are in
        `clients`, and those of the replicas at `connected` are read too. A replica with
        no heartbeat there is judged by the routing table alone. Raises when `main` does
        not answer."""
        reachable_before, self._reachable_since = self._reachable_since, {}
        published = main.hgetall(ROUTING_REPLICAS_KEY)
        now = time.time()
        if not published:
            # Empty means unpublished (writers list every agent): fail nothing.
            calls, connected = {}, ()
        known = {
            address
            for addresses in published.values()
            for address in json.loads(addresses)
        }
        addresses = {address for address, _ in calls.values()}
        watched = addresses.union(connected)
        reachable = {id(main): reachable_before.get(id(main), now)}
        # Each address's newest heartbeat, and since when the Redis it is in answered.
        newest = {}
        reachable_since = dict.fromkeys(addresses, reachable[id(main)])
        for client in clients if watched else ():
            try:
                found = heartbeats(client.client, watched)
            except Exception as e:
                if client is main:
                    raise
                logger.warning("Could not read replica heartbeats: %s", e)
                continue
            since = reachable[id(client)] = reachable_before.get(id(client), now)
            for address, heartbeat in found.items():
                if address not in newest or heartbeat[1] > newest[address][1]:
                    newest[address] = heartbeat
                    reachable_since[address] = since
        self._reachable_since = reachable
        self.started_at = {
            address: started_at for address, (started_at, _) in newest.items()
        }
        self.gone = self._gone_from_routing.update(
            addresses - known,
            {address: observed_at for address, (_, observed_at) in newest.items()},
            reachable_since,
            interval,
        )
        # Time its Redis was down doesn't count: no replica could report then.
        self._heartbeats = {
            address: (started_at, max(observed_at, reachable_since[address]))
            for address, (started_at, observed_at) in newest.items()
        }
        self._stale_before = now - HEARTBEAT_MISSED_LIMIT * interval
        lost = {
            call_id: self._why_lost(address, taken_started_at)
            for call_id, (address, taken_started_at) in calls.items()
        }
        return {call_id: why for call_id, why in lost.items() if why is not None}

    def _why_lost(self, address, taken_started_at):
        return why_lost(
            address in self.gone,
            taken_started_at,
            self._heartbeats.get(address, (None, None)),
            self._stale_before,
        )

    def restarted(self, address):
        """Whether the replica at `address`, which the last pass found lost for a call,
        only restarted: its new process is up and can take the call again."""
        return self._why_lost(address, None) is None


def take_waiting_questions(main, request_id):
    """Take every question `request_id` still waits on off its list in `main`, the main
    Redis, and yield each as (future_id, address of the replica that asked it, or None).
    Each pop is sent once, so a lost reply never takes a question twice."""
    while (raw := main.rpop(request_waiting_key(request_id))) is not None:
        try:
            entry = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(entry, dict) and entry.get("future_id"):
            yield entry["future_id"], entry.get("address")
