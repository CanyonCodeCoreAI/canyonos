# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A workflow's own CA bundle in its `.env` is added to the one CanyonOS gives its
replicas, not dropped. An agent whose `SSL_CERT_FILE` names a company CA
reaches an HTTPS service that CA signed, and its model calls still go through the LLM
gateway's proxy; one whose `SSL_CERT_FILE` names a bundle of public roots alone, as
the macOS certifi workaround does, still makes model calls; and one whose
`SSL_CERT_FILE` names a file that is not there still serves, with a warning naming the
path in its replica's log.

The internal service runs on this machine and the replica reaches it as
`host.docker.internal`, through the proxy, which passes it on still encrypted. The
model call goes to OpenRouter's address, which the proxy decrypts and the gateway sends
to the suite's OpenRouter stand-in."""

import datetime
import re
import shutil
import ssl
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import certifi
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    canyonos,
    deployed_endpoint,
    docker_group,
    docker,
    docker_name,
    poll,
    qualified,
    result_of,
    stage,
    stop_workflow_group,
    workflow_dir,
    workflow_group_containers,
)
from ..workflows import load_workflow

INTERNAL_HOST = "host.docker.internal"
INTERNAL_REPLY = "e2e-corp-internal: trusted"
# Where the workflow folder's files land in an agent image.
APP_DIR = "/app"
CERTS = "certs"
MISSING_BUNDLE = f"{APP_DIR}/{CERTS}/e2e-not-there-ca.pem"
QUERY_TIMEOUT = 180
# Calls each the internal service and OpenRouter's address, and returns what each gave.
WORKFLOW = """\
import json
import os
import ssl
import urllib.request


# A fresh context per call, which reads SSL_CERT_FILE now, as requests and most SDKs
# do: urllib's shared default opener may have been built before the bundle existed.
def _context():
    return ssl.create_default_context()


def _get(url):
    with urllib.request.urlopen(url, timeout=30, context=_context()) as response:
        return response.read().decode()


class Workflow:
    def main(self, query: str):
        result = {}
        internal = os.environ.get("E2E_INTERNAL_URL")
        if internal:
            try:
                result["internal"] = _get(internal)
            except Exception as error:
                result["internal_error"] = repr(error)
        request = urllib.request.Request(
            "https://openrouter.ai/api/v1/chat/completions",
            data=json.dumps(
                {
                    "model": "openai/gpt-4o-mini",
                    "messages": [{"role": "user", "content": query}],
                }
            ).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer not-a-real-key",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=60, context=_context()) as response:
                result["model"] = json.loads(response.read())
        except Exception as error:
            result["model_error"] = repr(error)
        return result
"""


