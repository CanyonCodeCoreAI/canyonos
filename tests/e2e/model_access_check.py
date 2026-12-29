# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Checks CanyonOS model access through a real LLM gateway and its proxy, in a
container of the agent base image.

Runs a stand-in for the CanyonOS model passthrough over HTTPS at MODEL_HOST, where
openrouter.ai resolves too, and one each for OpenRouter and Anthropic, starts the
gateway as the Local Controller does, and calls them through the proxy, setting the
headers the agent's process would. With
CANYONOS_MODEL_URL set, the passthrough call is caught, its tokens are recorded and
priced under `baseten` by the prices the Global Controller publishes, even after the
gateway started, and it carries the workflow attribution headers, which neither
a call to the same host outside the URL's path nor the OpenRouter call gets. With it
unset, the passthrough call goes out still encrypted, as before. With
LLM_UPSTREAM_OVERRIDES set, a call to a host it maps goes to that host's stand-in, in
either API format, and any other goes where it was addressed, as every call does with
it unset.

Usage (inside the container): python model_access_check.py
"""

import json
import os
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import redis
from openai import OpenAI

MODEL_HOST = os.environ["MODEL_HOST"]
MODEL_URL = f"https://{MODEL_HOST}/gateway/v1"
# Another API the passthrough's host serves, outside CANYONOS_MODEL_URL's path.
OTHER_API_URL = f"https://{MODEL_HOST}/api/v1"
MODEL_ID = "moonshotai/Kimi-K3"
MODEL_KEY = "sk-canyon-check"
OPENROUTER_PORT = 18090
OPENROUTER_URL = "https://openrouter.ai/api/v1"
ANTHROPIC_PORT = 18091
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
OVERRIDES = (
    f"openrouter.ai=http://127.0.0.1:{OPENROUTER_PORT},"
    f"api.anthropic.com=http://127.0.0.1:{ANTHROPIC_PORT}"
)
AGENT = "model_access.ModelAgent"
FUNCTION = "ask"
WORKFLOW_GROUP_ID = str(uuid.uuid4())
WORKFLOW_ID = str(uuid.uuid4())
CERTS = "/check/certs"
GATEWAY_PYTHON = "/opt/canyonos-gateway/bin/python"
GATEWAY_HEALTH = "http://127.0.0.1:8081/healthz"
PROXY_BUNDLE = "/tmp/canyonos-proxy/ca-bundle.pem"
GATEWAY_LOG = "/tmp/gateway.log"
USAGE = {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8}
# USD per million tokens; only the `baseten/` id has a price, so a cost proves the prefix.
PRICE = {"input_cost_per_million_tokens": 2.0, "output_cost_per_million_tokens": 8.0}
ATTRIBUTION = (
    "x-canyonos-workflow-group",
    "x-canyonos-workflow",
    "x-canyonos-agent",
    "x-canyonos-function",
    "x-canyonos-request-id",
)
BASE_ENV = dict(os.environ)
# The gateway's config refresh (routing.REFRESH_SECONDS), with a margin.
PRICES_PICKED_UP_SECONDS = 7

REDIS = redis.Redis(
    host=os.environ["REDIS_HOST"],
    port=6379,
    decode_responses=True,
    client_name="e2e-test",
)
# No Global Controller runs here to load the Redis functions the gateway writes through.
sys.path.insert(0, "/gateway")
from redis_client import load_functions

load_functions(REDIS)


def recorder(calls):
    """A handler that answers every POST with a chat completion and keeps its path,
    headers and body in `calls`."""

    class Recording(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(
                (self.path, {k.lower(): v for k, v in self.headers.items()}, body)
            )
            reply = json.dumps(
                {
                    "id": "chatcmpl-check",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "pong"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": USAGE,
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

    return Recording


def serve(server):
    threading.Thread(target=server.serve_forever, daemon=True).start()


def check(name, ok, detail=""):
    """Print the check's result; on a failure, the gateway's log first, so the failure
    is the last line."""
    if not ok and os.path.exists(GATEWAY_LOG):
        with open(GATEWAY_LOG) as log:
            print(log.read(), flush=True)
    print(f"{'ok' if ok else 'FAIL'}: {name} {detail}".rstrip(), flush=True)
    if not ok:
        sys.exit(1)


def start_gateway(settings):
    """Start the gateway and its proxy as the Local Controller does, with `settings` in
    its environment, and wait for it. Its empty CANYONOS_REDIS_PORT means Redis's
    default port."""
    env = {
        k: v for k, v in BASE_ENV.items() if k not in ("HTTPS_PROXY", "SSL_CERT_FILE")
    }
    env.update(
        {
            "PYTHONPATH": "/gateway",
            "GATEWAY_HOST": "127.0.0.1",
            "GATEWAY_PORT": "8081",
            "CANYONOS_REDIS_HOST": os.environ["REDIS_HOST"],
            "CANYONOS_REDIS_PORT": "",
            "CANYONOS_AGENT_NAME": AGENT,
            "CANYONOS_AGENTS": json.dumps({AGENT: "agents/model_agent.py"}),
            "REQUESTS_CA_BUNDLE": PROXY_BUNDLE,
            "CANYONOS_APP_SSL_CERT_FILE": f"{CERTS}/ca.pem",
            **settings,
        }
    )
    with open(GATEWAY_LOG, "a") as log:
        gateway = subprocess.Popen(
            [GATEWAY_PYTHON, "-m", "canyonos_core.llm_gateway"],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if gateway.poll() is not None:
            check("the gateway keeps running", False, gateway.returncode)
        try:
            urllib.request.urlopen(GATEWAY_HEALTH, timeout=0.5).read()
            break
        except OSError:
            time.sleep(0.2)
    else:
        check("the gateway answers /healthz within 60s", False)
    return gateway


def stop_gateway(gateway):
    gateway.terminate()
    gateway.wait(timeout=30)


def ask(base_url, future_id, request_id, agent=AGENT):
    """One chat completion with the OpenAI SDK through the proxy, as agent code calls
    the model, with the headers the agent's process adds to it."""
    os.environ["HTTPS_PROXY"] = "http://127.0.0.1:8082"
    os.environ["SSL_CERT_FILE"] = PROXY_BUNDLE
    client = OpenAI(base_url=base_url, api_key=MODEL_KEY, max_retries=0)
    return client.chat.completions.create(
        model=MODEL_ID,
        messages=[{"role": "user", "content": "ping"}],
        extra_headers={
            "x-canyonos-future-id": future_id,
            "x-canyonos-agent": agent,
            "x-canyonos-function": FUNCTION,
            "x-canyonos-request-id": request_id,
        },
    )


