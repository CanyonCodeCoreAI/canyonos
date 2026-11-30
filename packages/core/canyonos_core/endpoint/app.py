# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The endpoint container's HTTP server and the controller that forwards its calls.

`main` runs a local controller with no agent, which routes each call to a replica
of the served agent, and gunicorn workers built by `worker_app`, which queue those
calls and report their results. Every route but a webhook's, which its provider's
signature checks instead, needs the machine's API key, when the deploy set one.
"""

import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid

import psycopg
import redis
from flask import Flask, jsonify, request

from canyonos_core.auth import API_KEY_HASH_KEY, bearer_key, key_matches
from canyonos_core.controller import canyonos_context
from canyonos_core.controller.future import Future
from canyonos_core.controller.local_controller import (
    LocalController,
    shutdown_grace_seconds,
)
from canyonos_core.controller.utils.postgres_writer import DASHBOARD_DATABASE_URL
from canyonos_core.controller.utils.redis_client import RedisClient
from canyonos_core.endpoint import (
    ENDPOINT_CPUS,
    ENDPOINT_PORT,
    WEBHOOKS_KEY,
    agent_path,
    route_path,
    webhook_path,
)
from canyonos_core.endpoint.webhooks import MAX_WEBHOOK_BODY_BYTES, answer_webhook
from canyonos_core.schema import qualified_name

import local_controller_pb2

logger = logging.getLogger(__name__)

# How many requests each worker serves at once; the rest wait for a free thread.
WORKER_THREADS = 16
# How long a Redis call may take before the request is answered without it, so an
# unreachable Redis is a quick 503 rather than a hung request.
REDIS_TIMEOUT_SECONDS = 2
# How often each worker rereads the webhooks the Global Controller published.
WEBHOOKS_REFRESH_SECONDS = 5
NOT_READY = (
    "The endpoint is starting; the Global Controller has not published the API key yet"
)
MISSING_KEY = (
    "This endpoint needs the machine's API key, sent as the header Authorization: "
    "Bearer <your api key>. It is the key passed to `canyonos deploy --api-key`"
)
INVALID_KEY = "This is not the API key this endpoint was deployed with"
# How many questions `GET /questions` lists at most, the oldest first, so its answer
# stays bounded however many requests wait.
MAX_LISTED_QUESTIONS = 1000


def _api_key_hash(redis_client) -> str | None:
    """The API key hash the Global Controller published, "" when the deploy set no
    key, or None while it is missing or Redis cannot be read."""
    try:
        return redis_client.get(API_KEY_HASH_KEY)
    except redis.RedisError as error:
        logger.warning("Could not read the API key hash from Redis: %s", error)
        return None


def _refusal(code: str, message: str, status: int):
    """A request refused before it reached its route, in the governance refusal's
    shape; a 401 also names the scheme it takes."""
    response = jsonify({"error": message, "error_name": code})
    response.status_code = status
    if status == 401:
        response.headers["WWW-Authenticate"] = "Bearer"
    return response


def _waiting_key(request_id):
    return f"request:{request_id}:waiting"


def _now_ms():
    return time.time_ns() // 1_000_000


def _live(entry, now_ms):
    """Whether a waiting question still has someone waiting for its answer: one past
    its `expires_at` was given up on by the agent that asked it."""
    return entry.get("expires_at") is None or entry["expires_at"] > now_ms


def _waiting_questions(raw_entries):
    """The questions in a request's waiting list, oldest first, leaving out those
    nobody waits for any more."""
    now_ms = _now_ms()
    entries = [json.loads(raw) for raw in reversed(raw_entries)]
    return [entry for entry in entries if _live(entry, now_ms)]


def _question_view(entry):
    """One waiting question as `/status` and `/questions` list it: its id (the
    asking future's), what it asks, the answer it takes, the agent that asked when
    known, and when it was asked and stops being waited for, in epoch milliseconds."""
    view = {
        "id": entry["future_id"],
        "question": entry["question"].get("question"),
        "input_schema": entry["question"].get("input_schema"),
        "asked_at": entry.get("asked_at"),
    }
    if entry.get("agent"):
        view["agent"] = entry["agent"]
    if entry.get("expires_at") is not None:
        view["expires_at"] = entry["expires_at"]
    return view


def _take_question(redis_client, request_id, question_id):
    """Remove one of the request's waiting questions and return its future id: the
    one `question_id` names, else the oldest still waited for. None when there is
    no such question waiting."""
    key = _waiting_key(request_id)
    now_ms = _now_ms()
    if question_id is None:
        while (raw := redis_client.rpop(key)) is not None:
            entry = json.loads(raw)
            if _live(entry, now_ms):
                return entry["future_id"]
        return None
    for raw in redis_client.lrange(key):
        entry = json.loads(raw)
        if entry["future_id"] != question_id or not _live(entry, now_ms):
            continue
        # LREM removes it once, so of two answers at once only one gets it.
        return question_id if redis_client.lrem(key, 1, raw) else None
    return None


def _all_waiting_questions(redis_client):
    """Every question waiting in this workflow group's Redis, with its request id,
    oldest first, up to MAX_LISTED_QUESTIONS of them."""
    # SCAN returns a key twice when Redis resizes its table meanwhile.
    keys = sorted(set(redis_client.scan_keys(_waiting_key("*"))))
    questions = [
        {"request_id": key.split(":")[1], **_question_view(entry)}
        for key, raw_entries in zip(keys, redis_client.lists(keys))
        for entry in _waiting_questions(raw_entries)
    ]
    questions.sort(key=lambda question: question["asked_at"] or 0)
    return questions[:MAX_LISTED_QUESTIONS]


def _record_from_dashboard(request_id):
    """Look up a finished request's root span in the dashboard's Postgres, shaped like
    its future record; empty when it isn't there or the database can't be reached. An
    empty DASHBOARD_DATABASE_URL means there is no database to look in (the operator
    sets it so on Kubernetes), so this answers at once instead of waiting on DNS."""
    if not DASHBOARD_DATABASE_URL:
        return {}
    try:
        with psycopg.connect(DASHBOARD_DATABASE_URL, connect_timeout=2) as conn:
            row = conn.execute(
                "select output, status_code, status_message from otel_spans"
                " where trace_id = %s and parent_span_id is null limit 1",
                (request_id,),
            ).fetchone()
    except Exception as e:
        logger.warning("Dashboard lookup for request %s failed: %s", request_id, e)
        return {}
    if row is None:
        return {}
    output, status_code, status_message = row
    if status_code == "STATUS_CODE_ERROR":
        return {"failed": "1", "error": status_message}
    return {"result": output}


def create_app(routes, redis_client):
    """Build the Flask app that queues calls to each route's agent method at
    `POST /<workflow_id>` and `POST /<workflow>/<agent>/<method>`, refusing a body that lacks one of the method's
    declared `arguments`, and to each webhook's the Global Controller published at
    `POST /<workflow_id>/webhooks/<provider>`, and reports their results at
    `GET /status/<request_id>`; `POST /answer/<request_id>` answers that request's oldest
    waiting question, or the one `?question=<id>` names, and `GET /questions` lists every
    waiting question. Every route but a webhook's first needs the machine's API key, when
    the deploy set one."""
    app = Flask("canyonos-endpoint")
    served = {
        path: route
        for route in routes
        for path in (route_path(route), agent_path(route))
    }
    served_webhooks = {}
    paths = ", ".join(f"POST {route_path(route)}" for route in routes)

    def load_webhooks():
        """Replace the served webhooks with those the Global Controller published at
        WEBHOOKS_KEY, keeping the last ones when Redis cannot be read."""
        nonlocal served_webhooks
        try:
            published = redis_client.get(WEBHOOKS_KEY)
        except redis.RedisError as error:
            logger.warning("Keeping the last webhooks; could not read them: %s", error)
            return
        served_webhooks = {
            webhook_path(webhook): webhook for webhook in json.loads(published or "[]")
        }

    def refresh_webhooks():
        while True:
            time.sleep(WEBHOOKS_REFRESH_SECONDS)
            load_webhooks()

    load_webhooks()
    threading.Thread(
        target=refresh_webhooks, name="webhooks-refresh", daemon=True
    ).start()

    @app.before_request
    def require_the_api_key():
        """Refuse a request without the machine's API key, before its body is read; a
        CORS preflight and a webhook carry none and need none."""
        if request.method == "OPTIONS" or request.endpoint == "handle_webhook":
            return None
        expected_hash = _api_key_hash(redis_client)
        if expected_hash is None:
            return _refusal("auth.not_ready", NOT_READY, 503)
        if not expected_hash:
            return None
        key = bearer_key(request.headers.get("Authorization", ""))
        if key is None:
            return _refusal("auth.missing_key", MISSING_KEY, 401)
        if not key_matches(key, expected_hash):
            logger.info("Refused %s %s: auth.invalid_key", request.method, request.path)
            return _refusal("auth.invalid_key", INVALID_KEY, 401)
        return None

    @app.errorhandler(404)
    def not_found(_error):
        """Answer an unknown route with a JSON error naming the served routes."""
        return jsonify({"error": f"Not found; this endpoint serves {paths}"}), 404

    @app.errorhandler(405)
    def method_not_allowed(_error):
        """Answer a known route called with the wrong HTTP method with a JSON error."""
        return jsonify(
            {"error": f"Method not allowed; this endpoint serves {paths}"}
        ), 405

    @app.errorhandler(413)
    def body_too_large(_error):
        """Answer a webhook whose body is over its cap with a JSON error."""
        return jsonify(
            {"error": f"Body over the {MAX_WEBHOOK_BODY_BYTES} byte webhook limit"}
        ), 413

    @app.route("/<workflow_id>", methods=["POST"])
    @app.route("/<workflow>/<agent>/<method>", methods=["POST"])
    @app.route("/answer/<request_id>", methods=["POST"])
    def handle_request(
        workflow_id=None, workflow=None, agent=None, method=None, request_id=None
    ):
        path = f"/{workflow_id}" if workflow_id else f"/{workflow}/{agent}/{method}"
        if not request_id and path not in served:
            return not_found(None)
        # Parsed with stdlib json because Flask replaces decode errors with a
        # generic "Bad Request".
        raw_body = request.get_data(cache=True)
        if raw_body:
            try:
                kwargs = json.loads(raw_body)
            except json.JSONDecodeError:
                logger.warning("Invalid JSON in request body.", exc_info=True)
                return jsonify({"error": "Invalid JSON in request body"}), 400
            if not isinstance(kwargs, dict):
                return jsonify({"error": "Request body must be a JSON object"}), 400
        else:
            kwargs = {}

        if request_id:
            question_id = request.args.get("question") or None
            future_id = _take_question(redis_client, request_id, question_id)
            if future_id is None:
                error = (
                    f"Request {request_id} is not waiting for input"
                    if question_id is None
                    else f"Question {question_id} of request {request_id} is not "
                    "waiting for an answer"
                )
                return jsonify({"error": error}), 409
            # The endpoint's controller passes it on to the agent that asked.
            Future._get_stub().WriteResult(
                local_controller_pb2.JsonResponse(
                    response=json.dumps(
                        {
                            "future_id": future_id,
                            "result": json.dumps(kwargs),
                            "finished_at": time.time_ns(),
                        }
                    )
                )
            )
            logger.info("Answered question %s of request %s", future_id, request_id)
            return jsonify({"request_id": request_id}), 202

        context = kwargs.pop("_context", {})
        if not isinstance(context, dict):
            return jsonify({"error": "_context must be a JSON object"}), 400
        route = served[path]
        arguments = route.get("arguments") or []
        missing = [name for name in arguments if name not in kwargs]
        if missing:
            return jsonify(
                {
                    "error": f"Missing argument(s) {', '.join(missing)}; "
                    f"POST {path} takes {', '.join(arguments)}"
                }
            ), 400
        return queue_call(route, kwargs, context)

    @app.route("/<workflow_id>/webhooks/<provider>", methods=["POST"])
    def handle_webhook(workflow_id, provider):
        path = f"/{workflow_id}/webhooks/{provider}"
        if path not in served_webhooks:
            # Added since the last refresh, or published after this worker started.
            load_webhooks()
        webhook = served_webhooks.get(path)
        if webhook is None:
            return not_found(None)
        return answer_webhook(webhook, request, redis_client, queue_call)

    def queue_call(route, kwargs, context=None):
        """Queue a root call to a route's or webhook's agent method with `kwargs`, keeping
        its `context` for the call; answer 202 with its request id, or 403 when
        governance refuses it."""
        request_id = uuid.uuid4().hex
        if context:
            redis_client.set(f"request:{request_id}:context", json.dumps(context))

        canyonos_context.set_request_id(request_id)
        agent = qualified_name(route["workflow"], route["agent"])
        method = route["method"]
        future = Future(parent=None, agent_name=agent, method=method, args=kwargs)
        redis_client.set(f"request:{request_id}:future", future.id)
        if future.refusal:
            logger.info(
                "Refused request %s for %s.%s: %s",
                request_id,
                agent,
                method,
                future.refusal["error"],
            )
            return jsonify(
                {
                    "request_id": request_id,
                    "error": future.refusal["error"],
                    "error_name": future.refusal["error_name"],
                }
            ), 403

        logger.info(
            "Queued request %s for %s.%s with arguments %s",
            request_id,
            agent,
            method,
            sorted(kwargs),
        )
        return jsonify({"request_id": request_id}), 202

    @app.route("/status/<request_id>", methods=["GET"])
    def get_status(request_id):
        """Report a request's status, and its result or error once it has one, or the
        question it is waiting on."""
        future_id = redis_client.get(f"request:{request_id}:future")
        record = (
            redis_client.hgetall(f"future:{future_id}")
            if future_id
            else redis_client.hgetall(f"request:{request_id}:result")
            or _record_from_dashboard(request_id)
        )
        if not record:
            return jsonify({"error": "Request not found"}), 404

        response = {"request_id": request_id, "status": "pending"}

        if str(record.get("failed")) == "1":
            response["status"] = "error"
            response["error"] = record.get("error")
        elif record.get("result"):
            response["status"] = "done"
            response["result"] = json.loads(record["result"])
        elif waiting := _waiting_questions(
            redis_client.lrange(_waiting_key(request_id))
        ):
            response["status"] = "input_required"
            response["question"] = waiting[0]["question"]
            response["questions"] = [_question_view(entry) for entry in waiting]

        return jsonify(response), 200

    @app.route("/questions", methods=["GET"])
    def list_questions():
        """List every question waiting for a person's answer in this workflow group,
        oldest first, each with its request id and its own id for
        `POST /answer/<request_id>?question=<id>`."""
        return jsonify({"questions": _all_waiting_questions(redis_client)}), 200

    return app


def worker_app():
    """Build the app each gunicorn worker serves from the container's env, reading
    Redis through a client that gives up after REDIS_TIMEOUT_SECONDS."""
    return create_app(
        json.loads(os.environ["CANYONOS_ENDPOINT_ROUTES"]),
        RedisClient(
            host=os.environ.get("CANYONOS_REDIS_HOST", "localhost"),
            port=int(os.environ.get("CANYONOS_REDIS_PORT", 6379)),
            timeout=REDIS_TIMEOUT_SECONDS,
        ),
    )


def main():
    """Start the forwarding local controller and a gunicorn worker per CPU serving the
    endpoint; report healthy once its port accepts connections, and exit, reported
    failed, when gunicorn or the controller stops.

    SIGTERM, which reaches only this process, stops gunicorn first: it takes no new
    connections and finishes its requests, each of which queues its call through the
    controller. The controller then drains as any replica does, and the process exits 0.
    """
    logging.basicConfig(level=logging.INFO)
    controller = LocalController(publish_ready=False)
    server = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "gunicorn",
            "--bind",
            f"0.0.0.0:{ENDPOINT_PORT}",
            "--workers",
            str(ENDPOINT_CPUS),
            "--worker-class",
            "gthread",
            "--threads",
            str(WORKER_THREADS),
            "canyonos_core.endpoint.app:worker_app()",
        ]
    )
    remove_at = None

    def stop_serving(signum, frame):
        nonlocal remove_at
        remove_at = remove_at or time.time() + shutdown_grace_seconds()
        server.terminate()

    signal.signal(signal.SIGTERM, stop_serving)
    controller_thread = threading.Thread(
        target=controller.run, name="endpoint-controller", daemon=True
    )
    controller_thread.start()
    while server.poll() is None:
        try:
            socket.create_connection(("127.0.0.1", ENDPOINT_PORT), timeout=1).close()
        except OSError:
            time.sleep(0.1)
            continue
        controller.mark_ready()
        break
    server.wait()
    if remove_at is not None:
        controller.drain_until(remove_at)
        controller_thread.join()
        sys.exit(0)
    controller.mark_failed()
    sys.exit(server.returncode)
