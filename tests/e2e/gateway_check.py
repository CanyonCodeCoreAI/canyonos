# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Checks an agent replica's LLM gateway and proxy from inside its container.

Runs a fake OpenAI-compatible server in the container, reached by the container's
hostname so calls go through the proxy, and checks that LLM calls reach the gateway
(their tokens land on the future in Redis), that streams arrive chunk by chunk, that a
child process is caught too, that other calls pass through, that a call addressed to
OpenAI goes to the suite's replay stand-in instead, that a call or log line that
ends after its future expired leaves no key behind, that the prices the global controller
published load, that the model and provider the workflow's router picks for
an agent function replace the ones its calls ask for, that a future's copy is cleaned up
with its request, that a cleanup lock with no TTL does not hold off its request's
cleanup, that calls whose cost can't be recorded are counted with a reason, and
that a killed gateway comes back. The futures it records tokens on are deleted from Redis
when it ends, whether it passed or not.

Usage (inside the replica, beside a copy of the Global Controller's
controller/utils/request_cleanup.py, which no replica image carries): python gateway_check.py
With `outage-call`, it makes one model call while the host has Redis paused and prints
its future id; with `outage-check <future_id>`, after Redis is back, it checks the
gateway delivered that call's tokens.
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
import types
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import redis

FAKE_PORT = 18080
FAKE_URL = f"http://{socket.gethostname()}:{FAKE_PORT}"
GATEWAY_HEALTH = "http://127.0.0.1:8081/healthz"
GATEWAY_PYTHON = "/opt/canyonos-gateway/bin/python"
RESTART_TIMEOUT = 90
CONFIG_TIMEOUT = 20
USAGE = {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8}
# The provider the fake provider says answered, as an LLM marketplace names one.
PROVIDER = "Fake"
# Goes to the suite's OpenRouter stand-in, whose fastest provider is Swift, cheapest Thrift.
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
# Goes to the suite's replay stand-in, tests/e2e/replay.py, which marks every answer
# with REPLAY_HEADER; it has no saved response for NOT_RECORDED_MODEL.
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
REPLAY_HEADER = "X-E2E-Replay"
NOT_RECORDED_MODEL = "e2e-not-recorded"
ROUTER_URLS_KEY = "router:urls"
# The fake provider's replies as the workflow's router, by workflow group and function.
ROUTES = {}
# The workflow's router in the gateway's `router:urls`, but for its url.
ROUTED = {"workflow_group_id": "group", "picks": ["provider", "model"]}
# A model the fake provider answers 400 for, as one that refuses what a call asks for.
REFUSED_MODEL = "refused-model"
# A model the fake provider answers with no token usage.
NO_USAGE_MODEL = "no-usage-model"
# A model CanyonOS has a price for, so a call to it has a cost.
PRICED_MODEL = "gpt-5-nano"
# Where the gateway's missing-cost counts are, by workflow name (llm_gateway/ledger.py).
GAPS_KEY = "request:cost_gaps:{workflow}"
# How long the gateway may take to send its counts (ledger.RETRY_SECONDS, plus margin).
GAPS_TIMEOUT = 15
WORDS = ("one", "two", "three")
seen = []
router_asks = []
created = []


class FakeProvider(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def send_chunk(self, data):
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        self.wfile.flush()

    def send_json(self, reply, status=200):
        out = json.dumps(reply)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out.encode())

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
        if self.path == "/route":
            router_asks.append(body)
            self.send_json(
                ROUTES.get((body["workflow_group_id"], body["function"]), {})
            )
            return
        seen.append((self.path, body))
        if body.get("model") == REFUSED_MODEL:
            self.send_json({"error": {"message": "this model refuses it"}}, 400)
            return
        if not body.get("stream"):
            reply = {"model": body.get("model"), "provider": PROVIDER, "choices": []}
            if body.get("model") != NO_USAGE_MODEL:
                reply["usage"] = USAGE
            self.send_json(reply)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for word in WORDS:
            delta = {
                "provider": PROVIDER,
                "choices": [{"index": 0, "delta": {"content": word}}],
            }
            self.send_chunk(f"data: {json.dumps(delta)}\n\n".encode())
            time.sleep(1)
        if (body.get("stream_options") or {}).get("include_usage"):
            self.send_chunk(
                f"data: {json.dumps({'choices': [], 'usage': USAGE})}\n\n".encode()
            )
        self.send_chunk(b"data: [DONE]\n\n")
        self.send_chunk(b"")