def ask_anthropic():
    """One Anthropic-format call through the proxy, as `ask` left it configured."""
    request = urllib.request.Request(
        ANTHROPIC_URL,
        json.dumps({"model": "claude-check", "messages": []}).encode(),
        {"Content-Type": "application/json", "x-api-key": MODEL_KEY},
    )
    urllib.request.build_opener().open(request, timeout=30).read()


def tokens(future_id):
    """The input and output tokens the gateway recorded on a future, or None."""
    for _ in range(10):
        future = REDIS.hgetall(f"future:{future_id}")
        if "gen_ai.usage.input_tokens" in future:
            return int(future["gen_ai.usage.input_tokens"]), int(
                future["gen_ai.usage.output_tokens"]
            )
        time.sleep(0.2)
    return None


def main():
    model_calls, openrouter_calls, anthropic_calls = [], [], []
    model_server = ThreadingHTTPServer(("0.0.0.0", 443), recorder(model_calls))
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(f"{CERTS}/model.pem", f"{CERTS}/model-key.pem")
    model_server.socket = tls.wrap_socket(model_server.socket, server_side=True)
    serve(model_server)
    serve(
        ThreadingHTTPServer(("127.0.0.1", OPENROUTER_PORT), recorder(openrouter_calls))
    )
    serve(ThreadingHTTPServer(("127.0.0.1", ANTHROPIC_PORT), recorder(anthropic_calls)))
    REDIS.hset(
        "controller:identity",
        mapping={
            "workflow_group_id": WORKFLOW_GROUP_ID,
            "workflows": json.dumps({WORKFLOW_ID: "model_access"}),
        },
    )

    gateway = start_gateway(
        {"CANYONOS_MODEL_URL": MODEL_URL, "LLM_UPSTREAM_OVERRIDES": OVERRIDES}
    )
    try:
        # On Kubernetes a replica can start before the Global Controller publishes
        # the prices, so they arrive after the gateway started.
        request_id = uuid.uuid4().hex
        ask(MODEL_URL, uuid.uuid4().hex, request_id)
        check(
            "before the prices are published, the call has no price",
            float(REDIS.get(f"request:{request_id}:cost") or 0) == 0,
            REDIS.get(f"request:{request_id}:cost"),
        )
        model_calls.clear()
        REDIS.set("llm_prices:models", json.dumps({f"baseten/{MODEL_ID}": PRICE}))
        time.sleep(PRICES_PICKED_UP_SECONDS)

        future_id, request_id = uuid.uuid4().hex, uuid.uuid4().hex
        reply = ask(MODEL_URL, future_id, request_id)
        check(
            "the OpenAI SDK gets the passthrough's answer",
            reply.choices[0].message.content == "pong",
            reply,
        )
        check(
            "the call reaches the passthrough under its base URL's path",
            [path for path, _, _ in model_calls] == ["/gateway/v1/chat/completions"],
            model_calls,
        )
        headers = model_calls[-1][1]
        check(
            "the caller's key goes through unchanged",
            headers.get("authorization") == f"Bearer {MODEL_KEY}",
            headers,
        )
        check(
            "the call reaches the gateway and its tokens are recorded",
            tokens(future_id) == (3, 5),
            tokens(future_id),
        )
        future = REDIS.hgetall(f"future:{future_id}")
        check(
            "the call is priced under baseten",
            future.get("price_prefix") == "baseten",
            future,
        )
        cost = float(REDIS.get(f"request:{request_id}:cost") or 0)
        check(
            "the prices published after the gateway started price the call under "
            "baseten",
            abs(cost - (3 * 2.0 + 5 * 8.0) / 1_000_000) < 1e-12,
            cost,
        )
        expected = {
            "x-canyonos-workflow-group": WORKFLOW_GROUP_ID,
            "x-canyonos-workflow": WORKFLOW_ID,
            "x-canyonos-agent": AGENT,
            "x-canyonos-function": FUNCTION,
            "x-canyonos-request-id": request_id,
        }
        check(
            "the passthrough gets the workflow attribution headers",
            {name: headers.get(name) for name in ATTRIBUTION} == expected,
            headers,
        )

        ask(MODEL_URL, uuid.uuid4().hex, request_id, agent="other.Spoofed")
        check(
            "an agent the replica does not run is attributed to the replica's own",
            model_calls[-1][1].get("x-canyonos-agent") == AGENT,
            model_calls[-1][1],
        )

        future_id, request_id = uuid.uuid4().hex, uuid.uuid4().hex
        reply = ask(OTHER_API_URL, future_id, request_id)
        check(
            "a call to the host outside the URL's path reaches it unchanged",
            reply.choices[0].message.content == "pong"
            and model_calls[-1][0] == "/api/v1/chat/completions",
            model_calls[-1],
        )
        check(
            "a call to the host outside the URL's path is not recorded or priced",
            tokens(future_id) is None
            and REDIS.get(f"request:{request_id}:cost") is None,
            REDIS.hgetall(f"future:{future_id}"),
        )
        headers = model_calls[-1][1]
        check(
            "a call to the host outside the URL's path gets no workflow attribution",
            "x-canyonos-workflow-group" not in headers
            and "x-canyonos-workflow" not in headers,
            headers,
        )

        before = len(model_calls)
        future_id = uuid.uuid4().hex
        ask(OPENROUTER_URL, future_id, uuid.uuid4().hex)
        check(
            "a call to another LLM host goes through the gateway to the stand-in "
            "LLM_UPSTREAM_OVERRIDES maps the host to",
            [path for path, _, _ in openrouter_calls] == ["/api/v1/chat/completions"]
            and len(model_calls) == before
            and tokens(future_id) == (3, 5),
            (openrouter_calls, model_calls[before:], tokens(future_id)),
        )
        headers = openrouter_calls[-1][1]
        check(
            "another LLM host gets no workflow attribution",
            "x-canyonos-workflow-group" not in headers
            and "x-canyonos-workflow" not in headers,
            headers,
        )
        ask_anthropic()
        check(
            "an Anthropic-format call goes to its host's stand-in the same way",
            [path for path, _, _ in anthropic_calls] == ["/v1/messages"],
            anthropic_calls,
        )
    finally:
        stop_gateway(gateway)

    gateway = start_gateway({})
    try:
        before = len(model_calls)
        future_id = uuid.uuid4().hex
        reply = ask(MODEL_URL, future_id, uuid.uuid4().hex)
        check(
            "without CANYONOS_MODEL_URL the call still reaches the passthrough",
            reply.choices[0].message.content == "pong"
            and len(model_calls) == before + 1,
            model_calls[before:],
        )
        check(
            "without CANYONOS_MODEL_URL the call passes the gateway by, still encrypted",
            tokens(future_id) is None,
            REDIS.hgetall(f"future:{future_id}"),
        )
        headers = model_calls[-1][1]
        check(
            "without CANYONOS_MODEL_URL the call gets no workflow attribution",
            "x-canyonos-workflow-group" not in headers
            and "x-canyonos-workflow" not in headers,
            headers,
        )

        before = len(model_calls)
        future_id = uuid.uuid4().hex
        ask(OPENROUTER_URL, future_id, uuid.uuid4().hex)
        check(
            "without LLM_UPSTREAM_OVERRIDES the call goes through the gateway to the "
            "host the agent addressed",
            [call[0] for call in model_calls[before:]] == ["/api/v1/chat/completions"]
            and len(openrouter_calls) == 1
            and tokens(future_id) == (3, 5),
            (model_calls[before:], openrouter_calls, tokens(future_id)),
        )
    finally:
        stop_gateway(gateway)


if __name__ == "__main__":
    main()
