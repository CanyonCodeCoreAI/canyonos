# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A workflow's router, the `router:` of its workflow_config.yaml, played by a stand-in
on this machine, on the openrouter-providers workflow: the deploy registers the workflow
group with it, the LLM gateway asks it before each call and applies the model and
provider it answers, and the stop unregisters the workflow group. The cases are steps
on one deploy: once one fails, the rest are skipped. The router's URL is `${ROUTER_URL}`,
from the workflow's `.env`."""

import json
import socket
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from .. import fake_openrouter
from ..harness import (
    Api,
    Endpoint,
    api_url,
    canyonos,
    deployed_endpoint,
    finished,
    poll,
    qualified,
    spans_of,
    stage,
    stop_workflow_group,
    submit,
    workflow_dir,
    workflow_group_id,
)
from ..workflows import load_workflow

pytestmark = pytest.mark.steps

QUERY = "tides"
REQUEST_TIMEOUT = 120
DEPLOY_TIMEOUT = 1800
ROUTED_MODEL = "routed/model"
SPANS_TIMEOUT = 60


class _Router(BaseHTTPRequestHandler):
    """A stand-in router that keeps the path and body of each POST it gets, the
    workflow groups the API lists for the key it registers with, and answers `/route`
    from `answers`, by function."""

    received: list = []
    listed: set = set()
    answers: dict = {}
    recorder = None

    def log_message(self, format, *args):
        """Keep the server quiet."""

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _Router.received.append((self.path, body))
        if self.path == "/register":
            api = Api(_Router.recorder, body["api_url"], body["api_key"])
            workflows = api.get("/v1/workflows").json()
            _Router.listed = {workflow["workflow_group_id"] for workflow in workflows}
        answer = _Router.answers.get(body.get("function"), {})
        reply = json.dumps(answer if self.path == "/route" else {}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)


@dataclass
class Routed:
    """The deployed workflow, its workflow group folder and id, and its two functions as
    the workflow group names them."""

    endpoint: Endpoint
    directory: Path
    group_id: str
    writer: str
    label: str


def _host_address() -> str:
    """This machine's address on its network, which it and its containers both reach."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("10.255.255.255", 1))
        return probe.getsockname()[0]


@pytest.fixture(scope="module")
def routed(recorder, images, tmp_path_factory):
    """openrouter-providers deployed without the dashboard's web app, its `router:` the
    stand-in. Stopped afterwards, whatever the cases did."""
    router = ThreadingHTTPServer(("0.0.0.0", 0), _Router)
    threading.Thread(target=router.serve_forever, daemon=True).start()
    _Router.received.clear()
    _Router.listed = set()
    _Router.answers.clear()
    _Router.recorder = recorder
    workflow = load_workflow("openrouter-providers")
    url = f"http://{_host_address()}:{router.server_port}"
    directory = stage(
        recorder, workflow, tmp_path_factory.mktemp("router"), {"ROUTER_URL": url}
    )
    folder = workflow_dir(directory)
    with next(directory.rglob("workflow_config.yaml")).open("a") as config:
        config.write("router:\n  url: ${ROUTER_URL}\n")
    stop = None
    try:
        canyonos(
            recorder,
            ["deploy", str(folder), "--serve", "false"],
            cwd=directory,
            timeout=DEPLOY_TIMEOUT,
        )
        yield Routed(
            endpoint=deployed_endpoint(recorder, directory),
            directory=directory,
            group_id=workflow_group_id(directory),
            writer=qualified(folder, "WriterAgent.write"),
            label=qualified(folder, "LabelAgent.label"),
        )
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
        router.shutdown()
    assert stop is None or stop.code == 0, stop.output[-2000:]


def test_the_deploy_registers_the_workflow_group(recorder, routed):
    """The deploy sends the router the workflow group's id, and the CanyonOS API's
    address and key it reads the workflow group through, once that API lists the
    workflow group for the key."""
    assert [body for path, body in _Router.received if path == "/register"] == [
        {
            "workflow_group_id": routed.group_id,
            "api_url": api_url(recorder),
            "api_key": recorder.api_key,
        }
    ], _Router.received
    assert routed.group_id in _Router.listed, _Router.listed


def test_the_gateway_applies_what_the_router_answers(recorder, routed):
    """Each call is asked about with its workflow group and function, and goes out on
    the model and provider the router answers for its function."""
    _Router.answers[routed.writer] = {"model": ROUTED_MODEL}
    _Router.answers[routed.label] = {"provider": {"order": ["thrift"]}}
    stand_in = fake_openrouter.shared
    with stand_in.lock:
        stand_in.ledger.clear()
    request_id = submit(recorder, routed.endpoint, QUERY)
    status = finished(recorder, routed.endpoint, request_id, timeout=REQUEST_TIMEOUT)
    assert status["status"] == "done", status
    with stand_in.lock:
        calls = {call["function"]: call for call in stand_in.ledger}
    assert calls["write"]["model"] == ROUTED_MODEL, calls
    assert calls["label"]["provider"] == "Thrift", calls
    asked = [body for path, body in _Router.received if path == "/route"]
    assert {(body["workflow_group_id"], body["function"]) for body in asked} == {
        (routed.group_id, routed.writer),
        (routed.group_id, routed.label),
    }, asked


def test_spans_name_the_provider_that_answered(recorder, routed):
    """Each call's span names the provider that answered it."""
    stand_in = fake_openrouter.shared
    with stand_in.lock:
        stand_in.ledger.clear()
    request_id = submit(recorder, routed.endpoint, QUERY)
    status = finished(recorder, routed.endpoint, request_id, timeout=REQUEST_TIMEOUT)
    assert status["status"] == "done", status
    with stand_in.lock:
        answered = {call["function"]: call["provider"] for call in stand_in.ledger}

    def all_spans():
        spans = spans_of(recorder, request_id)
        return spans if len(spans) == 3 else None

    spans = poll(all_spans, timeout=SPANS_TIMEOUT, what="the request's 3 spans")
    named = {
        span["name"].rsplit(".", 1)[1]: span["attributes"].get("gen_ai.provider.name")
        for span in spans
        if span["parent_span_id"]
    }
    assert named == answered, spans


def test_the_stop_unregisters_the_workflow_group(recorder, routed):
    """The stop unregisters the workflow group, with the key it registered with."""
    stop = stop_workflow_group(recorder, routed.directory)
    assert stop is None or stop.code == 0, stop.output[-2000:]
    assert (
        "/unregister",
        {"workflow_group_id": routed.group_id, "api_key": recorder.api_key},
    ) in _Router.received, _Router.received