def new_future():
    """A future for one check, created in Redis as the Local Controller creates a call's
    future before it runs, and noted so it is deleted at the end."""
    created.append(uuid.uuid4().hex)
    REDIS.hset(f"future:{created[-1]}", "id", created[-1])
    return created[-1]


def write_only_servicer():
    """A Local Controller servicer that writes the results it receives to Redis and
    hands them to no Local Controller: no consumer, request end or admission check."""
    return LocalControllerServicer(
        on_result=lambda *_: None,
        on_request_done=lambda *_: None,
        admit=lambda _: None,
        my_address="gateway-check",
    )


def post(
    path,
    body,
    future_id,
    function=None,
    request_id=None,
    reservation=None,
    timeout=30,
):
    """POST through the container's proxy, as agent code would, to a fake provider path
    or a full address, with the headers for `future_id`, `function`, `request_id` and
    `reservation` (of that request's budget) that are given."""
    headers = {"Content-Type": "application/json"}
    if future_id:
        headers["x-canyonos-future-id"] = future_id
    if function:
        headers["x-canyonos-function"] = function
    if request_id:
        headers["x-canyonos-request-id"] = request_id
    if reservation:
        headers["x-canyonos-reservation"] = reservation
    request = urllib.request.Request(
        path if path.startswith("https://") else FAKE_URL + path,
        data=json.dumps(body).encode(),
        headers=headers,
        method="POST",
    )
    return urllib.request.urlopen(request, timeout=timeout)


def tokens(future_id):
    """The input and output tokens the gateway recorded on a future, waiting briefly since
    a stream's are written after its last chunk; None if nothing was recorded."""
    for _ in range(10):
        future = REDIS.hgetall(f"future:{future_id}")
        if "gen_ai.usage.input_tokens" in future:
            return int(future["gen_ai.usage.input_tokens"]), int(
                future["gen_ai.usage.output_tokens"]
            )
        time.sleep(0.5)
    return None


def check(name, ok, detail=""):
    print(f"{'ok' if ok else 'FAIL'}: {name} {detail}".rstrip())
    if not ok:
        sys.exit(1)


def _refusal(error):
    try:
        return json.loads(error.read().decode())
    except (UnicodeDecodeError, ValueError):
        return {}


def _wait_for_denial(name, body, reason_prefix, reason_suffix=None):
    """Wait for the gateway's Redis refresh, then prove its refused call was not forwarded."""
    deadline = time.monotonic() + CONFIG_TIMEOUT
    last_response = None
    while time.monotonic() < deadline:
        future = new_future()
        before = len(seen)
        try:
            post("/v1/chat/completions", body, future).read()
        except urllib.error.HTTPError as error:
            refusal = _refusal(error)
            reason = refusal.get("message")
            matched = isinstance(reason, str) and (
                reason == reason_prefix
                if reason_suffix is None
                else reason.startswith(reason_prefix) and reason.endswith(reason_suffix)
            )
            if error.code == 403 and matched:
                check(
                    f"{name} returns the policy reason",
                    refusal.get("error", {}).get("message") == reason,
                    refusal,
                )
                check(
                    f"{name} never reaches its provider",
                    len(seen) == before,
                    seen[before:],
                )
                return
            # The gateway may still have the prior policy between Redis refreshes.
            # In particular, the first new 403 can name the previous policy.
            last_response = {"code": error.code, "refusal": refusal}
        except OSError as error:
            check(f"{name} reaches the gateway", False, error)
        else:
            last_response = {"code": 200, "provider_calls": seen[before:]}
        time.sleep(0.5)
    check(f"{name} refreshes in time", False, last_response)


