# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Working behind a company network: a workflow whose `.env` names the
company's proxy (`CANYONOS_UPSTREAM_PROXY`) and its certificate authority
(`CANYONOS_CA_FILE`, a PEM file in the workflow). Proxy variables written in `.env`
itself never reach the agent.

helloworld is staged with a HelloAgent that makes one outbound call and returns what
happened, along with the proxy its own process is told to use. Every call still
leaves through the LLM gateway, whose proxy stays the agent's: the company's proxy and
CA are added behind it, never in its place.

- A call to a host only the company proxy can reach gets there through the gateway.
- An HTTPS server whose certificate the company CA signed is trusted.
- An LLM call to a known LLM host, which the gateway decrypts, reaches the model
  through the company proxy, with its certificate signed by the company CA: the
  agent still trusts the gateway's own CA, and the gateway's own call goes out
  through the company proxy and trusts the company CA.

Runs on venv only (`--target=venv`): the stand-ins for the company's proxy and servers
run on this machine."""

import datetime
import json
import select
import socket
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    canyonos,
    deployed_endpoint,
    result_of,
    stop_workflow_group,
    workflow_dir,
)

WORKFLOW = "helloworld"
QUERY_TIMEOUT = 180
# Resolves nowhere: only the company proxy reaches it.
INTRANET_HOST = "intranet.company.test"
INTRANET_REPLY = "hello from the intranet"
SECURE_REPLY = "hello over the company's TLS"
# A host the gateway knows as an LLM API's, so it decrypts the call.
LLM_HOST = "api.openai.com"
LLM_REPLY = "pong from the model"
USAGE = {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8}

# The agent the workflow calls: it makes the call `name` describes and returns, as
# JSON, its outcome and the proxy its process is told to use.
AGENT = '''
import json
import os
import ssl
import urllib.request


class HelloAgent(object):
    def __init__(self):
        self.tools = [self.hello]

    def hello(self, name: str) -> str:
        """Call the URL in `name` (POST a chat completion to an LLM path) and say how it went."""
        outcome = {
            "HTTP_PROXY": os.environ.get("HTTP_PROXY"),
            "HTTPS_PROXY": os.environ.get("HTTPS_PROXY"),
            "https_proxy": os.environ.get("https_proxy"),
            "no_proxy": os.environ.get("no_proxy"),
        }
        data, headers = None, {}
        if name.endswith("/chat/completions"):
            data = json.dumps(
                {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "ping"}]}
            ).encode()
            headers = {"Content-Type": "application/json", "Authorization": "Bearer sk-check"}
        try:
            request = urllib.request.Request(name, data=data, headers=headers)
            # A context of its own, read now: urlopen's default one is built once per process.
            context = ssl.create_default_context()
            with urllib.request.urlopen(request, timeout=60, context=context) as response:
                outcome["status"] = response.status
                outcome["body"] = response.read().decode()
        except Exception as error:
            outcome["error"] = repr(error)
        return json.dumps(outcome)
'''


def _certificate_authority(directory: Path, hosts: list[str]):
    """Write the company CA as `company-ca.pem` in `directory`, and a server
    certificate and key for `hosts` it signed; return their paths."""
    now = datetime.datetime.now(datetime.timezone.utc)
    valid = (now - datetime.timedelta(minutes=5), now + datetime.timedelta(days=1))
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Company Root CA")])
    usage = dict(
        content_commitment=False,
        key_encipherment=False,
        data_encipherment=False,
        key_agreement=False,
        encipher_only=False,
        decipher_only=False,
    )
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(valid[0])
        .not_valid_after(valid[1])
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, key_cert_sign=True, crl_sign=True, **usage
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    key = ec.generate_private_key(ec.SECP256R1())
    server = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hosts[0])]))
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(valid[0])
        .not_valid_after(valid[1])
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(host) for host in hosts]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, key_cert_sign=False, crl_sign=False, **usage
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    ca_file = directory / "company-ca.pem"
    certificate_file = directory / "server.pem"
    key_file = directory / "server-key.pem"
    ca_file.write_bytes(ca.public_bytes(pem))
    certificate_file.write_bytes(server.public_bytes(pem))
    key_file.write_bytes(
        key.private_bytes(
            pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return ca_file, certificate_file, key_file


def _start(server):
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class _Quiet(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _reply(self, status: int, body: bytes, content_type="text/plain"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def company_server(host: str, certificate: Path, key: Path):
    """An HTTPS server on `host` with the company-signed certificate: a GET gets
    SECURE_REPLY, a POST a chat completion saying LLM_REPLY. It keeps each request's
    method and path in `.requests`."""
    requests = []

    class Handler(_Quiet):
        def do_GET(self):
            requests.append(("GET", self.path))
            self._reply(200, SECURE_REPLY.encode())

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            requests.append(("POST", self.path))
            reply = {
                "id": "chatcmpl-company",
                "object": "chat.completion",
                "created": 0,
                "model": body.get("model", "gpt-4o-mini"),
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": LLM_REPLY},
                        "finish_reason": "stop",
                    }
                ],
                "usage": USAGE,
            }
            self._reply(200, json.dumps(reply).encode(), "application/json")

    server = ThreadingHTTPServer((host, 0), Handler)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certificate, key)
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    server.requests = requests
    return _start(server)


def company_proxy(tunnels: dict[str, tuple[str, int]]):
    """The company's forward proxy on 127.0.0.1: it answers a plain-HTTP GET for
    INTRANET_HOST itself, and tunnels a CONNECT to a host in `tunnels` to its address.
    Anything else gets a 502. It keeps each request's method and target in `.seen`."""
    seen = []

    class Handler(_Quiet):
        def do_GET(self):
            seen.append(("GET", self.path))
            if self.path.startswith(f"http://{INTRANET_HOST}/"):
                self._reply(200, INTRANET_REPLY.encode())
            else:
                self._reply(502, b"not reachable from the company network")

        def do_CONNECT(self):
            seen.append(("CONNECT", self.path))
            host = self.path.rsplit(":", 1)[0]
            if host not in tunnels:
                self._reply(502, b"not reachable from the company network")
                return
            upstream = socket.create_connection(tunnels[host], timeout=30)
            self.send_response(200, "Connection established")
            self.end_headers()
            sockets = [self.connection, upstream]
            try:
                while True:
                    readable, _, broken = select.select(sockets, [], sockets, 60)
                    if broken or not readable:
                        break
                    for source in readable:
                        data = source.recv(65536)
                        if not data:
                            return
                        (
                            upstream if source is self.connection else self.connection
                        ).sendall(data)
            finally:
                upstream.close()
                self.close_connection = True

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.seen = seen
    return _start(server)


