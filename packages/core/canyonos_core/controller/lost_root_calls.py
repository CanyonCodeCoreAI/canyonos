# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The Global Controller's check of each open request's root call: when its replica can
no longer finish it (request_end.LostCalls), the request ends with REPLICA_REMOVED_ERROR,
or the call runs again on another replica when it may (request_end.may_run_again)."""

import json
import logging
import random
import secrets

from canyonos_core.controller import governance
from canyonos_core.controller.utils import request_end
from canyonos_core.controller.utils.redis_client import write_unless_locked
from canyonos_shared.failure_codes import REPLICA_REMOVED_ERROR
from canyonos_shared.redis_keys import future_key, request_context_key
from canyonos_shared.routing import ROUTING_ADDRESSES_KEY, is_stateful

logger = logging.getLogger(__name__)


class LostRootCalls:
    """Ends each open request whose root call's replica was lost."""

    def __init__(self):
        self._lost_calls = request_end.LostCalls()

    def rerun(self, main, request_id, root_id, lost_address, send):
        """Send root call `root_id`, lost at `lost_address`, to another replica with
        `send(address, payload)` when it may run again (request_end.may_run_again).
        False when it may not, so the request ends; True when sent or when no replica
        is up yet."""
        key = future_key(root_id)
        record = main.hgetall(key)
        agent_name = record.get("service") or ""
        max_reruns = governance.max_reruns(main.client, agent_name)
        reruns = int(record.get("reruns") or 0)
        may_run_again = request_end.may_run_again(
            reruns, max_reruns, is_stateful(main, agent_name)
        )
        if not may_run_again or not record.get("args"):
            return False
        # The lost address stays: a replica restarted in place comes back at it.
        addresses = json.loads(main.hget(ROUTING_ADDRESSES_KEY, agent_name) or "[]")
        if not addresses:
            logger.info(
                "No replica of %s is up to run request %s again; trying next pass.",
                agent_name,
                request_id,
            )
            return True
        taken_started_at = record.get(request_end.TAKEN_STARTED_AT_FIELD)
        # Taken off the lost replica first, so the next pass doesn't send it again.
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
        context = main.get(request_context_key(request_id))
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
        """End each request in `taken` (check_open_requests; None when `main` did not
        answer it) whose root call's replica was lost, with `end_request`, or rerun it
        with `send`. `clients` hold the replicas' heartbeats, sent every `interval`
        seconds."""
        if taken is None:
            self._lost_calls.redis_unreachable()
            return
        lost = self._lost_calls.find(
            main,
            clients,
            {
                root_id: (address, taken_started_at)
                for _, root_id, _, _, address, taken_started_at in taken
            },
            interval,
        )
        for request_id, root_id, agent, method, address, _ in taken:
            why = lost.get(root_id)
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