def _wait_for_allowed_control(body):
    """Wait for an allowed config and prove the one successful request reaches the fake host."""
    deadline = time.monotonic() + CONFIG_TIMEOUT
    last_refusal = None
    while time.monotonic() < deadline:
        future = new_future()
        before = len(seen)
        try:
            post("/v1/chat/completions", body, future).read()
        except urllib.error.HTTPError as error:
            last_refusal = _refusal(error)
            time.sleep(0.5)
            continue
        except OSError as error:
            check("the allowed control reaches the gateway", False, error)
        check(
            "the allowed control reaches its provider",
            len(seen) == before + 1 and seen[-1][1] == body,
            seen[before:],
        )
        return
    check("the allowed control refreshes in time", False, last_refusal)


def _set_llms(config):
    REDIS.set("llms:config", json.dumps(config))


def _restore_llms(raw):
    if raw is None:
        REDIS.delete("llms:config")
    else:
        REDIS.set("llms:config", raw)


def check_llm_policy():
    """Exercise configured policy through the deployed gateway and fake upstream."""
    saved = REDIS.get("llms:config")
    agent = os.environ["CANYONOS_AGENT_NAME"]
    try:
        denied_model = "fake-model"
        _set_llms(
            {
                "restricted": {
                    "model_id": denied_model,
                    "agents": {"AnotherAgent": None},
                }
            }
        )
        _wait_for_denial(
            "an agent denied a model",
            {"model": denied_model, "messages": []},
            f"canyonos denied: {agent} is not allowed to use restricted",
        )

        cap = 0.0001
        _set_llms(
            {
                "capped": {
                    "model_id": "gpt-5-nano",
                    "max_tokens": 1000,
                    "agents": {agent: cap},
                }
            }
        )
        _wait_for_denial(
            "a call over its per-request cap",
            {"model": "gpt-5-nano", "messages": [], "max_tokens": 1000},
            f"canyonos denied: {agent} call to capped could cost up to $",
            f"over its ${cap} per-request cap",
        )

        _set_llms(
            {
                "allowed": {
                    "model_id": "gpt-5-nano",
                    "agents": {agent: None},
                }
            }
        )
        _wait_for_allowed_control(
            {"model": "gpt-5-nano", "messages": [], "max_tokens": 1000}
        )
    finally:
        _restore_llms(saved)


def _openrouter_provider(function):
    """The provider that served an OpenRouter call from `function` that asks, as an
    agent after speed would, for the fastest."""
    body = {"model": "fake-model", "messages": [], "provider": {"sort": "throughput"}}
    with post(OPENROUTER_URL, body, new_future(), function=function) as response:
        return json.loads(response.read())["provider"]


def _wait_for_openrouter_provider(function, name):
    """Call OpenRouter as `function` until the provider `name` serves the call, which a
    change to the router URLs takes one gateway refresh to bring about, and return the
    last provider that did."""
    deadline = time.monotonic() + CONFIG_TIMEOUT
    while True:
        served = _openrouter_provider(function)
        if served == name or time.monotonic() >= deadline:
            return served
        time.sleep(0.5)


def _post_until(body, function, done):
    """Send `body` as `function` until `done()` holds, which a change to the router URLs
    takes one gateway refresh to bring about, and return the last reply."""
    deadline = time.monotonic() + CONFIG_TIMEOUT
    while True:
        reply = json.loads(
            post("/v1/chat/completions", body, new_future(), function=function).read()
        )
        if done() or time.monotonic() >= deadline:
            return reply
        time.sleep(0.5)


