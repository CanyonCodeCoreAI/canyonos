# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A stand-in for OpenRouter. An LLM gateway whose LLM_UPSTREAM_OVERRIDES maps
openrouter.ai to it sends its OpenRouter calls here, so a test or a demo needs no
OpenRouter key and pays nothing.

It serves each model from a few made-up providers, each with a price and a speed, and
picks one the way OpenRouter does from the call's `provider` field: the first of `order`
it has, or the best by `sort` (`throughput`, `price` or `latency`), within `only`. A call
with no `provider` field gets the cheapest. It then waits as long as that provider would
take, a first-token delay plus the reply's tokens at its tokens per second, and answers
with OpenRouter's `provider` and `usage.cost`.

    POST   /api/v1/chat/completions                  one completion
    GET    /api/v1/models/<author>/<slug>/endpoints  the model's providers: price and speed
    GET    /ledger                                   every call so far: prompt, provider, cost, seconds
    DELETE /ledger                                   forget them

Usage (on its own): python fake_openrouter.py --port 8900 [--providers providers.json]
    [--replies replies.json] [--time-scale 1.0] [--jitter 0.1] [--seed 1]

Only the standard library, and no import from this package, so it runs as a script too.
"""

from __future__ import annotations

import argparse
import functools
import json
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Providers of any unlisted model: USD per token, seconds to first token, tokens/second.
DEFAULT_PROVIDERS = [
    {
        "name": "Swift",
        "tag": "swift",
        "prompt": 2.0e-6,
        "completion": 4.0e-6,
        "latency": 0.4,
        "throughput": 150.0,
    },
    {
        "name": "Steady",
        "tag": "steady",
        "prompt": 1.2e-6,
        "completion": 2.4e-6,
        "latency": 0.6,
        "throughput": 70.0,
    },
    {
        "name": "Thrift",
        "tag": "thrift/fp8",
        "prompt": 0.8e-6,
        "completion": 1.6e-6,
        "latency": 0.8,
        "throughput": 35.0,
    },
]
# A reply for a prompt no entry of `replies` matches.
DEFAULT_REPLY = {"content": "ok", "output_tokens": 20}
# The same rough ratio the gateway estimates input tokens with.
CHARACTERS_PER_TOKEN = 4
# The agent function making a call, as the gateway's headers name it.
AGENT_HEADER = "x-canyonos-agent"
FUNCTION_HEADER = "x-canyonos-function"


class Unservable(Exception):
    """No provider may serve the call, as its `provider` field restricts them."""


class State:
    """What one stand-in serves and what it has been asked so far."""

    def __init__(
        self, providers=None, replies=None, time_scale=1.0, jitter=0.0, seed=1
    ):
        # By model id; "*" holds the providers of every model not listed.
        self.providers = {"*": DEFAULT_PROVIDERS, **(providers or {})}
        # Each {"contains", "content", "output_tokens"}; the first found in the prompt answers.
        self.replies = replies or []
        self.time_scale = time_scale
        self.jitter = jitter
        self.random = random.Random(seed)
        self.lock = threading.Lock()
        self.ledger = []

    def providers_of(self, model):
        return self.providers.get(model) or self.providers["*"]

    def reply_to(self, prompt):
        """The reply to a prompt and how many tokens it counts as."""
        reply = next(
            (reply for reply in self.replies if reply["contains"] in prompt),
            DEFAULT_REPLY,
        )
        tokens = reply.get("output_tokens") or max(
            1, len(reply["content"]) // CHARACTERS_PER_TOKEN
        )
        return reply["content"], tokens

    def spread(self, value):
        """`value`, moved up or down by at most the jitter."""
        with self.lock:
            return value * (1 + self.random.uniform(-self.jitter, self.jitter))


def _names(provider):
    """What a `provider` field may call this provider: its tag, with or without the
    variant after the slash, and its name."""
    tag = provider["tag"].lower()
    return {tag, tag.partition("/")[0], provider["name"].lower()}


def choose(providers, preferences):
    """The provider that serves a call, from its `provider` field. Raises Unservable when
    the field leaves none."""
    preferences = preferences or {}
    allowed = list(providers)
    only = [name.lower() for name in preferences.get("only") or []]
    if only:
        allowed = [p for p in allowed if _names(p) & set(only)]
    for name in preferences.get("order") or []:
        for provider in allowed:
            if name.lower() in _names(provider):
                return provider
    if preferences.get("order") and preferences.get("allow_fallbacks") is False:
        allowed = []
    if not allowed:
        raise Unservable("No endpoints found that match the provider field.")
    sort = preferences.get("sort")
    if isinstance(sort, dict):
        sort = sort.get("by")
    if sort == "throughput":
        return max(allowed, key=lambda p: p["throughput"])
    if sort == "latency":
        return min(allowed, key=lambda p: p["latency"])
    return min(allowed, key=lambda p: p["prompt"] + p["completion"])


def seconds(provider, output_tokens):
    """How long a provider takes to write a reply of this many tokens."""
    return provider["latency"] + output_tokens / provider["throughput"]


def endpoints(model, providers, time_scale=1.0):
    """A model's providers in the shape of OpenRouter's endpoint list. OpenRouter itself
    leaves the two speed fields empty for a caller without a key; here they are filled,
    with the speeds the stand-in really serves at under its time scale."""

    def percentiles(value):
        return {"p50": value, "p75": value, "p90": value, "p99": value}

    return {
        "data": {
            "id": model,
            "name": model,
            "endpoints": [
                {
                    "name": f"{provider['name']} | {model}",
                    "model_id": model,
                    "provider_name": provider["name"],
                    "tag": provider["tag"],
                    "pricing": {
                        "prompt": f"{provider['prompt']:.12f}",
                        "completion": f"{provider['completion']:.12f}",
                    },
                    "status": 0,
                    "latency_last_30m": percentiles(provider["latency"] * time_scale),
                    "throughput_last_30m": percentiles(
                        provider["throughput"] / time_scale
                    ),
                }
                for provider in providers
            ],
        }
    }


def _prompt(body):
    """The text of a chat completion's messages, whose content is a string or parts."""
    texts = []
    for message in body.get("messages") or []:
        content = message.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            texts.extend(
                part.get("text", "") for part in content if isinstance(part, dict)
            )
    return "\n".join(texts)


