# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The Local Controller's gRPC server: accepts Execute requests and results from other
controllers and hands them to the Local Controller."""
# Local Controller Frontend - gRPC Server
# Accepts incoming Execute requests and pushes them into a Python queue for processing.

import grpc
from concurrent import futures
import os
from threading import Thread
import json
import queue
import logging
import sys

# Add generated grpc_stubs to the path (Docker context copies them directly to /app)
sys.path.insert(0, ".")
sys.path.insert(0, "/app")
sys.path.insert(0, os.path.abspath("grpc_stubs"))

import local_controller_pb2
import local_controller_pb2_grpc

try:
    from canyonos_core.controller.utils.redis_client import (
        REQUEST_ENDED_REPLY,
        RESULT_DROPPED_MESSAGE,
        count_dropped,
        write_unless_locked,
    )
except ImportError:
    from redis_client import (
        REQUEST_ENDED_REPLY,
        RESULT_DROPPED_MESSAGE,
        count_dropped,
        write_unless_locked,
    )

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


EXECUTE_DEDUP_TTL_SECONDS = 3600
DEDUP_TIMEOUT_SECONDS = 1


def _already_holds(redis, future_id, result, failed):
    """True when this Redis already has the outcome a WriteResult brings: the same
    result, or a failure for a failure."""
    record = redis.hgetall(f"future:{future_id}") or {}
    if failed:
        return str(record.get("failed")) == "1"
    return result is not None and record.get("result") == result


# Every Execute answer carries the replica's process start time in this trailing
# metadata, so the sender can tell when another process later runs at that address.
STARTED_AT_METADATA = "canyonos-started-at"


class LocalControllerServicer(local_controller_pb2_grpc.LocalControllerServicer):
    """gRPC servicer that accepts requests and pushes them into a queue."""

    def __init__(self, my_address="unknown", started_at=None):
        self.request_queue = queue.Queue()
        self.my_address = my_address
        # This process's start time, sent back with every Execute answer so the sender
        # can tell when this replica later restarts (LocalController._note_started_at).
        self.started_at = started_at
        # Redis client for writing results back to local Redis
        redis_host = os.environ.get("CANYONOS_REDIS_HOST", "localhost")
        redis_port = int(os.environ.get("CANYONOS_REDIS_PORT", 6379))
        try:
            from canyonos_core.controller.utils.redis_client import RedisClient
        except ImportError:
            from redis_client import RedisClient
        self.redis = RedisClient(host=redis_host, port=redis_port, patient=True)
        # For Execute's duplicate check, which must answer within the sender's forward
        # timeout (2 s), so it never waits out a Redis outage: it queues the call instead.
        self._dedup_redis = RedisClient(
            host=redis_host, port=redis_port, timeout=DEDUP_TIMEOUT_SECONDS
        )
        # Set by LocalController: fans a just-arrived result out to this machine's
        # consumers. Signature: on_result(future_id, request_id, result, failed, error_message).
        self.on_result = None
        # Set by LocalController: called with the request id when a root call's result arrives.
        self.on_request_done = None
        # Set by LocalController: governance's verdict on a call's first hop, a
        # Refusal that fails its future or None. Signature: admit(payload_dict).
        self.admit = None
        # Set by LocalController while a stateless replica drains: forwarded work is refused.
        self.refusing = False
        # Requests with calls bound here by affinity, until the Global Controller's
        # cleanup locks them (LocalController._release_cleaned_requests).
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
        # Pinned to another replica whose address now reaches this one, as a removed
        # container's IP given to its replacement does: never queued, so the sender's
        # retry routes it again.
        if forwarded and payload["route_to"] != self.my_address:
            context.abort(
                grpc.StatusCode.UNAVAILABLE,
                f"This is {self.my_address}, not {payload['route_to']}",
            )
        # Only forwarded work is turned away; this replica's own calls still run.
        if self.refusing and forwarded:
            # Never queued, so the sender's retry picks another replica.
            context.abort(grpc.StatusCode.UNAVAILABLE, "Replica is draining")
        if self._already_accepted(request.response):
            logger.info("Execute: duplicate delivery of a queued request, skipping.")
            return local_controller_pb2.JsonResponse(
                response="Request queued successfully"
            )
        # Later hops trust the first, which already admitted the call.
        if isinstance(payload, dict) and not forwarded and self.admit:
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
        return local_controller_pb2.JsonResponse(response="Request queued successfully")

    def _already_accepted(self, payload):
        """Tells Execute whether this replica has already accepted a given request, so a request delivered twice isn't run twice."""
        # The sender retries on UNAVAILABLE, which can follow a delivery whose reply was lost.
        try:
            future_id = json.loads(payload).get("future_id")
        except (ValueError, AttributeError):
            return False
        if not future_id:
            return False
        key = f"execute:{self.my_address}:{future_id}:accepted"
        try:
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
                # Replicas sharing a Redis share each future's consumers, so a value
                # this Redis already holds has been sent to all of them. Relaying it
                # again would bounce it between two consumers of the same future.
                repeat = _already_holds(self.redis, future_id, result, failed)
                request_id = data.get("request_id")
                # On a consumer's machine this record is a copy of a future made
                # elsewhere. Listing it under its request, in the same step, lets this
                # machine's cleanup delete it with the rest of the request (CAN-1006).
                listed = (
                    [("SADD", f"request:{request_id}:futures", future_id)]
                    if request_id
                    else []
                )
                # The check for a request the Global Controller ended is part of the
                # write, so a result arriving as it ends the request cannot replace it.
                written = write_unless_locked(
                    self.redis.client,
                    request_id,
                    *listed,
                    ("HSET", f"future:{future_id}", data),
                    unless_ended=f"future:{future_id}",
                )
                if written == REQUEST_ENDED_REPLY:
                    logger.info(
                        "WriteResult: request %s already ended, keeping its failure",
                        data.get("request_id"),
                    )
                    return local_controller_pb2.JsonResponse(response="Result written")
                if written is None:
                    # Cleanup locked the request: nothing was stored, and a consumer
                    # still waiting gets the failure instead of a value no record holds.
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
                # Relay the just-arrived value to any consumers registered on
                # this machine (the origin is where consumer sets live). This is
                # what walks the value hop-by-hop through the graph.
                if self.on_result:
                    self.on_result(
                        future_id,
                        data.get("request_id"),
                        result=result,
                        failed=failed,
                        error_message=error_message,
                        **({"relay": False} if repeat else {}),
                    )
                # Only a root call's own record has an empty parent; a failure note has none.
                if data.get("parent") == "" and data.get("request_id"):
                    # On its own thread, so the sender never waits on the request's end.
                    Thread(
                        target=self.on_request_done,
                        args=(data["request_id"],),
                        daemon=True,
                    ).start()
            else:
                logger.error("WriteResult: missing future_id in %s", data)
        except Exception as e:
            logger.error("WriteResult failed: %s", e)
        return local_controller_pb2.JsonResponse(response="Result written")


def start_server(port=50051, my_address="unknown", started_at=None):
    """Start the gRPC server."""
    try:
        from canyonos_core.controller.utils.grpc_options import (
            GRPC_SERVER_OPTIONS,
            add_server_port,
        )
    except ImportError:
        from grpc_options import GRPC_SERVER_OPTIONS, add_server_port

    servicer = LocalControllerServicer(my_address=my_address, started_at=started_at)

    # Several, so incoming calls and returning results do not wait on each other.
    server = grpc.server(
        futures.ThreadPoolExecutor(max_workers=8), options=GRPC_SERVER_OPTIONS
    )
    local_controller_pb2_grpc.add_LocalControllerServicer_to_server(servicer, server)
    add_server_port(server, port)
    server.start()
    logger.info(f"Local controller frontend started on port {port}")

    return server, servicer


if __name__ == "__main__":
    server, request_queue = start_server()
    try:
        server.wait_for_termination()
    except KeyboardInterrupt:
        logger.info("Shutting down server...")
        server.stop(0)