def check_model_router():
    """Point the agent's workflow at a router, as its `router:` setting does, and prove the
    gateway sets the model and provider it picks for one agent function on that
    function's calls and on no other call, tells the router each call's request and
    future, applies only the picks the workflow asks for, sends a call its model refuses
    again on the call's own model, and sends calls as written when the router doesn't
    answer."""
    saved = REDIS.get(ROUTER_URLS_KEY)
    agent = os.environ["CANYONOS_AGENT_NAME"]
    workflow = agent.partition(".")[0]
    request_id = uuid.uuid4().hex
    ROUTES[("group", f"{agent}.check")] = {
        "model": "routed-model",
        "provider": {"order": ["thrift"]},
    }
    try:
        REDIS.delete(ROUTER_URLS_KEY)
        served = _wait_for_openrouter_provider("check", "Swift")
        check(
            "an OpenRouter call with no router goes out as written",
            served == "Swift",
            served,
        )
        future = new_future()
        body = {
            "model": "fake-model",
            "messages": [],
            "provider": {"sort": "throughput"},
        }
        with post(OPENROUTER_URL, body, future, function="check") as response:
            served = json.loads(response.read())["provider"]
        prefix = REDIS.hget(f"future:{future}", "price_prefix")
        check(
            "an OpenRouter call is priced at the provider that answered it",
            prefix == f"openrouter/{served}",
            prefix,
        )
        REDIS.set(
            ROUTER_URLS_KEY,
            json.dumps({workflow: {**ROUTED, "url": FAKE_URL}}),
        )
        served = _wait_for_openrouter_provider("check", "Thrift")
        check(
            "the router's provider replaces the one the call asks for",
            served == "Thrift",
            served,
        )
        served = _openrouter_provider("other")
        check(
            "another function's OpenRouter call goes out as written",
            served == "Swift",
            served,
        )
        body = {
            "model": "fake-model",
            "messages": [],
            "provider": {"sort": "throughput"},
        }
        future = new_future()
        post(
            "/v1/chat/completions",
            body,
            future,
            function="check",
            request_id=request_id,
        ).read()
        check(
            "the router's model replaces the one the call asks for",
            seen[-1][1]["model"] == "routed-model",
            seen[-1],
        )
        check(
            "the same function's call to another host keeps its provider",
            seen[-1][1].get("provider") == {"sort": "throughput"},
            seen[-1],
        )
        check(
            "the router is told the call's request and future",
            router_asks[-1].get("request_id") == request_id
            and router_asks[-1].get("future_id") == future,
            router_asks[-1],
        )
        REDIS.set(
            ROUTER_URLS_KEY,
            json.dumps({workflow: {**ROUTED, "url": FAKE_URL, "picks": ["provider"]}}),
        )
        _post_until(body, "check", lambda: seen[-1][1]["model"] == "fake-model")
        kept = seen[-1]
        served = _openrouter_provider("check")
        check(
            "a workflow whose router picks only providers keeps its calls' models",
            served == "Thrift" and kept[1]["model"] == "fake-model",
            (served, kept),
        )
        REDIS.set(ROUTER_URLS_KEY, json.dumps({workflow: {**ROUTED, "url": FAKE_URL}}))
        ROUTES[("group", f"{agent}.check")] = {"model": REFUSED_MODEL}
        reply = _post_until(
            body, "check", lambda: seen[-2][1]["model"] == REFUSED_MODEL
        )
        check(
            "a call the router's model refuses goes out again on its own model",
            [call[1]["model"] for call in seen[-2:]] == [REFUSED_MODEL, "fake-model"]
            and reply["model"] == "fake-model",
            (seen[-2:], reply),
        )
        down = f"http://{socket.gethostname()}:1"
        REDIS.set(
            ROUTER_URLS_KEY,
            json.dumps({workflow: {**ROUTED, "url": down}}),
        )
        served = _wait_for_openrouter_provider("check", "Swift")
        check(
            "a call goes out as written when its router doesn't answer",
            served == "Swift",
            served,
        )
    finally:
        REDIS.delete(ROUTER_URLS_KEY, f"request:{request_id}:cost")
        if saved:
            REDIS.set(ROUTER_URLS_KEY, saved)


