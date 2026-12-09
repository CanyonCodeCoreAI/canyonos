# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Checks an agent replica's LLM gateway and proxy from inside its container.

Runs a fake OpenAI-compatible server in the container, reached by the container's
hostname so calls go through the proxy, and checks that LLM calls reach the gateway
(their tokens land on the future in Redis), that streams arrive chunk by chunk, that a
child process is caught too, that other calls pass through, that the prices the global
controller published load, that the model and provider the workflow's router picks for
an agent function replace the ones its calls ask for, and that a killed gateway comes
back. The futures it records tokens on are deleted from Redis when it ends, whether it
passed or not.

Usage (inside the replica): python gateway_check.py
"""

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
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
ROUTER_URLS_KEY = "router:urls"
# The fake provider's replies as the workflow's router, by workflow group and function.
ROUTES = {}
# The workflow's router in the gateway's `router:urls`, but for its url.
ROUTED = {"workflow_group_id": "group", "picks": ["provider", "model"]}
# A model the fake provider answers 400 for, as one that refuses what a call asks for.
REFUSED_MODEL = "refused-model"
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
            self.send_json(
                {
                    "model": body.get("model"),
                    "provider": PROVIDER,
                    "choices": [],
                    "usage": USAGE,
                }
            )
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
    """A future id for one check, noted so it is deleted at the end."""
    created.append(uuid.uuid4().hex)
    return created[-1]


def post(path, body, future_id, function=None, request_id=None):
    """POST through the container's proxy, as any agent code would: to a path of the
    fake provider, or to a full address. `function` names the agent function calling,
    and `request_id` the request it serves."""
    headers = {"Content-Type": "application/json", "x-canyonos-future-id": future_id}
    if function:
        headers["x-canyonos-function"] = function
    if request_id:
        headers["x-canyonos-request-id"] = request_id
    request = urllib.request.Request(
        path if path.startswith("https://") else FAKE_URL + path,
        data=json.dumps(body).encode(),
        headers=headers,
        method="POST",
    )
    return urllib.request.urlopen(request, timeout=30)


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
from redis_client import connection_options  # noqa: E402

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
        tokens(future) is None and not REDIS.exists(f"future:{future}"),
    )

    prices = subprocess.run(
        [
            GATEWAY_PYTHON,
            "-c",
            "import json, os, redis; from canyonos_core.llm_gateway import pricing; "
            "from redis_client import connection_options; "
            "r = redis.Redis(host=os.environ['CANYONOS_REDIS_HOST'], "
            "port=int(os.environ['CANYONOS_REDIS_PORT']), decode_responses=True, "
            "**connection_options()); "
            "published = json.loads(r.get(pricing.LLM_PRICES_KEY) or '{}'); "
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
        main()
    finally:
        if created:
            REDIS.delete(*(f"future:{future}" for future in created))