class _OpenRouter(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    state: State

    def log_message(self, format, *args):
        """Keep the server quiet."""

    def _send(self, status, document):
        payload = json.dumps(document).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _error(self, status, message):
        self._send(status, {"error": {"message": message, "code": status}})

    def do_GET(self):
        """Answer a model's endpoint list, or the ledger."""
        path = self.path.partition("?")[0].rstrip("/")
        if path == "/ledger":
            with self.state.lock:
                self._send(200, {"calls": list(self.state.ledger)})
            return
        prefix, suffix = "/api/v1/models/", "/endpoints"
        if path.startswith(prefix) and path.endswith(suffix):
            model = path[len(prefix) : -len(suffix)]
            state = self.state
            self._send(
                200, endpoints(model, state.providers_of(model), state.time_scale)
            )
            return
        self._error(404, f"Not Found: {path}")

    def do_DELETE(self):
        """Forget every call so far."""
        if self.path.rstrip("/") != "/ledger":
            self._error(404, f"Not Found: {self.path}")
            return
        with self.state.lock:
            self.state.ledger.clear()
        self._send(200, {"calls": []})

    def do_POST(self):
        """Answer a chat completion from the provider its `provider` field picks, after
        the time that provider takes."""
        started = time.monotonic()
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if not self.path.partition("?")[0].endswith("/chat/completions"):
            self._error(404, f"Not Found: {self.path}")
            return
        try:
            body = json.loads(raw)
            model = body["model"]
        except (ValueError, KeyError, TypeError):
            self._error(400, "The body must be a JSON object that names a model.")
            return
        state = self.state
        try:
            provider = choose(state.providers_of(model), body.get("provider"))
        except Unservable as error:
            self._error(404, str(error))
            return
        content, output_tokens = state.reply_to(_prompt(body))
        output_tokens = max(1, round(state.spread(output_tokens)))
        if body.get("max_tokens"):
            output_tokens = min(output_tokens, int(body["max_tokens"]))
        input_tokens = max(1, len(raw) // CHARACTERS_PER_TOKEN)
        wait = state.spread(seconds(provider, output_tokens)) * state.time_scale
        time.sleep(wait)
        usage = {
            "prompt_tokens": input_tokens,
            "completion_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            "cost": input_tokens * provider["prompt"]
            + output_tokens * provider["completion"],
        }
        call = {
            "model": model,
            "provider": provider["name"],
            "tag": provider["tag"],
            "asked": body.get("provider"),
            "agent": self.headers.get(AGENT_HEADER),
            "function": self.headers.get(FUNCTION_HEADER),
            "prompt": _prompt(body),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost": usage["cost"],
            "seconds": time.monotonic() - started,
        }
        with state.lock:
            state.ledger.append(call)
            number = len(state.ledger)
        completion = {
            "id": f"gen-stand-in-{number}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "provider": provider["name"],
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": usage,
        }
        if body.get("stream"):
            self._stream(completion)
        else:
            self._send(200, completion)

    def _stream(self, completion):
        """The completion as server-sent events: its text, then its usage, then [DONE]."""
        head = {key: completion[key] for key in ("id", "created", "model", "provider")}
        message = completion["choices"][0]["message"]
        events = [
            {
                **head,
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": message, "finish_reason": "stop"}],
            },
            {
                **head,
                "object": "chat.completion.chunk",
                "choices": [],
                "usage": completion["usage"],
            },
        ]
        payload = b"".join(
            f"data: {json.dumps(event)}\n\n".encode() for event in events
        )
        payload += b"data: [DONE]\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def serve(state, port=0):
    """Start a stand-in in the background on every host address and return its server;
    its port is `server.server_port`."""
    handler = type("_OpenRouterOf", (_OpenRouter,), {"state": state})
    server = ThreadingHTTPServer(("0.0.0.0", port), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# What the stand-in `url` started serves, for a test to shape and read.
shared = State()


@functools.cache
def url() -> str:
    """Start the fake once per process, on a free port on every host address, and return
    the address agent containers reach it at."""
    return f"http://host.docker.internal:{serve(shared).server_port}"


def _load(path):
    with open(path) as file:
        return json.load(file)


def main():
    """Serve until interrupted."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--port", type=int, default=8900)
    parser.add_argument("--providers", help="JSON: the providers of each model id")
    parser.add_argument("--replies", help="JSON: a list of replies by prompt text")
    parser.add_argument("--time-scale", type=float, default=1.0)
    parser.add_argument("--jitter", type=float, default=0.0)
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args()
    state = State(
        providers=_load(args.providers) if args.providers else None,
        replies=_load(args.replies) if args.replies else None,
        time_scale=args.time_scale,
        jitter=args.jitter,
        seed=args.seed,
    )
    server = serve(state, args.port)
    print(f"stand-in OpenRouter on port {server.server_port}", flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