def check_late_writes():
    """Prove a call and a log line record tokens, cost and a log while their request
    runs, change nothing once the request's real cleanup has run, and recreate none of
    its keys once they are gone; and that a reserved call, a budget change, a result, a
    new call and a waiter on the finished request change nothing or fail at once."""
    request_id, future = uuid.uuid4().hex, new_future()
    future_key, cost_key = f"future:{future}", f"request:{request_id}:cost"
    log_key = f"{future_key}:logs"
    reserved_key = f"request:{request_id}:reserved"
    REDIS.sadd(f"request:{request_id}:futures", future)
    client = RedisClient(
        os.environ["CANYONOS_REDIS_HOST"], int(os.environ["CANYONOS_REDIS_PORT"])
    )
    late = logging.getLogger("late")
    late.setLevel(logging.INFO)
    late.addHandler(LogHandler(client))
    canyonos_context.set_request_id(request_id)
    canyonos_context.set_current_future_id(future)
    body = {"model": "fake-model", "messages": []}

    def write_late(line):
        post("/v1/chat/completions", body, future, request_id=request_id).read()
        late.info(line)

    write_late("a line while the request runs")
    check("a call records its request's cost", REDIS.exists(cost_key))
    check("a log line reaches its running future", REDIS.exists(log_key))
    # A call still in flight when the request finishes.
    REDIS.hset(reserved_key, "late-call", 1)
    marker = f"telemetry:delivered:{request_id}"
    REDIS.set(marker, "1", ex=60)
    servicer = write_only_servicer()
    futures_key = f"request:{request_id}:futures"
    late_future = uuid.uuid4().hex
    late_key = f"future:{late_future}"
    cleanup_requests(client, [request_id])
    write_unless_locked(
        REDIS,
        request_id,
        ("HSET", late_key, "request_id", request_id),
        ("SADD", futures_key, late_future),
    )
    check(
        "cleanup deletes the request keys and refuses a future registered after it",
        not REDIS.exists(
            future_key, log_key, cost_key, reserved_key, marker, futures_key, late_key
        ),
    )
    write_late("a line after cleanup")
    check(
        "a call and a log line after cleanup recreate no key",
        not REDIS.exists(future_key, log_key, cost_key),
    )
    post("/v1/chat/completions", body, future, None, request_id, "late-call").read()
    check(
        "a reserved call after cleanup recreates no budget key",
        not REDIS.exists(reserved_key, cost_key),
    )
    before = gaps()
    priced = {"model": PRICED_MODEL, "messages": []}
    post("/v1/chat/completions", priced, future, request_id=request_id).read()
    after = wait_for_gaps(
        lambda now: now.get("late_cost", 0) > before.get("late_cost", 0)
    )
    check(
        "a priced call after cleanup adds its cost to the late cost",
        after.get("late_calls", 0) > before.get("late_calls", 0)
        and after.get("late_cost", 0) > before.get("late_cost", 0),
        (before, after),
    )
    check(
        "a call after cleanup that adds to the late cost recreates no request key",
        not REDIS.exists(future_key, cost_key, reserved_key),
    )
    budget = Budget(
        os.environ["CANYONOS_REDIS_HOST"], os.environ["CANYONOS_REDIS_PORT"]
    )
    budget.raise_and_reserve(request_id, "late-reserve", 1.0, 1.0)
    budget.switch_model(request_id, "other-model")
    budget.set_spend_approved(request_id, True)
    check(
        "a reservation, model switch or spend answer after cleanup writes nothing",
        not REDIS.exists(
            reserved_key,
            cost_key,
            *(
                f"request:{request_id}:{key}"
                for key in ("max_cost", "switched_to", "spend_approved")
            ),
        ),
    )
    try:
        Future(None, "agent", "method")
        refused = ""
    except AgentCallError as error:
        refused = str(error)
    check("a new call on a finished request is refused", "already finished" in refused)
    waited = []

    def wait():
        try:
            wait_for_result(client, future, request_id)
        except AgentCallError as error:
            waited.append(error)

    waiter = threading.Thread(target=wait, daemon=True)
    waiter.start()
    waiter.join(5)
    check("a waiter on a finished request fails at once", waited)
    write_late("a line after the keys are gone")
    post("/v1/chat/completions", priced, future, request_id=request_id).read()
    check(
        "a call and a log line after cleanup recreate no key",
        not REDIS.exists(future_key, log_key, cost_key),
    )
    peer = types.SimpleNamespace(peer=lambda: "gateway-check")
    for note in ({"result": "late"}, {"failed": 1, "error": "late"}):
        note.update(future_id=future, request_id=request_id)
        servicer.WriteResult(JsonResponse(response=json.dumps(note)), peer)
    check(
        "a result or failure after cleanup recreates no key",
        not REDIS.exists(future_key, cost_key),
    )


