# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A workflow's own CA bundle, which its .env names in SSL_CERT_FILE: CanyonOS points
that variable at its LLM proxy's bundle on every replica, and the proxy adds the
file's certificates to that bundle instead of dropping them. One workflow group of two
workflows, each calling a service on this machine over HTTPS, its certificate signed
by a private CA, and a model through the LLM gateway: `trusting`, whose .env names that
CA, reaches the service and its model; `workaround`, whose .env names certifi's bundle
on this machine, as the common macOS workaround does, still reaches its model. A
container lacks that path, which its replica's log names; on venv the replica reads
it."""

import dataclasses
import json
import shutil
import ssl
import threading
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import certifi
import pytest

from .. import fake_openrouter
from ..certificates import write_certificates
from ..conftest import DEPLOY_TIMEOUT
from ..fleet import replica_containers
from ..harness import (
    Endpoint,
    api_url,
    canyonos,
    controller_headers,
    deployed_endpoint,
    docker_group,
    docker,
    http,
    qualified,
    result_of,
    stage,
    stop_workflow_group,
    workflow_dir,
    workflow_name,
)
from ..workflows import load_workflow

# The workflow whose .env names the private CA, and the one whose .env names certifi's.
TRUSTING = "trusting"
WORKAROUND = "workaround"
SERVICE_REPLY = "the company service"
# The private CA's file in `trusting`'s folder, which its replica runs in a copy of.
CA_FILE = "certs/company-ca.pem"
# Comes before the CA in that file, and is left out of what the replica trusts.
DAMAGED_CERTIFICATE = """\
-----BEGIN CERTIFICATE-----
not a certificate: é
-----END CERTIFICATE-----
"""
REQUEST_TIMEOUT = 180
WORKFLOW_CONFIG = """\
agents:
  - name: Workflow
    entrypoint: agents/workflow.py
    functions:
      - name: main
        arguments:
          - name: query
            type: str
        returns:
          type: dict

endpoint:
  routes:
    - agent: Workflow
      method: main
"""
# helloworld's, without its HelloAgent, which these workflows leave out.
POLICY = """\
rules:
  - match:
      origin: admin
    access: all

  - match: {}
    access:
      - Workflow
"""
# Calls the service and the model with the standard library, which reads SSL_CERT_FILE
# and HTTPS_PROXY as most clients do, and returns each answer or why it failed. Each
# call gets a fresh default SSL context, which loads the bundle as it is then, as
# `requests` and most SDKs do: plain urlopen reuses urllib's shared opener, which the
# Local Controller builds before the proxy writes its bundle, and from Python 3.13 that
# opener keeps the empty trust store it was built with.
WORKFLOW = """\
import json
import os
import ssl
import urllib.request


def _answer(request):
    try:
        with urllib.request.urlopen(
            request, timeout=120, context=ssl.create_default_context()
        ) as response:
            return response.read().decode()
    except Exception as error:
        return f"failed: {error!r}"


class Workflow:
    def main(self, query: str):
        model_call = urllib.request.Request(
            "https://openrouter.ai/api/v1/chat/completions",
            data=json.dumps(
                {
                    "model": "stand-in/any-model",
                    "messages": [{"role": "user", "content": query}],
                }
            ).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer not-a-real-key",
            },
        )
        return {
            "service": _answer(os.environ["COMPANY_SERVICE_URL"]),
            "model": _answer(model_call),
        }
"""


class _CompanyService(BaseHTTPRequestHandler):
    """A company's internal service: answers every GET with SERVICE_REPLY."""

    def log_message(self, format, *args):
        """Keep the server quiet."""

    def do_GET(self):
        body = SERVICE_REPLY.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _serve_https(certs: Path) -> ThreadingHTTPServer:
    """The company service on every address of this machine, over HTTPS with the
    certificate the private CA in `certs` signed."""
    server = ThreadingHTTPServer(("0.0.0.0", 0), _CompanyService)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certs / "service.pem", certs / "service-key.pem")
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@dataclass(frozen=True)
class Deployed:
    """The workflow group folder, its Docker group, and each workflow's route."""

    dir: Path
    group: str
    endpoints: dict[str, Endpoint]


def _endpoints(recorder, directory: Path) -> dict[str, Endpoint]:
    """Each workflow's route in the running workflow group of `directory`, by the name
    the workflow group gives the workflow: `<folder>-<start of its workflow_id>`."""
    first = deployed_endpoint(recorder, directory)
    status = http(
        recorder,
        "GET",
        f"{api_url(recorder)}/v1/workflow-groups/{first.workflow_group_id}",
        headers=controller_headers(recorder, directory),
    ).json()
    return {
        route["workflow"]: dataclasses.replace(
            first,
            route=route["workflow_id"],
            agent=f"{route['workflow']}.{route['agent']}",
        )
        for route in status["endpoint"]["routes"]
    }


