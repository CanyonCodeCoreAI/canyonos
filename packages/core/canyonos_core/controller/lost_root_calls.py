# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The Global Controller's check of each open request's root call.

The CanyonOS API sends a request's root call to a replica of its agent, which records
on the call, in the main Redis, its address and the start time of its process. When
that replica can no longer finish the call (request_end.why_lost), the request ends at
once with REPLICA_REMOVED_ERROR, instead of at its time limit. When the workflow's
`max_reruns` allows another run, the call is sent to another replica of its agent
instead: it runs again from the start and reuses the calls its earlier run made. The Local Controller
makes the same check of the calls it sends to other replicas, with the same rules and
words.

A replica's heartbeat is in its own machine's Redis. Time a Redis was not reachable
counts as no missed heartbeat, since no replica could report then.
"""

import json
import logging
import random
import secrets
import time

from canyonos_core.controller import governance
from canyonos_core.controller.utils import request_end
from canyonos_core.controller.utils.redis_client import write_unless_locked
from canyonos_shared.failure_codes import REPLICA_REMOVED_ERROR
from canyonos_shared.routing import ROUTING_ADDRESSES_KEY, ROUTING_REPLICAS_KEY

logger = logging.getLogger(__name__)


class LostRootCalls:
    """Ends each open request whose root call's replica was lost. Keeps, across
    passes, which replicas are out of routing_table:replicas and since when each Redis
    was reachable."""

    def __init__(self):
        self._gone_from_routing = request_end.GoneFromRouting()
        # By Redis (id of its RedisClient): since when it answered, on time.time().
        self._reachable_since = {}

    def _since(self, client, now):
        return self._reachable_since.setdefault(id(client), now)

    def rerun(self, main, request_id, root_id, lost_address, send):
        """Send root call `root_id`, which the replica at `lost_address` can no longer
        finish, to another replica of its agent with `send(address, payload)`, when
        its workflow's `max_reruns` allows one more run. Returns False when it does
        not, so the request ends. True when it was sent, and also when no replica is
        up yet: the next pass tries again, until the request's time limit ends it."""
        key = f"future:{root_id}"
        record = main.hgetall(key)
        agent_name = record.get("service") or ""
        max_reruns = governance.workflow_limit(
            main.client,
            governance.MAX_RERUNS_KEY,
            agent_name.split(".", 1)[0],
            0,
        )
        reruns = int(record.get("reruns") or 0)
        if reruns >= max_reruns or not record.get("args"):
            return False
        # Removed and draining replicas are left out. The lost address stays: a
        # replica restarted in place (Docker, a Kubernetes pod) comes back at it.
        addresses = json.loads(main.hget(ROUTING_ADDRESSES_KEY, agent_name) or "[]")
        if not addresses:
            logger.info(
                "No replica of %s is up to run request %s again; trying next pass.",
                agent_name,
                request_id,
            )
            return True
        taken_started_at = record.get(request_end.TAKEN_STARTED_AT_FIELD)
        # Counted and taken off the lost replica before it is sent, so the next pass
        # does not send it again while the new replica takes it (_note_root_taken).
        if (
            write_unless_locked(
                main.client,
                request_id,
                ("HINCRBY", key, "reruns", 1),
                (
                    "HDEL",
                    key,
                    request_end.TAKEN_BY_FIELD,
                    request_end.TAKEN_STARTED_AT_FIELD,
                ),
            )
            is None
        ):
            # Cleanup locked it: the request already finished.
            return True
        context = main.get(f"request:{request_id}:context")
        payload = {
            "future_id": root_id,
            "request_id": request_id,
            "parent": "",
            "service": agent_name,
            "function": record.get("method"),
            "args": json.loads(record["args"]),
            "future_args": [],
            "future_refs": [],
            "created_at": record.get("created_at"),
            # A token of its own, so a replica that kept its address takes it again.
            "rerun": secrets.token_hex(4),
            # Recorded where it runs, so a drain there knows how many runs it had.
            "reruns": reruns + 1,
            **({"baggage": {"context": json.loads(context)}} if context else {}),
        }
        address = random.choice(addresses)
        try:
            reply = send(address, json.dumps(payload))
        except Exception as e:
            logger.warning(
                "Could not send request %s's root call to %s again: %s",
                request_id,
                address,
                e,
            )
            # Back on the lost replica, so the next pass tries again.
            write_unless_locked(
                main.client,
                request_id,
                ("HINCRBY", key, "reruns", -1),
                (
                    "HSET",
                    key,
                    {
                        request_end.TAKEN_BY_FIELD: lost_address,
                        request_end.TAKEN_STARTED_AT_FIELD: taken_started_at or "",
                    },
                ),
            )
            return True
        try:
            refused = (json.loads(reply) or {}).get("refused")
        except (TypeError, ValueError, AttributeError):
            refused = None
        if refused:
            logger.warning(
                "%s refused request %s's root call: %s", address, request_id, refused
            )
            return False
        logger.warning(
            "Running request %s's root call %s again on %s, run %d of %d.",
            request_id,
            root_id,
            address,
            reruns + 2,
            max_reruns + 1,
        )
        return True

    def check(self, main, clients, interval, end_request, taken, send=None):
        """End every open request in `taken` whose root call's replica was lost: each
        (request_id, root_id, agent, method, taken_by, taken_started_at), as
        request_deadlines.check_open_requests returns them from the `main` Redis, or
        None when it could not read them. End it with `end_request(request_id, root_id,
        message, error_name=..., lost_address=...)`, or run its root call again with
        `send` when its workflow allows (rerun).
        `clients` are every machine's Redis, where the replicas' heartbeats are, and
        `interval` is their heartbeat interval, in seconds."""
        now = time.time()
        try:
            if taken is None:
                raise RuntimeError("the main Redis did not answer")
            published = main.hgetall(ROUTING_REPLICAS_KEY)
        except Exception as e:
            self._reachable_since.pop(id(main), None)
            logger.warning("Could not read the open requests' root calls: %s", e)
            return
        main_since = self._since(main, now)
        if not published:
            # Nothing has published the table (every writer lists each agent, even one
            # with no replica): failing every call as gone would be the wrong answer.
            self._gone_from_routing.reset()
            return
        if not taken:
            self._gone_from_routing.update(set(), {}, {}, interval)
            return
        known = {
            address
            for addresses in published.values()
            for address in json.loads(addresses)
        }
        addresses = {call[4] for call in taken}
        # Each address's newest heartbeat, and since when the Redis it is in answered.
        heartbeats = {}
        reachable_since = {address: main_since for address in addresses}
        for client in {id(client): client for client in clients}.values():
            try:
                found = request_end.heartbeats(client.client, addresses)
            except Exception as e:
                self._reachable_since.pop(id(client), None)
                logger.warning("Could not read replica heartbeats: %s", e)
                continue
            since = self._since(client, now)
            for address, heartbeat in found.items():
                if address not in heartbeats or heartbeat[1] > heartbeats[address][1]:
                    heartbeats[address] = heartbeat
                    reachable_since[address] = since
        missing = {address for address in addresses if address not in known}
        gone = self._gone_from_routing.update(
            missing,
            {address: heartbeats.get(address, (None, None))[1] for address in missing},
            {address: reachable_since[address] for address in missing},
            interval,
        )
        stale_before = now - request_end.HEARTBEAT_MISSED_LIMIT * interval
        for request_id, root_id, agent, method, address, taken_started_at in taken:
            started_at, observed_at = heartbeats.get(address, (None, None))
            if observed_at is not None:
                # Time its Redis was down doesn't count: no replica could report then.
                observed_at = max(observed_at, reachable_since[address])
            why = request_end.why_lost(
                address in gone,
                taken_started_at,
                (started_at, observed_at),
                stale_before,
            )
            if why is None:
                continue
            if send is not None and self.rerun(
                main, request_id, root_id, address, send
            ):
                continue
            logger.warning(
                "Ending request %s: its root call %s %s at %s.",
                request_id,
                root_id,
                why,
                address,
            )
            end_request(
                request_id,
                root_id,
                request_end.stopped_message(agent, method, why),
                error_name=REPLICA_REMOVED_ERROR,
                lost_address=address,
            )