def _certificates(directory: Path) -> tuple[Path, Path, Path]:
    """A company CA and, signed by it, a server certificate and key for INTERNAL_HOST,
    as PEM files in `directory`: (ca, certificate, key)."""
    now = datetime.datetime.now(datetime.timezone.utc)
    valid = (now - datetime.timedelta(minutes=5), now + datetime.timedelta(days=1))
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "e2e corp CA")])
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
                digital_signature=True,
                key_cert_sign=True,
                crl_sign=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                encipher_only=False,
                decipher_only=False,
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
    certificate = (
        x509.CertificateBuilder()
        .subject_name(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, INTERNAL_HOST)])
        )
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(valid[0])
        .not_valid_after(valid[1])
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(INTERNAL_HOST)]), critical=False
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    paths = directory / "ca.pem", directory / "server.pem", directory / "server.key"
    paths[0].write_bytes(ca.public_bytes(pem))
    paths[1].write_bytes(certificate.public_bytes(pem))
    paths[2].write_bytes(
        key.private_bytes(
            pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return paths


@pytest.fixture(scope="module")
def internal_service(tmp_path_factory):
    """An HTTPS service on this machine whose certificate the company CA signed;
    yields (the CA's PEM file, the URL a replica reaches the service at)."""
    ca, certificate, key = _certificates(tmp_path_factory.mktemp("corp-ca"))

    class Internal(BaseHTTPRequestHandler):
        def do_GET(self):
            body = INTERNAL_REPLY.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("0.0.0.0", 0), Internal)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield ca, f"https://{INTERNAL_HOST}:{server.server_port}/corp"
    finally:
        server.shutdown()
        server.server_close()


@contextmanager
def _deployed(recorder, parent: Path, env: dict[str, str], files: dict[str, Path]):
    """helloworld, its Workflow replaced by WORKFLOW, with `files` copied into its
    folder at their relative paths and `env` added to its `.env`, deployed; stopped
    and cleaned afterwards. Yields the workflow group folder."""
    directory = stage(recorder, load_workflow("helloworld"), parent, {})
    folder = workflow_dir(directory)
    (folder / "agents" / "workflow.py").write_text(WORKFLOW)
    for relative, source in files.items():
        (folder / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(source, folder / relative)
    with (folder / ".env").open("a") as dotenv:
        dotenv.write("".join(f"{name}={value}\n" for name, value in env.items()))
    try:
        canyonos(
            recorder, ["deploy", str(folder)], cwd=directory, timeout=DEPLOY_TIMEOUT
        )
        yield directory
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
        assert stop is None or stop.code == 0, stop.output[-2000:]


def _ask(recorder, directory: Path) -> dict:
    _, result = result_of(
        recorder,
        deployed_endpoint(recorder, directory),
        "e2e app CA bundle",
        timeout=QUERY_TIMEOUT,
    )
    return result


def _went_through_gateway(result: dict) -> None:
    """The model call was answered by the OpenRouter stand-in, which only the gateway
    sends calls to: its reply names one of the stand-in's providers."""
    assert "model" in result, f"the model call failed: {result}"
    reply = result["model"]
    assert reply.get("choices"), reply
    assert reply.get("provider") in {"Swift", "Steady", "Thrift"}, reply


def test_company_ca_and_certifi_bundles_in_dotenv(
    recorder, images, internal_service, tmp_path
):
    """Agent A's `.env` names its company CA: it reaches the service that CA signed,
    and its model calls still go through the gateway. Agent B's names a bundle of
    public roots alone, with no proxy CA, as the macOS certifi workaround does: its
    model calls still go through, and the company's service, whose CA is in none of
    its bundles, is still refused."""
    ca, url = internal_service
    env = {"SSL_CERT_FILE": f"{APP_DIR}/{CERTS}/corp-ca.pem", "E2E_INTERNAL_URL": url}
    files = {f"{CERTS}/corp-ca.pem": ca}
    with _deployed(recorder, tmp_path / "a", env, files) as directory:
        result = _ask(recorder, directory)
    assert result.get("internal") == INTERNAL_REPLY, (
        f"agent A could not reach the service its own CA signed: {result}"
    )
    _went_through_gateway(result)

    env = {"SSL_CERT_FILE": f"{APP_DIR}/{CERTS}/cacert.pem", "E2E_INTERNAL_URL": url}
    files = {f"{CERTS}/cacert.pem": Path(certifi.where())}
    with _deployed(recorder, tmp_path / "b", env, files) as directory:
        result = _ask(recorder, directory)
    _went_through_gateway(result)
    assert "internal" not in result, result
    assert "CERTIFICATE_VERIFY_FAILED" in result.get("internal_error", ""), result


def test_a_missing_dotenv_bundle_warns_and_the_replica_still_serves(
    recorder, images, tmp_path
):
    env = {"SSL_CERT_FILE": MISSING_BUNDLE}
    with _deployed(recorder, tmp_path, env, {}) as directory:
        result = _ask(recorder, directory)
        _went_through_gateway(result)
        folder = workflow_dir(directory)
        group = docker_group(recorder, directory)
        replica = re.compile(
            rf"{re.escape(group)}-{re.escape(docker_name(qualified(folder, 'Workflow')))}"
            r"-[0-9a-f]{8}"
        )
        containers = [
            name
            for name in workflow_group_containers(recorder, group)
            if replica.fullmatch(name)
        ]
        assert containers, f"no replica of Workflow in {group}"

        def warned():
            logs = docker(recorder, ["logs", containers[0]]).output
            return MISSING_BUNDLE in logs

        poll(warned, timeout=30, interval=3, what=f"a warning naming {MISSING_BUNDLE}")