@pytest.fixture
def company_workflow(recorder, staged):
    """Deploy helloworld with the calling HelloAgent and the `.env` lines given, and
    hand back a function that sends a URL to it and returns the agent's outcome.
    Cleaned up afterwards."""
    if recorder.target != "venv":
        pytest.skip(
            "runs the company network's stand-ins on this machine: --target=venv"
        )
    deployed = []

    def deploy(env: dict[str, str], ca_file: Path | None = None):
        workspace = staged(WORKFLOW)
        deployed.append(workspace)
        folder = workflow_dir(workspace)
        if ca_file is not None:
            (folder / "certs").mkdir(exist_ok=True)
            (folder / "certs" / "company-ca.pem").write_bytes(ca_file.read_bytes())
            env = {**env, "CANYONOS_CA_FILE": "certs/company-ca.pem"}
        (folder / "agents" / "hello_agent.py").write_text(AGENT)
        dotenv = folder / ".env"
        lines = "".join(f"{name}={value}\n" for name, value in env.items())
        # The first line of a key wins, so these go above the harness's.
        dotenv.write_text(lines + dotenv.read_text())
        canyonos(
            recorder, ["deploy", folder.name], cwd=workspace, timeout=DEPLOY_TIMEOUT
        )
        endpoint = deployed_endpoint(recorder, workspace)

        def call(url: str) -> dict:
            _, result = result_of(recorder, endpoint, url, timeout=QUERY_TIMEOUT)
            return json.loads(result["greeting"])

        return call

    yield deploy
    for workspace in deployed:
        stop = stop_workflow_group(recorder, workspace, clean=True)
        assert stop is None or stop.code == 0, stop.output[-2000:]


