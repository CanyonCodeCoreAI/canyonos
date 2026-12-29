# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""LLM_UPSTREAM_OVERRIDES sends an LLM gateway's calls addressed to a host to that host's
stand-in, whatever API format the call is in. A call to a host it doesn't list goes where
the agent addressed it. Each test runs a real gateway app in its own process, with a
Redis, and local servers as the stand-ins and as the internet: the gateway's HTTP proxy,
which gets every call that no stand-in takes."""

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest
import redis
import requests

from ..harness import poll

START_GATEWAY = (
    "from canyonos_core.llm_gateway.app import create_app;"
    "from canyonos_core.llm_gateway.config import Config;"
    "cfg = Config.from_env();"
    "create_app(cfg).run(host=cfg.host, port=cfg.port, threaded=True)"
)
# Set for the machine running the tests, they would change where the gateway sends calls.
UPSTREAM_SETTINGS = (
    "LLM_UPSTREAM_OVERRIDES",
    "OPENAI_UPSTREAM_URL",
    "OPENROUTER_UPSTREAM_URL",
)
AGENT_KEY = "Bearer sk-the-agents-own"


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


class _Server:
    """A local HTTP server that answers every POST with its name and keeps the calls."""

    def __init__(self, name: str):
        self.calls = calls = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append((self.path, dict(self.headers), body))
                reply = json.dumps({"answered_by": name}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def server():
    """Start a local server by name; all of them stop after the test."""
    servers = []

    def start(name: str) -> _Server:
        servers.append(_Server(name))
        return servers[-1]

    yield start
    for started in servers:
        started.close()


@pytest.fixture
def internet(server):
    return server("internet")


@pytest.fixture(scope="module")
def redis_port():
    """The port of an empty Redis, from this machine's redis-server or else its image."""
    port = _free_port()
    if shutil.which("redis-server"):
        options = ["--bind", "127.0.0.1", "--port", str(port), "--save", ""]
        argv = ["redis-server", *options]
    else:
        publish = f"127.0.0.1:{port}:6379"
        argv = ["docker", "run", "--rm", "-p", publish, "redis:7.4-alpine"]
    process = subprocess.Popen(
        argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )

    def answers():
        try:
            return redis.Redis(port=port, client_name="e2e-test").ping()
        except redis.RedisError:
            return False

    try:
        poll(answers, timeout=60, interval=0.2, what="Redis to answer")
        yield port
    finally:
        process.terminate()
        process.wait(30)


@pytest.fixture
def gateway(redis_port, internet, tmp_path):
    """Start an LLM gateway with these settings and return its URL."""
    processes = []

    def start(**settings: str) -> str:
        port = _free_port()
        env = {
            name: value
            for name, value in os.environ.items()
            if name not in UPSTREAM_SETTINGS and not name.lower().endswith("_proxy")
        }
        env |= {
            "GATEWAY_HOST": "127.0.0.1",
            "GATEWAY_PORT": str(port),
            "CANYONOS_REDIS_HOST": "127.0.0.1",
            "CANYONOS_REDIS_PORT": str(redis_port),
            "HTTP_PROXY": internet.url,
            "HTTPS_PROXY": internet.url,
            "NO_PROXY": "127.0.0.1",
            **settings,
        }
        log = tmp_path / "gateway.log"
        with log.open("w") as output:
            process = subprocess.Popen(
                [sys.executable, "-c", START_GATEWAY],
                env=env,
                stdout=output,
                stderr=subprocess.STDOUT,
            )
        processes.append(process)
        url = f"http://127.0.0.1:{port}"

        def healthy():
            assert process.poll() is None, log.read_text()
            try:
                return requests.get(f"{url}/healthz", timeout=5).ok
            except requests.ConnectionError:
                return False

        poll(healthy, timeout=60, interval=0.2, what="the LLM gateway to be healthy")
        return url

    yield start
    for process in processes:
        process.terminate()
        process.wait(30)


def _call(gateway_url: str, route: str, addressed_to: str) -> requests.Response:
    """Send a model call as the replica's proxy does, naming the host the agent addressed."""
    return requests.post(
        f"{gateway_url}/{route}",
        headers={"x-canyonos-upstream": addressed_to, "Authorization": AGENT_KEY},
        json={"model": "test-model", "messages": [{"role": "user", "content": "hi"}]},
        timeout=60,
    )


def test_each_openai_format_host_goes_to_its_own_stand_in(gateway, server, internet):
    hosts = ("openrouter.ai", "api.openai.com", "api.groq.com")
    stand_ins = {host: server(host) for host in hosts}
    url = gateway(
        LLM_UPSTREAM_OVERRIDES=",".join(
            f"{host}={stand_in.url}/base" for host, stand_in in stand_ins.items()
        )
    )

    for host, stand_in in stand_ins.items():
        reply = _call(url, "openai/v1/chat/completions", f"https://{host}:443")

        assert reply.status_code == 200, f"{host}: {reply.text}"
        assert reply.json() == {"answered_by": host}
        [(path, headers, body)] = stand_in.calls
        assert path == "/base/v1/chat/completions"
        assert headers["Authorization"] == AGENT_KEY
        assert body["model"] == "test-model"
    assert internet.calls == []


def test_an_anthropic_format_host_goes_to_its_stand_in(gateway, server, internet):
    stand_in = server("anthropic")
    url = gateway(LLM_UPSTREAM_OVERRIDES=f"api.anthropic.com={stand_in.url}")

    reply = _call(url, "anthropic/v1/messages", "https://api.anthropic.com:443")

    assert reply.status_code == 200, reply.text
    assert reply.json() == {"answered_by": "anthropic"}
    assert [path for path, _, _ in stand_in.calls] == ["/v1/messages"]
    assert internet.calls == []


def test_a_host_with_no_stand_in_is_called_where_the_agent_addressed_it(
    gateway, server, internet
):
    stand_in = server("openrouter")
    url = gateway(LLM_UPSTREAM_OVERRIDES=f"openrouter.ai={stand_in.url}")

    mapped = _call(url, "openai/api/v1/chat/completions", "http://openrouter.ai:80")
    unmapped = _call(url, "openai/v1/chat/completions", "http://api.openai.com:80")

    assert mapped.json() == {"answered_by": "openrouter"}
    assert unmapped.json() == {"answered_by": "internet"}
    assert [path for path, _, _ in stand_in.calls] == ["/api/v1/chat/completions"]
    [(address, _, _)] = internet.calls
    assert urlsplit(address).hostname == "api.openai.com"
    assert urlsplit(address).path == "/v1/chat/completions"


def test_without_overrides_no_company_setting_redirects_a_call(
    gateway, server, internet
):
    stand_in = server("company stand-in")
    url = gateway(
        OPENROUTER_UPSTREAM_URL=stand_in.url, OPENAI_UPSTREAM_URL=stand_in.url
    )

    for host in ("openrouter.ai", "api.openai.com"):
        reply = _call(url, "openai/v1/chat/completions", f"http://{host}:80")
        assert reply.json() == {"answered_by": "internet"}

    assert stand_in.calls == []
    called = [urlsplit(address).hostname for address, _, _ in internet.calls]
    assert called == ["openrouter.ai", "api.openai.com"]
