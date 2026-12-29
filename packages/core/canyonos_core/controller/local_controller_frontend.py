# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The Local Controller's gRPC server: accepts Execute requests and results from other
controllers and hands them to the Local Controller."""

import grpc
from collections.abc import Callable
from concurrent import futures
import os
from threading import Thread
import json
import queue
import logging
import threading
import time
from typing import TYPE_CHECKING

import local_controller_pb2
import local_controller_pb2_grpc
from canyonos_shared.redis_address import default_redis_host, default_redis_port
from canyonos_shared.values import as_text

from canyonos_shared.redis_keys import future_key, request_futures_key

try:
    from canyonos_core.controller.utils.redis_client import (
        REQUEST_ENDED_REPLY,
        RESULT_DROPPED_MESSAGE,
        WRITE_ONCE_SECONDS,
        count_dropped,
        impatient,
        write_unless_locked,
    )
    from canyonos_core.controller.utils.request_end import (
        TAKEN_BY_FIELD,
        TAKEN_STARTED_AT_FIELD,
        call_failed,
    )
except ImportError:
    from redis_client import (
        REQUEST_ENDED_REPLY,
        RESULT_DROPPED_MESSAGE,
        WRITE_ONCE_SECONDS,
        count_dropped,
        impatient,
        write_unless_locked,
    )
    from canyonos_request_end import TAKEN_BY_FIELD, TAKEN_STARTED_AT_FIELD, call_failed

if TYPE_CHECKING:
    from canyonos_core.controller.governance import Refusal

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


EXECUTE_DEDUP_TTL_SECONDS = 3600
DEDUP_TIMEOUT_SECONDS = 1


def _already_holds(redis, future_id, result, failed):
    """True when this Redis already has the outcome a WriteResult brings: the same
    result, or a failure for a failure."""
    record = redis.hgetall(future_key(future_id)) or {}
    if failed:
        return call_failed(record.get("failed"))
    return result is not None and record.get("result") == result


# How long Execute waits on the main Redis to record that this replica took a root call.
TAKE_TIMEOUT_SECONDS = 3
QUEUED = "Request queued successfully"
# What Execute decides for a root call (_take_root_call).
RUN, TAKEN, REFUSED = "run", "taken", "refused"


def root_taken_key(future_id, rerun=None):
    """The key in the main Redis that says a replica took a root call. A send retried
    after a lost reply finds it and runs nowhere else. A deliberate new send of the
    call, with a new `rerun` token, has its own key, so a replica takes it again."""
    if rerun:
        return f"execute:{future_id}:{rerun}:taken"
    return f"execute:{future_id}:taken"


# Every Execute answer carries the replica's process start time in this trailing
# metadata, so the sender can tell when another process later runs at that address.
STARTED_AT_METADATA = "canyonos-started-at"


# Sends an arrived result to this machine's consumers; `relay` is False for a repeat.
OnResult = Callable[[str, str | None, str | None, int, str, bool], None]
# Finishes a request whose root call ended here: (future_id, request_id).
OnRequestDone = Callable[[str, str], None]
# Governance's verdict on a call's first hop: a Refusal that fails its future, or None.
Admit = Callable[[dict], "Refusal | None"]


class LocalControllerServicer(local_controller_pb2_grpc.LocalControllerServicer):
    """gRPC servicer that accepts requests and pushes them into a queue."""

    def __init__(
        self,
        *,
        on_result: OnResult,
        on_request_done: OnRequestDone,
        admit: Admit,
        my_address="unknown",
        started_at=None,
    ):
        self.request_queue = queue.Queue()
        self.my_address = my_address
        self.started_at = started_at
        redis_host = default_redis_host()
        redis_port = default_redis_port()
        try:
            from canyonos_core.controller.utils.redis_client import RedisClient
        except ImportError:
            from redis_client import RedisClient
        self.redis = RedisClient(host=redis_host, port=redis_port, patient=True)
        # For Execute's duplicate check, which must answer within the sender's 2 s timeout.
        self._dedup_redis = RedisClient(
            host=redis_host, port=redis_port, timeout=DEDUP_TIMEOUT_SECONDS
        )
        # The main machine's Redis, which holds each root call's record (_take_root_call).
        main_address = os.environ.get("CANYONOS_BUDGET_REDIS")
        if main_address:
            main_host, _, main_port = main_address.rpartition(":")
            main_host, main_port = main_host, int(main_port)
        else:
            main_host, main_port = redis_host, redis_port
        self._take_redis = RedisClient(
            host=main_host, port=main_port, timeout=TAKE_TIMEOUT_SECONDS
        )
        # The root calls this process took and queued, by root_taken_key, with when.
        self._taken_here = {}
        self._taken_here_lock = threading.Lock()
        self.on_result = on_result
        self.on_request_done = on_request_done
        self.admit = admit
        # Set by LocalController while a stateless replica drains: forwarded work is refused.
        self.refusing = False
        # Set by LocalController while this replica drains: a new request's root call is refused.
        self.draining = False
        # Requests with calls bound here by affinity, until cleanup locks them.
        self.open_requests = set()
        # Set by LocalController: the replica's metrics hash, where a dropped result is counted.
        self.metrics_key = None

    def Execute(self, request, context):
        """Accept an Execute request and push it into the queue."""
        logger.info(f"Received request: {request.response}")
        if self.started_at:
            context.set_trailing_metadata(((STARTED_AT_METADATA, self.started_at),))
        try:
            payload = json.loads(request.response)
        except ValueError:
            payload = None
        forwarded = isinstance(payload, dict) and "route_to" in payload
        # For a replica whose IP this one reused; the sender's retry routes it again.
        if forwarded and payload["route_to"] != self.my_address:
            context.abort(
                grpc.StatusCode.UNAVAILABLE,
                f"This is {self.my_address}, not {payload['route_to']}",
            )
        # A root call, one with no parent, starts a new request, which the CanyonOS API sends.
        root = isinstance(payload, dict) and not payload.get("parent")
        if root and not forwarded:
            try:
                decision = self._take_root_call(payload)
            except Exception as e:
                logger.warning(
                    "Execute: could not record that this replica took root call %s: %s",
                    payload.get("future_id"),
                    e,
                )
                # Maybe recorded: the sender sends it here again (ABORTED), not elsewhere.
                context.abort(
                    grpc.StatusCode.ABORTED, "Could not record the call. Send it again."
                )
            if decision == REFUSED:
                # Never taken, so the sender's retry picks another replica.
                context.abort(grpc.StatusCode.UNAVAILABLE, "Replica is draining")
            if decision == TAKEN:
                logger.info("Execute: root call already taken, skipping.")
                return local_controller_pb2.JsonResponse(response=QUEUED)
        else:
            # Only forwarded work and new requests not accepted yet are turned away.
            refused = (self.refusing and forwarded) or (self.draining and root)
            if self._already_accepted(request.response, take=not refused):
                logger.info(
                    "Execute: duplicate delivery of a queued request, skipping."
                )
                return local_controller_pb2.JsonResponse(response=QUEUED)
            if refused:
                # Never queued, so the sender's retry picks another replica.
                context.abort(grpc.StatusCode.UNAVAILABLE, "Replica is draining")
        # Later hops trust the first, which already admitted the call.
        if isinstance(payload, dict) and not forwarded:
            refusal = self.admit(payload)
            if refusal:
                return local_controller_pb2.JsonResponse(
                    response=json.dumps(
                        {
                            "refused": {
                                "error_name": refusal.error_name,
                                "error": refusal.message,
                            }
                        }
                    )
                )
        self.request_queue.put(request.response)
        return local_controller_pb2.JsonResponse(response=QUEUED)

    def _take_root_call(self, payload):
        """Record in the main Redis that this replica takes a root call, once per send.
        Returns RUN when this replica queues it now, TAKEN when a replica already did,
        REFUSED when it drains and nothing took it. Raises when the main Redis is down."""
        future_id = payload.get("future_id")
        request_id = payload.get("request_id")
        if not future_id:
            # Left to _process_request, which reports it as MalformedRequest.
            return REFUSED if self.draining else RUN
        key = root_taken_key(future_id, payload.get("rerun"))
        client = self._take_redis.client
        with impatient():
            self._forget_taken(None)
            with self._taken_here_lock:
                if key in self._taken_here:
                    return TAKEN
                # Listed before the write, so a copy arriving meanwhile is not queued too.
                self._taken_here[key] = time.monotonic()
            try:
                if self.draining:
                    if not client.exists(key):
                        self._forget_taken(key)
                        return REFUSED
                    reply = "already written"
                else:
                    reply = write_unless_locked(
                        client,
                        request_id,
                        (
                            "HSET",
                            future_key(future_id),
                            {
                                TAKEN_BY_FIELD: self.my_address,
                                TAKEN_STARTED_AT_FIELD: self.started_at or "",
                            },
                        ),
                        once_key=key,
                    )
                if reply is None:
                    # Its request already finished: nothing to run.
                    self._forget_taken(key)
                    return TAKEN
                if as_text(reply) != "already written":
                    return RUN
                # Taken already: run it only if this process took it and its answer was lost.
                taken_by, taken_started_at = (
                    as_text(value)
                    for value in client.hmget(
                        future_key(future_id), TAKEN_BY_FIELD, TAKEN_STARTED_AT_FIELD
                    )
                )
                if taken_by == self.my_address and taken_started_at == (
                    self.started_at or ""
                ):
                    return RUN
                self._forget_taken(key)
                return TAKEN
            except Exception:
                self._forget_taken(key)
                raise

    def _forget_taken(self, key):
        """Drop `key`, when given, from the root calls this process took, and any entry
        older than the main Redis keeps root_taken_key."""
        oldest = time.monotonic() - WRITE_ONCE_SECONDS
        with self._taken_here_lock:
            self._taken_here.pop(key, None)
            for stale in [k for k, at in self._taken_here.items() if at < oldest]:
                del self._taken_here[stale]

    def _already_accepted(self, payload, take=True):
        """Whether this replica already took the call, so a redelivery runs once; with
        `take`, a call not taken yet is marked taken now."""
        # The sender retries on UNAVAILABLE, which can follow a delivery whose reply was lost.
        try:
            future_id = json.loads(payload).get("future_id")
        except (ValueError, AttributeError):
            return False
        if not future_id:
            return False
        # A call rerun after its replica was lost has its own `rerun` token, and key.
        rerun = json.loads(payload).get("rerun")
        attempt = f"{future_id}:{rerun}" if rerun else future_id
        key = f"execute:{self.my_address}:{attempt}:accepted"
        try:
            if not take:
                return bool(self._dedup_redis.client.exists(key))
            if not self._dedup_redis.set(
                key, "1", nx=True, ex=EXECUTE_DEDUP_TTL_SECONDS
            ):
                return True
        except Exception as e:
            logger.warning("Execute: dedup check failed, queueing anyway: %s", e)
        return False

    def WriteResult(self, request, context):
        """Accept a result or error from a remote controller and write it to local Redis."""
        try:
            data = json.loads(request.response)
            future_id = data.get("future_id")
            result = data.get("result")
            failed = int(bool(data.get("failed", 0)))
            error_message = data.get("error") or ""

            logger.info(
                f"WriteResult: received result for future {future_id}: {result}"
            )
            if not result:
                logger.warning(
                    f"WriteResult received empty/None result for future {future_id} from {context.peer()}"
                )

            if future_id:
                # A value already in this Redis was sent to all its consumers.
                repeat = _already_holds(self.redis, future_id, result, failed)
                request_id = data.get("request_id")
                # Listed under its request, so this machine's cleanup deletes this copy too.
                listed = (
                    [("SADD", request_futures_key(request_id), future_id)]
                    if request_id
                    else []
                )
                # In the same write: a request the Global Controller ended keeps its failure.
                written = write_unless_locked(
                    self.redis.client,
                    request_id,
                    *listed,
                    ("HSET", future_key(future_id), data),
                    unless_ended=future_key(future_id),
                )
                if written == REQUEST_ENDED_REPLY:
                    logger.info(
                        "WriteResult: request %s already ended, keeping its failure",
                        data.get("request_id"),
                    )
                    return local_controller_pb2.JsonResponse(response="Result written")
                if written is None:
                    # Cleanup locked the request: nothing was stored, so consumers get a failure.
                    logger.warning(
                        "WriteResult: request %s already finished, so the %s of future "
                        "%s was dropped",
                        data.get("request_id"),
                        "failure" if failed else "result",
                        future_id,
                    )
                    if self.metrics_key and request_id:
                        try:
                            count_dropped(
                                self.redis.client,
                                self.metrics_key,
                                request_id,
                                future_id,
                            )
                        except Exception as e:
                            logger.warning("Could not count a dropped result: %s", e)
                    if not failed:
                        result, failed = None, 1
                        error_message = RESULT_DROPPED_MESSAGE
                elif failed:
                    logger.info("WriteResult: wrote error for future %s", future_id)
                elif result is not None:
                    logger.info(
                        "WriteResult: wrote result for future %s, result %s",
                        future_id,
                        result,
                    )
                self.on_result(
                    future_id,
                    data.get("request_id"),
                    result,
                    failed,
                    error_message,
                    not repeat,
                )
                # Only a root call's own record has an empty parent; a question's failure has none.
                if data.get("parent") == "" and data.get("request_id"):
                    # On its own thread, so the sender never waits on the request's end.
                    Thread(
                        target=self.on_request_done,
                        args=(future_id, data["request_id"]),
                        daemon=True,
                    ).start()
            else:
                logger.error("WriteResult: missing future_id in %s", data)
        except Exception as e:  # noqa: BLE001
            logger.error("WriteResult failed: %s", e)
        return local_controller_pb2.JsonResponse(response="Result written")


def start_server(
    port: int,
    *,
    on_result: OnResult,
    on_request_done: OnRequestDone,
    admit: Admit,
    my_address="unknown",
    started_at=None,
):
    """Start the gRPC server with the Local Controller's callbacks set before its first call."""
    try:
        from canyonos_core.controller.utils.grpc_options import (
            GRPC_SERVER_OPTIONS,
            add_server_port,
        )
    except ImportError:
        from grpc_options import GRPC_SERVER_OPTIONS, add_server_port

    servicer = LocalControllerServicer(
        on_result=on_result,
        on_request_done=on_request_done,
        admit=admit,
        my_address=my_address,
        started_at=started_at,
    )

    # Several, so incoming calls and returning results do not wait on each other.
    server = grpc.server(
        futures.ThreadPoolExecutor(max_workers=8), options=GRPC_SERVER_OPTIONS
    )
    local_controller_pb2_grpc.add_LocalControllerServicer_to_server(servicer, server)
    add_server_port(server, port)
    server.start()
    logger.info(f"Local controller frontend started on port {port}")

    return server, servicer