@pytest.fixture(scope="module")
def deployed(recorder, images, tmp_path_factory):
    """`trusting` and `workaround` deployed as one workflow group, with the company
    service up. Both are stopped afterwards, whatever the cases did."""
    # Where a replica reaches this machine.
    service_host = "localhost" if recorder.target == "venv" else "host.docker.internal"
    parent = tmp_path_factory.mktemp("app-ca-bundle")
    certs = parent / "certs"
    certs.mkdir()
    write_certificates(certs, service_host, "service")
    service = _serve_https(certs)
    directory = stage(recorder, load_workflow("helloworld"), parent, {})
    staged = workflow_dir(directory)
    ca_bundles = {TRUSTING: CA_FILE, WORKAROUND: certifi.where()}
    for name, ca_bundle in ca_bundles.items():
        folder = directory / name
        shutil.copytree(staged, folder)
        (folder / "agents" / "hello_agent.py").unlink()
        (folder / "agents" / "workflow.py").write_text(WORKFLOW)
        (folder / "config" / "workflow_config.yaml").write_text(WORKFLOW_CONFIG)
        (folder / "config" / "policy.yaml").write_text(POLICY)
        with (folder / ".env").open("a") as dotenv:
            dotenv.write(
                f"COMPANY_SERVICE_URL=https://{service_host}:{service.server_port}/\n"
                f"SSL_CERT_FILE={ca_bundle}\n"
            )
    shutil.rmtree(staged)
    ca_file = directory / TRUSTING / CA_FILE
    ca_file.parent.mkdir()
    ca_file.write_text(DAMAGED_CERTIFICATE + (certs / "ca.pem").read_text())
    try:
        canyonos(
            recorder,
            ["deploy", *ca_bundles, "--serve", "false"],
            cwd=directory,
            timeout=DEPLOY_TIMEOUT,
        )
        yield Deployed(
            dir=directory,
            group=docker_group(recorder, directory),
            endpoints=_endpoints(recorder, directory),
        )
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
        service.shutdown()
    assert stop is None or stop.code == 0, stop.output[-2000:]


def _ask(recorder, deployed: Deployed, workflow: str) -> tuple[str, dict]:
    """Send `workflow` a query of its own and return it and the workflow's result."""
    query = f"{workflow} {uuid.uuid4().hex}"
    endpoint = deployed.endpoints[workflow_name(deployed.dir / workflow)]
    _, result = result_of(recorder, endpoint, query, timeout=REQUEST_TIMEOUT)
    return query, result


def _assert_the_gateway_answered(result: dict, query: str) -> None:
    """The workflow's model call, to openrouter.ai, reached the suite's stand-in for
    OpenRouter, where only the LLM gateway sends it, and its answer came back."""
    assert not result["model"].startswith("failed"), result
    assert json.loads(result["model"])["choices"], result
    with fake_openrouter.shared.lock:
        prompts = [call["prompt"] for call in fake_openrouter.shared.ledger]
    assert query in prompts, prompts


def test_an_agent_reaches_a_service_its_own_ca_signed(recorder, deployed):
    """`trusting` reaches the company service, as it does outside CanyonOS, and its
    model call still goes through the gateway."""
    query, result = _ask(recorder, deployed, TRUSTING)
    assert result["service"] == SERVICE_REPLY, result
    _assert_the_gateway_answered(result, query)


def test_an_agent_whose_env_names_certifi_still_calls_its_model(recorder, deployed):
    """`workaround` makes its model call through the gateway, and the company service,
    whose CA neither certifi's bundle nor CanyonOS's holds, is refused."""
    query, result = _ask(recorder, deployed, WORKAROUND)
    _assert_the_gateway_answered(result, query)
    assert "CERTIFICATE_VERIFY_FAILED" in result["service"], result


def test_a_ca_bundle_the_container_lacks_is_named_in_its_log(recorder, deployed):
    """certifi's path on this machine is not in `workaround`'s container: its replica
    runs all the same, and its log names the path."""
    agent = qualified(deployed.dir / WORKAROUND, "Workflow")
    replicas = replica_containers(recorder, deployed, agent)
    assert replicas, f"{agent} has no replica container"
    for replica in replicas:
        log = docker(recorder, ["logs", replica]).output
        assert certifi.where() in log, log[-2000:]
