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
import math
import queue
import logging
import sys

# Add generated grpc_stubs to the path (Docker context copies them directly to /app)
sys.path.insert(0, ".")
sys.path.insert(0, "/app")
sys.path.insert(0, os.path.abspath("grpc_stubs"))

import local_controller_pb2
import local_controller_pb2_grpc

from canyonos_core.llm_gateway.budget import REQUEST_KEYS as BUDGET_KEYS

try:
    from canyonos_core.controller.utils.redis_client import write_unless_locked
except ImportError:
    from redis_client import write_unless_locked

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


POLL_INTERVAL_SECONDS = float(os.environ.get("CANYONOS_POLL_INTERVAL", 5))
FUTURE_CLEANUP_GRACE_MULTIPLIER = 3
FUTURE_CLEANUP_GRACE_MIN_SECONDS = 30
# Redis EXPIRE rejects floats, so ceil() converts the TTL to a next whole number (e.g. 2.1 -> 3).
FUTURE_CLEANUP_GRACE_SECONDS = math.ceil(
    max(
        FUTURE_CLEANUP_GRACE_MIN_SECONDS,
        POLL_INTERVAL_SECONDS * FUTURE_CLEANUP_GRACE_MULTIPLIER,
    )
)
EXECUTE_DEDUP_TTL_SECONDS = 3600
RESULT_TTL_SECONDS = 24 * 3600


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
        self.redis = RedisClient(host=redis_host, port=redis_port)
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
        # Requests with calls bound here by affinity, until the GC reports them done.
        self.open_requests = set()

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
            if not self.redis.set(key, "1", nx=True, ex=EXECUTE_DEDUP_TTL_SECONDS):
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
                write_unless_locked(
                    self.redis.client,
                    data.get("request_id"),
                    ("HSET", f"future:{future_id}", data),
                )
                if failed:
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

    def Cleanup(self, request, context):
        """Trigger async cleanup for one or more completed requests."""
        try:
            data = json.loads(request.response)
            request_ids = data.get("request_ids")

            if request_ids:
                # Process the cleanup batch asynchronously so the RPC returns immediately.
                def _cleanup_batch():
                    for request_id in request_ids:
                        self.open_requests.discard(request_id)
                        try:
                            self._cleanup_request(request_id)
                        except Exception as e:
                            logger.error(
                                "Cleanup failed for request %s: %s", request_id, e
                            )

                Thread(target=_cleanup_batch, daemon=True).start()
            else:
                logger.warning("Cleanup: missing request_id(s) in payload")
        except Exception as e:
            logger.error("Cleanup: failed to parse payload: %s", e)
        return local_controller_pb2.JsonResponse(response="Cleanup triggered")

    def _cleanup_request(self, request_id):
        """Expire a request's consolidated future hashes and bookkeeping and lock its keys
        against later writes for a day, once the GC has marked its telemetry delivered,
        and keep its outcome a day for /status."""
        delivered_key = f"telemetry:delivered:{request_id}"
        # The GC sends Cleanup for a request on every cycle until its keys are gone,
        # to every replica. Its marker gets a TTL last, after every key it vouches for:
        # with one, the request's cleanup is already done and need not be redone.
        if self.redis.ttl(delivered_key) > 0:
            return
        if not self.redis.get(delivered_key):
            logger.info(
                "Telemetry for request %s is not yet delivered; skipping cleanup.",
                request_id,
            )
            return

        # Atomically claim cleanup — prevents duplicate work when multiple LCs share a Redis
        lock_key = f"request:{request_id}:cleanup_lock"
        if not self.redis.setnx(lock_key, self.my_address):
            logger.info(
                "Cleanup for request %s already claimed by another LC, skipping.",
                request_id,
            )
            return

        try:
            futures_key = f"request:{request_id}:futures"
            future_ids = self.redis.smembers(futures_key)

            # Keep the request's outcome for /status after its futures expire.
            root_id = self.redis.get(f"request:{request_id}:future")
            if root_id:
                record = self.redis.hgetall(f"future:{root_id}")
                outcome = {
                    key: record[key]
                    for key in ("result", "failed", "error", "error_message")
                    if key in record
                }
                self.redis.hset_multiple(f"request:{request_id}:result", outcome)
                self.redis.expire(f"request:{request_id}:result", RESULT_TTL_SECONDS)

            keys_to_expire = [
                futures_key,
                f"request:{request_id}:future",
                f"request:{request_id}:context",
                f"request:{request_id}:waiting",
                *(f"request:{request_id}:{part}" for part in BUDGET_KEYS),
            ]
            for fid in future_ids:
                keys_to_expire.extend(
                    [
                        f"future:{fid}",
                        f"future:{fid}:children",
                        f"future:{fid}:consumers",
                    ]
                )
            # The marker goes last so it never expires before the futures it vouches
            # for -- the GC would otherwise re-mark them delivered with no expiry.
            keys_to_expire.append(delivered_key)
            # In the same step, lock the request so no late write recreates its keys.
            pipe = self.redis.client.pipeline(transaction=True)
            for key in keys_to_expire:
                pipe.expire(key, FUTURE_CLEANUP_GRACE_SECONDS, nx=True)
            pipe.set(f"request:{request_id}:locked", 1, ex=RESULT_TTL_SECONDS)
            pipe.execute()
            logger.info(
                "Scheduled %d future(s) for request %s to expire in %ds",
                len(future_ids),
                request_id,
                FUTURE_CLEANUP_GRACE_SECONDS,
            )

            # Clean up affinity bindings for this request
            self.redis.delete(f"affinity:{request_id}")
            logger.info("Cleaned up affinity bindings for request %s", request_id)
        finally:
            # Always release the lock, even if cleanup partially failed
            self.redis.delete(lock_key)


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