def check_copied_futures_are_cleaned():
    """A future's copy that WriteResult stores for a consumer, as on a machine other
    than the one that ran the call, is listed under its request, so cleanup deletes it
    and a late write can't recreate it."""
    request_id, future = uuid.uuid4().hex, new_future()
    future_key = f"future:{future}"
    servicer = write_only_servicer()
    peer = types.SimpleNamespace(peer=lambda: "gateway-check")

    def write(result):
        note = {"future_id": future, "request_id": request_id, "result": result}
        servicer.WriteResult(JsonResponse(response=json.dumps(note)), peer)

    # Nothing of this request is on this Redis yet: the copy is all there is.
    write("copied")
    check(
        "a received copy is listed under its request",
        REDIS.sismember(f"request:{request_id}:futures", future),
    )
    REDIS.set(f"telemetry:delivered:{request_id}", "1")
    cleanup_requests(servicer.redis, [request_id])
    check("cleanup deletes a received copy", not REDIS.exists(future_key))
    write("late")
    check("a late copy recreates nothing", not REDIS.exists(future_key))


def check_stale_cleanup_lock():
    """A cleanup lock with a TTL holds off its request's cleanup until it is released;
    one with no TTL does not: the request is cleaned up and the lock deleted with it."""
    client = RedisClient(
        os.environ["CANYONOS_REDIS_HOST"], int(os.environ["CANYONOS_REDIS_PORT"])
    )
    held, stale = uuid.uuid4().hex, uuid.uuid4().hex
    for request_id in (held, stale):
        REDIS.sadd(f"request:{request_id}:futures", new_future())
        REDIS.set(f"telemetry:delivered:{request_id}", "1", ex=60)
    REDIS.set(f"request:{held}:cleanup_lock", "gateway-check", ex=60)
    REDIS.set(f"request:{stale}:cleanup_lock", "gateway-check")
    cleanup_requests(client, [held, stale])
    check(
        "a cleanup lock with a TTL holds off its request's cleanup",
        REDIS.exists(f"request:{held}:futures"),
    )
    check(
        "a cleanup lock with no TTL is deleted with its request",
        not REDIS.exists(
            f"request:{stale}:futures",
            f"request:{stale}:cleanup_lock",
            f"telemetry:delivered:{stale}",
        ),
    )
    REDIS.delete(f"request:{held}:cleanup_lock")
    cleanup_requests(client, [held])
    check(
        "a released cleanup lock lets its request be cleaned up",
        not REDIS.exists(f"request:{held}:futures"),
    )


def gaps():
    """The gateway's missing-cost counts for this replica's workflow, as numbers."""
    workflow = os.environ["CANYONOS_AGENT_NAME"].partition(".")[0]
    raw = REDIS.hgetall(GAPS_KEY.format(workflow=workflow))
    return {field: float(value) for field, value in raw.items()}


def unknown_hosts():
    """The hosts the proxy passed connections to without looking inside, with counts."""
    workflow = os.environ["CANYONOS_AGENT_NAME"].partition(".")[0]
    return REDIS.hgetall(GAPS_KEY.format(workflow=workflow) + ":hosts")


def wait_for_gaps(done):
    """The counts once `done(counts)` holds, or the last ones after GAPS_TIMEOUT."""
    deadline = time.monotonic() + GAPS_TIMEOUT
    while True:
        now = gaps()
        if done(now) or time.monotonic() >= deadline:
            return now
        time.sleep(0.5)


