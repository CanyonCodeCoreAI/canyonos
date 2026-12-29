# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Checks the LLM gateway and its proxy behind a company network, in a container of the
agent base image.

Runs a stand-in company proxy, the only way to MODEL_HOST, which the container can't
resolve: it asks for credentials, tunnels every CONNECT to a stand-in for the CanyonOS
model passthrough, whose certificate a company CA signs, and answers plain HTTP itself.
Then it starts the gateway as the Local Controller does, with CANYONOS_CA_FILE naming
the company CA and CANYONOS_UPSTREAM_PROXY the stand-in, and calls through the gateway's
proxy as an agent does, trusting only the bundle the gateway writes. The bundle holds
the company CA beside the gateway's own; a model call reaches the gateway, which records
its tokens and sends it on through the company proxy; another call to the same host,
and a plain-HTTP one, leave through the company proxy too; and with no model URL the
call passes through it still encrypted. A CA file that holds no certificate stops the
gateway, naming the file.

With `toy-install`, it runs a toy replica's start script, in /app, behind the stand-in
proxy instead: the install, which runs before the gateway is up, reaches the package
index through the company proxy, with its credentials, and the agent's process it then
starts still gets the gateway's proxy.

Usage (inside the container, with the gateway's Python):
    python company_network_check.py [toy-install]
"""

import base64
import json
import os
import select
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote

import redis

MODEL_HOST = os.environ["MODEL_HOST"]
MODEL_URL = f"https://{MODEL_HOST}/gateway/v1"
# Another API the passthrough's host serves, outside CANYONOS_MODEL_URL's path.
OTHER_API_URL = f"https://{MODEL_HOST}/api/v1"
INTRANET_URL = "http://intranet.canyonos.test/status"
CERTS = "/check/certs"
COMPANY_CA = f"{CERTS}/ca.pem"
MODEL_PORT = 18443
COMPANY_PROXY_PORT = 13128
PROXY_USER, PROXY_PASSWORD = "agent", "p@ss:word"
COMPANY_PROXY = (
    f"http://{PROXY_USER}:{quote(PROXY_PASSWORD, safe='')}"
    f"@127.0.0.1:{COMPANY_PROXY_PORT}"
)
PROXY_AUTHORIZATION = (
    "Basic " + base64.b64encode(f"{PROXY_USER}:{PROXY_PASSWORD}".encode()).decode()
)
GATEWAY_PYTHON = "/opt/canyonos-gateway/bin/python"
GATEWAY_HEALTH = "http://127.0.0.1:8081/healthz"
GATEWAY_PROXY = "http://127.0.0.1:8082"
PROXY_BUNDLE = "/tmp/canyonos-proxy/ca-bundle.pem"
PROXY_CA = "/tmp/canyonos-proxy/mitmproxy-ca-cert.pem"
GATEWAY_LOG = "/tmp/gateway.log"
AGENT = "company_network.ModelAgent"
USAGE = {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8}
BASE_ENV = dict(os.environ)
REDIS = None  # main connects it


def completion(model):
    """A chat completion's JSON body for `model`."""
    return json.dumps(
        {
            "id": "chatcmpl-check",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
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


def recorder(calls):
    """A handler that answers every POST with a chat completion and keeps its path and
    headers in `calls`."""

    class Recording(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
            reply = completion(body.get("model"))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

    return Recording


def company_proxy(asked):
    """Serve the stand-in company proxy, keeping each request line it is asked and
    whether it carried the credentials in `asked`. It refuses a request without them
    with a 407, tunnels a CONNECT to MODEL_HOST to the model passthrough and any other
    to the host it names, and answers a plain-HTTP request itself."""
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", COMPANY_PROXY_PORT))
    listener.listen(64)

    def relay(client, upstream):
        sockets = [client, upstream]
        while True:
            readable, _, _ = select.select(sockets, [], [], 60)
            if not readable:
                return
            for source in readable:
                data = source.recv(65536)
                if not data:
                    return
                (upstream if source is client else client).sendall(data)

    def handle(client):
        with client:
            head = b""
            while b"\r\n\r\n" not in head:
                data = client.recv(65536)
                if not data:
                    return
                head += data
            head, _, rest = head.partition(b"\r\n\r\n")
            lines = head.decode().split("\r\n")
            headers = {
                name.strip().lower(): value.strip()
                for name, _, value in (line.partition(":") for line in lines[1:])
            }
            authorized = headers.get("proxy-authorization") == PROXY_AUTHORIZATION
            asked.append((lines[0], authorized))
            if not authorized:
                client.sendall(
                    b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                    b"Proxy-Authenticate: Basic\r\nContent-Length: 0\r\n\r\n"
                )
                return
            if lines[0].startswith("CONNECT "):
                host, _, port = lines[0].split()[1].rpartition(":")
                address = (
                    ("127.0.0.1", MODEL_PORT)
                    if host == MODEL_HOST
                    else (host, int(port))
                )
                with socket.create_connection(address) as upstream:
                    client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                    if rest:
                        upstream.sendall(rest)
                    relay(client, upstream)
                return
            body = b"intranet"
            client.sendall(
                b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
                b"Content-Length: %d\r\n\r\n%s" % (len(body), body)
            )

    while True:
        connection, _ = listener.accept()
        threading.Thread(target=handle, args=(connection,), daemon=True).start()


def serve(target, *args):
    threading.Thread(target=target, args=args, daemon=True).start()


def check(name, ok, detail=""):
    """Print the check's result; on a failure, the gateway's log first, so the failure
    is the last line."""
    if not ok and os.path.exists(GATEWAY_LOG):
        with open(GATEWAY_LOG) as log:
            print(log.read(), flush=True)
    print(f"{'ok' if ok else 'FAIL'}: {name} {detail}".rstrip(), flush=True)
    if not ok:
        sys.exit(1)


def gateway_env(model_url, ca_file=COMPANY_CA):
    """The gateway's environment as the Local Controller gives it: the container's,
    without the proxy variables that point at its own proxy, with the bundle its
    clients trust as the replica's launch sets it, CANYONOS_CA_FILE, the company proxy
    and CANYONOS_MODEL_URL set to `model_url` or unset."""
    env = {k: v for k, v in BASE_ENV.items() if k not in ("HTTP_PROXY", "HTTPS_PROXY")}
    env.update(
        {
            "PYTHONPATH": "/gateway",
            "GATEWAY_HOST": "127.0.0.1",
            "GATEWAY_PORT": "8081",
            "CANYONOS_REDIS_HOST": os.environ["REDIS_HOST"],
            "CANYONOS_REDIS_PORT": "6379",
            "CANYONOS_AGENT_NAME": AGENT,
            "CANYONOS_AGENTS": json.dumps({AGENT: "agents/model_agent.py"}),
            "NO_PROXY": "127.0.0.1,localhost,169.254.169.254,169.254.170.2",
            "SSL_CERT_FILE": PROXY_BUNDLE,
            "REQUESTS_CA_BUNDLE": PROXY_BUNDLE,
            "AWS_CA_BUNDLE": PROXY_BUNDLE,
            "CANYONOS_CA_FILE": ca_file,
            "CANYONOS_UPSTREAM_PROXY": COMPANY_PROXY,
        }
    )
    if model_url:
        env["CANYONOS_MODEL_URL"] = model_url
    return env


def start_gateway(env):
    """Start the gateway and its proxy with `env`; return the process once it answers
    /healthz, or None when it exits first."""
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
            return None
        try:
            urllib.request.urlopen(GATEWAY_HEALTH, timeout=0.5).read()
            return gateway
        except OSError:
            time.sleep(0.2)
    check("the gateway answers /healthz within 60s", False)


def stop_gateway(gateway):
    gateway.terminate()
    gateway.wait(timeout=30)


def call(url, body=None, headers=None):
    """A call through the gateway's proxy, as agent code makes it: the proxy variables
    and the bundle CanyonOS sets on the replica, and no other trust. Returns the
    response's body."""
    os.environ["HTTP_PROXY"] = os.environ["HTTPS_PROXY"] = GATEWAY_PROXY
    os.environ["SSL_CERT_FILE"] = PROXY_BUNDLE
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST" if body is not None else "GET",
    )
    # A new opener reads the variables; urlopen's own was made without them.
    with urllib.request.build_opener().open(request, timeout=30) as response:
        return response.read()


def ask(base_url, future_id):
    """One chat completion through the gateway's proxy, with the future the agent's
    process names on it; returns the answer's JSON."""
    return json.loads(
        call(
            f"{base_url}/chat/completions",
            {
                "model": "moonshotai/Kimi-K3",
                "messages": [{"role": "user", "content": "ping"}],
            },
            {"Authorization": "Bearer sk-check", "x-canyonos-future-id": future_id},
        )
    )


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


def toy_install():
    """Run the toy start script in /app behind the stand-in company proxy, as a replica
    with CANYONOS_UPSTREAM_PROXY set starts. The scenario's stand-in for the agent's
    process prints the HTTPS_PROXY it gets, last."""
    asked = []
    serve(company_proxy, asked)
    started = subprocess.run(
        ["sh", "canyonos_toy_start.sh"],
        cwd="/app",
        env={**BASE_ENV, "CANYONOS_UPSTREAM_PROXY": COMPANY_PROXY},
        capture_output=True,
        text=True,
        timeout=540,
    )
    installed = started.returncode == 0
    check(
        "the toy install succeeds behind the company proxy",
        installed,
        "" if installed else started.stdout[-2000:] + started.stderr[-2000:],
    )
    check(
        "the toy install reaches the package index through the company proxy, with "
        "its credentials",
        ("CONNECT pypi.org:443 HTTP/1.1", True) in asked
        and all(authorized for _, authorized in asked),
        asked,
    )
    check(
        "the agent's process still gets the gateway's proxy",
        started.stdout.splitlines()[-1:] == [GATEWAY_PROXY],
        started.stdout.splitlines()[-1:],
    )


def main():
    global REDIS
    REDIS = redis.Redis(
        host=os.environ["REDIS_HOST"],
        port=6379,
        decode_responses=True,
        client_name="e2e-test",
    )
    # The gateway writes through the canyonos Redis functions, which the Global
    # Controller loads in a deploy. Here no controller runs, so the check loads them.
    sys.path.insert(0, "/gateway")
    from redis_client import load_functions

    load_functions(REDIS)

    try:
        socket.getaddrinfo(MODEL_HOST, 443)
        resolved = True
    except OSError:
        resolved = False
    check("the model host is out of reach but through the company proxy", not resolved)

    model_calls, asked = [], []
    model_server = ThreadingHTTPServer(("127.0.0.1", MODEL_PORT), recorder(model_calls))
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(f"{CERTS}/model.pem", f"{CERTS}/model-key.pem")
    model_server.socket = tls.wrap_socket(model_server.socket, server_side=True)
    serve(model_server.serve_forever)
    serve(company_proxy, asked)

    gateway = start_gateway(gateway_env(MODEL_URL))
    check("the gateway starts behind the company proxy", gateway is not None)
    try:
        with (
            open(PROXY_BUNDLE) as bundle,
            open(COMPANY_CA) as company,
            open(PROXY_CA) as own,
        ):
            written = bundle.read()
            company_ca, own_ca = company.read().strip(), own.read().strip()
        check(
            "the bundle holds the company CA beside the gateway's own",
            company_ca in written and own_ca in written,
        )

        future_id = uuid.uuid4().hex
        reply = ask(MODEL_URL, future_id)
        check(
            "a model call gets the passthrough's answer",
            reply["choices"][0]["message"]["content"] == "pong",
            reply,
        )
        check(
            "the model call reaches the gateway and its tokens are recorded",
            tokens(future_id) == (3, 5),
            tokens(future_id),
        )
        check(
            "the gateway sends the model call on through the company proxy",
            (f"CONNECT {MODEL_HOST}:443 HTTP/1.1", True) in asked
            and [path for path, _ in model_calls] == ["/gateway/v1/chat/completions"],
            (asked, model_calls),
        )
        check(
            "the passthrough never sees the company proxy's credentials",
            "proxy-authorization" not in model_calls[-1][1],
            model_calls[-1][1],
        )

        asked.clear()
        future_id = uuid.uuid4().hex
        reply = ask(OTHER_API_URL, future_id)
        check(
            "another call to the model host leaves through the company proxy, which "
            "the gateway's proxy trusts with the company CA",
            reply["choices"][0]["message"]["content"] == "pong"
            and model_calls[-1][0] == "/api/v1/chat/completions"
            and asked == [(f"CONNECT {MODEL_HOST}:443 HTTP/1.1", True)],
            (asked, model_calls[-1]),
        )
        check(
            "the other call is not recorded",
            tokens(future_id) is None,
            REDIS.hgetall(f"future:{future_id}"),
        )

        asked.clear()
        answer = call(INTRANET_URL)
        check(
            "a plain-HTTP call leaves through the company proxy",
            answer == b"intranet" and asked == [(f"GET {INTRANET_URL} HTTP/1.1", True)],
            (answer, asked),
        )
    finally:
        stop_gateway(gateway)

    gateway = start_gateway(gateway_env(None))
    check("the gateway starts without a model URL", gateway is not None)
    try:
        asked.clear()
        before = len(model_calls)
        future_id = uuid.uuid4().hex
        reply = ask(MODEL_URL, future_id)
        check(
            "a call the gateway doesn't decrypt passes through the company proxy, "
            "and the client trusts the company CA through the bundle",
            reply["choices"][0]["message"]["content"] == "pong"
            and len(model_calls) == before + 1
            and asked == [(f"CONNECT {MODEL_HOST}:443 HTTP/1.1", True)],
            (asked, model_calls[before:]),
        )
        check(
            "the call that passes through is not recorded",
            tokens(future_id) is None,
            REDIS.hgetall(f"future:{future_id}"),
        )
    finally:
        stop_gateway(gateway)

    not_a_certificate = "/tmp/not-a-certificate.pem"
    with open(not_a_certificate, "w") as f:
        f.write("not a certificate\n")
    open(GATEWAY_LOG, "w").close()
    gateway = start_gateway(gateway_env(MODEL_URL, ca_file=not_a_certificate))
    if gateway is not None:
        stop_gateway(gateway)
    with open(GATEWAY_LOG) as log:
        logged = log.read()
    reason = (
        f"CANYONOS_CA_FILE names {not_a_certificate}, which holds no PEM certificate"
    )
    check(
        "a CA file with no certificate stops the gateway, naming the file",
        gateway is None and reason in logged,
        logged[-2000:],
    )


if __name__ == "__main__":
    toy_install() if sys.argv[1:] == ["toy-install"] else main()