def _through_gateway(outcome: dict, proxy_url: str) -> None:
    """The agent's own process still sends its calls to the gateway's proxy on this
    machine, never straight to the company proxy."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY"):
        value = outcome.get(name) or ""
        assert outcome.get(name.lower()) in (None, value), (
            f"the agent's {name.lower()} should not differ from its {name}",
            outcome,
        )
        assert value.startswith("http://127.0.0.1:") and value != proxy_url, (
            f"the agent's {name} should be the gateway's proxy, not {value!r}",
            outcome,
        )


def test_calls_leave_through_the_company_proxy(company_workflow):
    """With the company proxy in `.env`, a call to a host only that proxy reaches
    gets its answer, the proxy saw it, and the agent still calls through the gateway,
    even with proxy variables of its own written in `.env`."""
    proxy = company_proxy({})
    proxy_url = f"http://127.0.0.1:{proxy.server_address[1]}"
    try:
        call = company_workflow(
            {
                "CANYONOS_UPSTREAM_PROXY": proxy_url,
                "https_proxy": proxy_url,
                "http_proxy": proxy_url,
                "no_proxy": "*",
            }
        )
        outcome = call(f"http://{INTRANET_HOST}/ping")
        assert outcome.get("body") == INTRANET_REPLY, outcome
        assert outcome.get("no_proxy") != "*", outcome
        assert ("GET", f"http://{INTRANET_HOST}/ping") in proxy.seen, proxy.seen
        _through_gateway(outcome, proxy_url)
    finally:
        proxy.shutdown()


def test_a_server_signed_by_the_company_ca_is_trusted(company_workflow, tmp_path):
    """With the company CA's file named in `.env`, an HTTPS server whose certificate
    that CA signed answers the agent instead of failing its certificate check."""
    hostname = socket.gethostname()
    address = socket.gethostbyname(hostname)
    if address == "127.0.0.1":
        pytest.skip(f"{hostname} resolves to 127.0.0.1, which skips the gateway")
    ca_file, certificate, key = _certificate_authority(tmp_path, [hostname])
    server = company_server(address, certificate, key)
    try:
        call = company_workflow({}, ca_file=ca_file)
        outcome = call(f"https://{hostname}:{server.server_address[1]}/ping")
        assert outcome.get("body") == SECURE_REPLY, outcome
        assert server.requests == [("GET", "/ping")], server.requests
    finally:
        server.shutdown()


def test_an_llm_call_reaches_its_model_through_the_company_network(
    company_workflow, tmp_path
):
    """With both the company proxy and CA in `.env`, an LLM call to a known LLM host,
    which only the company proxy reaches and whose certificate the company CA
    signed, gets the model's answer: the agent still trusts the gateway's CA, and the
    gateway's own call goes out through the company proxy, trusting the company CA."""
    ca_file, certificate, key = _certificate_authority(tmp_path, [LLM_HOST])
    model = company_server("127.0.0.1", certificate, key)
    proxy = company_proxy({LLM_HOST: model.server_address})
    proxy_url = f"http://127.0.0.1:{proxy.server_address[1]}"
    try:
        # Empty: the call goes to LLM_HOST, not to the harness's OpenAI stand-in.
        env = {"CANYONOS_UPSTREAM_PROXY": proxy_url, "LLM_UPSTREAM_OVERRIDES": ""}
        call = company_workflow(env, ca_file=ca_file)
        outcome = call(f"https://{LLM_HOST}/v1/chat/completions")
        assert "body" in outcome, outcome
        reply = json.loads(outcome["body"])
        assert reply["choices"][0]["message"]["content"] == LLM_REPLY, reply
        assert ("POST", "/v1/chat/completions") in model.requests, model.requests
        assert ("CONNECT", f"{LLM_HOST}:443") in proxy.seen, proxy.seen
        _through_gateway(outcome, proxy_url)
    finally:
        proxy.shutdown()
        model.shutdown()