def check_cost_gaps():
    """Prove the gateway counts, with a reason, a call to a model with no price, a
    response with no token usage, a call without a future id, and a TLS connection to a
    host it does not decrypt."""
    before = gaps()

    def more(field):
        return lambda now: now.get(field, 0) > before.get(field, 0)

    post(
        "/v1/chat/completions", {"model": "fake-model", "messages": []}, new_future()
    ).read()
    check(
        "a call to a model with no price is counted",
        more("no_price")(wait_for_gaps(more("no_price"))),
    )
    future = new_future()
    post(
        "/v1/chat/completions", {"model": NO_USAGE_MODEL, "messages": []}, future
    ).read()
    check(
        "a call whose response has no usage is counted",
        more("no_usage")(wait_for_gaps(more("no_usage"))),
    )
    priced = {"model": PRICED_MODEL, "messages": []}
    post("/v1/chat/completions", priced, None).read()
    after = wait_for_gaps(more("no_future_id_cost"))
    check(
        "a call without a future id is counted with its cost",
        more("no_future_id")(after) and more("no_future_id_cost")(after),
        (before, after),
    )
    host = "unchecked-host.invalid"
    try:
        post(f"https://{host}/v1/chat/completions", priced, new_future(), timeout=10)
    except OSError:
        pass  # The host does not exist; the proxy still saw the connection.
    after = wait_for_gaps(more("unknown_host"))
    check(
        "a TLS connection to a host the proxy does not check is counted by host",
        more("unknown_host")(after) and host in unknown_hosts(),
        unknown_hosts(),
    )


def outage_call():
    """Make one call while the host has Redis paused; print its future id."""
    threading.Thread(
        target=ThreadingHTTPServer(("0.0.0.0", FAKE_PORT), FakeProvider).serve_forever,
        daemon=True,
    ).start()
    # Not created in Redis first, which is paused: the gateway's write creates it.
    future = uuid.uuid4().hex
    body = {"model": "fake-model", "messages": []}
    post("/v1/chat/completions", body, future, timeout=120).read()
    print(future)


def outage_check(future):
    """Check the gateway delivered the call's tokens once Redis came back."""
    try:
        # tokens() waits up to 5 s each time; kept writes are sent every 2 s.
        deadline = time.monotonic() + 30
        while tokens(future) is None and time.monotonic() < deadline:
            time.sleep(1)
        check(
            "a call's tokens written while Redis was down arrive once it is back",
            tokens(future) == (3, 5),
            tokens(future),
        )
    finally:
        REDIS.delete(f"future:{future}")


def gateway_pids():
    pids = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                if b"-m\x00canyonos_core.llm_gateway" in f.read():
                    pids.append(int(pid))
        except OSError:
            pass
    return pids


# The image's own Redis rules: the password and, on Docker, TLS with this replica's
# certificate, which it also exports for the gateway check below.
sys.path.insert(0, "/app")
import canyonos_context
from canyonos_core.llm_gateway.budget import Budget
from future import AgentCallError, Future, wait_for_result
from local_controller_frontend import LocalControllerServicer
from local_controller_pb2 import JsonResponse
from log_handler import LogHandler
from redis_client import RedisClient, connection_options, write_unless_locked
from request_cleanup import cleanup_requests

REDIS = redis.Redis(
    host=os.environ["CANYONOS_REDIS_HOST"],
    port=int(os.environ["CANYONOS_REDIS_PORT"]),
    decode_responses=True,
    **connection_options(),
)


def main():
    """Run every check in order; the first that fails exits 1."""
    threading.Thread(
        target=ThreadingHTTPServer(("0.0.0.0", FAKE_PORT), FakeProvider).serve_forever,
        daemon=True,
    ).start()

    future = new_future()
    post("/v1/chat/completions", {"model": "fake-model", "messages": []}, future).read()
    check(
        "the gateway forwards the call to its provider",
        [path for path, _ in seen] == ["/v1/chat/completions"],
        seen,
    )
    check(
        "an OpenAI-format call reaches the gateway",
        tokens(future) == (3, 5),
        tokens(future),
    )
    check(
        "the reply's provider is recorded",
        REDIS.hget(f"future:{future}", "gen_ai.provider.name") == PROVIDER,
    )

    future = new_future()
    arrivals, lines = [], []
    with post(
        "/v1/chat/completions", {"model": "fake-model", "stream": True}, future
    ) as response:
        for line in response:
            if line.startswith(b"data: {"):
                arrivals.append(time.monotonic())
                lines.append(line)
    check("every chunk of the stream is relayed", len(arrivals) == len(WORDS), lines)
    check(
        "a stream arrives chunk by chunk", arrivals[-1] - arrivals[0] >= 1.5, arrivals
    )
    check(
        "the gateway asked for usage",
        seen[-1][1].get("stream_options", {}).get("include_usage") is True,
    )
    check(
        "the usage chunk is not relayed", not any(b'"usage"' in line for line in lines)
    )
    check("the stream's tokens are recorded", tokens(future) == (3, 5), tokens(future))
    check(
        "the stream's provider is recorded",
        REDIS.hget(f"future:{future}", "gen_ai.provider.name") == PROVIDER,
    )

    future = new_future()
    code = (
        "import json, sys, urllib.request; "
        f"r = urllib.request.Request({FAKE_URL + '/v1/chat/completions'!r}, "
        "data=json.dumps({'model': 'fake-model'}).encode(), "
        f"headers={{'Content-Type': 'application/json', 'x-canyonos-future-id': {future!r}}}, "
        "method='POST'); urllib.request.urlopen(r, timeout=30).read()"
    )
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)
    check(
        "a child process's call reaches the gateway",
        tokens(future) == (3, 5),
        tokens(future),
    )

    future = new_future()
    post("/v3/collectors/1/responses", {"answers": []}, future).read()
    check(
        "a non-LLM POST reaches its host", seen[-1][0] == "/v3/collectors/1/responses"
    )
    check(
        "a non-LLM POST skips the gateway",
        tokens(future) is None and REDIS.hkeys(f"future:{future}") == ["id"],
    )

    body = {"model": NOT_RECORDED_MODEL, "messages": []}
    try:
        with post(OPENAI_URL, body, new_future()) as response:
            headers = response.headers
    except urllib.error.HTTPError as error:
        headers = error.headers
    check(
        "a call addressed to OpenAI goes to the replay stand-in",
        headers.get(REPLAY_HEADER) is not None,
        dict(headers),
    )
    check_late_writes()
    check_copied_futures_are_cleaned()
    check_stale_cleanup_lock()
    check_cost_gaps()

    prices = subprocess.run(
        [
            GATEWAY_PYTHON,
            "-c",
            "import json, os, redis; from canyonos_core.llm_gateway import pricing; "
            "from canyonos_shared.redis_keys import LLM_PRICES_KEY; "
            "from redis_client import connection_options; "
            "r = redis.Redis(host=os.environ['CANYONOS_REDIS_HOST'], "
            "port=int(os.environ['CANYONOS_REDIS_PORT']), decode_responses=True, "
            "**connection_options()); "
            "published = json.loads(r.get(LLM_PRICES_KEY) or '{}'); "
            "prefixes = set(pricing.LLM_HOSTS.values()); "
            "key = next(k for k in published if k.split('/', 1)[0] in prefixes); "
            "pricing.load_published_prices(r); "
            "got = pricing.token_prices(key.split('/', 1)[1], key.split('/', 1)[0])[:2]; "
            "want = (published[key]['input_cost_per_million_tokens'], "
            "published[key]['output_cost_per_million_tokens']); "
            "print(len(published), key, got == want)",
        ],
        cwd="/app",
        capture_output=True,
        text=True,
        timeout=60,
    )
    check(
        "the published LiteLLM prices load",
        prices.stdout.strip().endswith("True"),
        prices.stdout + prices.stderr,
    )

    check_llm_policy()
    check_model_router()

    before = gateway_pids()
    check("the gateway is running", len(before) == 1, before)
    os.kill(before[0], signal.SIGKILL)
    deadline = time.monotonic() + RESTART_TIMEOUT
    restarted = False
    while not restarted and time.monotonic() < deadline:
        time.sleep(1)
        try:
            urllib.request.urlopen(GATEWAY_HEALTH, timeout=2).read()
            restarted = gateway_pids() not in ([], before)
        except OSError:
            pass
    check("the gateway restarts after a kill", restarted, gateway_pids())
    future = new_future()
    post("/v1/chat/completions", {"model": "fake-model", "messages": []}, future).read()
    check(
        "a call reaches the restarted gateway", tokens(future) == (3, 5), tokens(future)
    )


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["outage-call"]:
            outage_call()
        elif sys.argv[1:2] == ["outage-check"]:
            outage_check(sys.argv[2])
        else:
            main()
    finally:
        if created:
            REDIS.delete(*(f"future:{future}" for future in created))
