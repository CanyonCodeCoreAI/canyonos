# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Startup and runtime errors say what to do about them: `canyonos deploy` shows the
error and the line of an agent that exits as it starts, and names an agent that starts
slowly; a call that sets a signal handler is told that methods run in threads, and a
result too large to send to its caller is reported with its size and the limit."""

import json
import queue
import re
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import grpc
import pytest
from canyonos_core.controller.utils import internal_ca, internal_tls
from canyonos_core.controller.utils.grpc_options import (
    GRPC_SERVER_OPTIONS,
    add_server_port,
    open_channel,
)
from google.protobuf.wrappers_pb2 import StringValue

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    canyonos,
    deployed_endpoint,
    finished,
    qualified,
    stage,
    stop_workflow_group,
    submit,
    venv_controller_env,
    workflow_dir,
    workflow_group_redis,
)
from ..workflows import load_workflow

REQUEST_TIMEOUT = 240
MB = 1024 * 1024
MAX_MESSAGE_BYTES = 64 * MB
SERVICE = "local_controller.LocalController"
# Longer than a deploy stays quiet before it says what holds it up.
SLOW_SECONDS = 200

EXIT_MESSAGE = "e2e-exit: the vault token is missing"
EXIT_LINE = "sys.exit(NO_TOKEN)"
EXITING_AGENT = f"""\
import sys

NO_TOKEN = {EXIT_MESSAGE!r}


class HelloAgent:
    def __init__(self):
        {EXIT_LINE}

    def hello(self, name: str) -> str:
        return name
"""
EXIT_LINE_NUMBER = EXITING_AGENT[: EXITING_AGENT.index(EXIT_LINE)].count("\n") + 1

SLOW_AGENT = f"""\
import time


class HelloAgent:
    def __init__(self):
        time.sleep({SLOW_SECONDS})

    def hello(self, name: str) -> str:
        return name
"""

# Each quote takes two bytes in the message that carries the result: the 34 MB result
# can be stored, but its message is over 64 MB.
LARGE_AGENT = f"""\
class HelloAgent:
    def hello(self, name: str) -> str:
        return '"' * (34 * {MB})
"""
SIGNAL_WORKFLOW = """\
import signal


class Workflow:
    def main(self, query: str):
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        return {"handler": "set"}
"""


def _stage(recorder, tmp_path, agents):
    """helloworld with the `agents` files replaced, by name."""
    directory = stage(recorder, load_workflow("helloworld"), tmp_path, {})
    for name, source in agents.items():
        (workflow_dir(directory) / "agents" / name).write_text(source)
    return directory


def _deploy(recorder, directory, check=True):
    return canyonos(
        recorder,
        ["deploy", str(workflow_dir(directory)), "--serve", "false"],
        cwd=directory,
        timeout=DEPLOY_TIMEOUT,
        check=check,
    )


@pytest.fixture(scope="module")
def running(recorder, images, tmp_path_factory):
    """The folder of a running workflow group whose HelloAgent returns a large result
    and whose Workflow sets a signal handler."""
    directory = _stage(
        recorder,
        tmp_path_factory.mktemp("clear-errors"),
        {"hello_agent.py": LARGE_AGENT, "workflow.py": SIGNAL_WORKFLOW},
    )
    try:
        _deploy(recorder, directory)
        yield directory
    finally:
        stop_workflow_group(recorder, directory, clean=True)


def _encode(message):
    """`message` as a local_controller.JsonResponse: one string field, number 1."""
    return StringValue(value=json.dumps(message)).SerializeToString()


@contextmanager
def _caller():
    """A replica that calls agents, as a gRPC server: its address, and the queue of the
    results it is sent."""
    results = queue.Queue()

    def write_result(request, context):
        results.put(json.loads(StringValue.FromString(request).value))
        return _encode("Result written")

    server = grpc.server(
        ThreadPoolExecutor(max_workers=2),
        options=GRPC_SERVER_OPTIONS,
    )
    handlers = {"WriteResult": grpc.unary_unary_rpc_method_handler(write_result)}
    server.add_generic_rpc_handlers(
        (grpc.method_handlers_generic_handler(SERVICE, handlers),)
    )
    port = add_server_port(server, 0)
    server.start()
    try:
        yield f"127.0.0.1:{port}", results
    finally:
        server.stop(0)


def _sizes(text):
    """Every size `text` gives with its unit, in bytes."""
    units = {"b": 1, "byte": 1, "bytes": 1, "mb": MB, "mib": MB}
    found = re.findall(r"(\d[\d,_]*(?:\.\d+)?)[ -]?(bytes?|B|MB|MiB)\b", text)
    return [
        float(re.sub("[,_]", "", number)) * units[unit.lower()]
        for number, unit in found
    ]


def test_a_signal_handler_error_says_methods_run_in_threads(recorder, running):
    endpoint = deployed_endpoint(recorder, running)
    request_id = submit(recorder, endpoint, "World")
    status = finished(recorder, endpoint, request_id, timeout=REQUEST_TIMEOUT)
    assert status["status"] == "error", status
    python_text = "signal only works in main thread of the main interpreter"
    explanation = status["error"].replace(python_text, "")
    assert re.search(r"\bthreads?\b", explanation, re.IGNORECASE), status["error"]


def test_a_result_too_large_to_send_gives_its_size_and_the_limit(
    recorder, running, monkeypatch
):
    """The test is the calling replica: on venv every agent of a workflow runs in one
    replica, which sends its own calls no message. The call has no request id, so its
    large result is not stored as a trace: that would stall the CanyonOS API, which
    other tests use at the same time."""
    if recorder.target != "venv":
        pytest.skip("only venv's replicas run where the test can call them")
    environment = venv_controller_env(running)
    for name in (internal_tls.CA_CERT_ENV, internal_ca.CA_KEY_ENV):
        monkeypatch.setenv(name, environment[name])
    for name, value in internal_ca.certificate_env(["e2e-caller"]).items():
        monkeypatch.setenv(name, value)
    store = workflow_group_redis(recorder, running)
    [replica] = [
        store.hget(key, "address") for key in store.scan_iter("agent_instance:*")
    ]
    with _caller() as (origin, results), open_channel(replica) as channel:
        channel.unary_unary(f"/{SERVICE}/Execute")(
            _encode(
                {
                    "service": qualified(workflow_dir(running), "HelloAgent"),
                    "function": "hello",
                    "args": {"name": "World"},
                    "future_id": secrets.token_hex(8),
                    "parent": secrets.token_hex(8),
                    "created_at": str(time.time_ns()),
                    "origin": origin,
                    "route_to": replica,
                }
            ),
            timeout=30,
        )
        outcome = results.get(timeout=REQUEST_TIMEOUT)
    error = outcome["error"]
    assert outcome["failed"] and "HelloAgent.hello" in error, error
    sizes = _sizes(error)
    assert MAX_MESSAGE_BYTES in sizes, f"no 64 MB limit in: {error}"
    # The size of the result alone or of its message, in units of 1000 or 1024.
    results_sizes = [s for s in sizes if s >= 33 * MB and s != MAX_MESSAGE_BYTES]
    assert results_sizes, f"no size of the result in: {error}"


def test_an_agent_that_exits_at_startup_shows_its_error_and_line(
    recorder, images, tmp_path
):
    directory = _stage(recorder, tmp_path, {"hello_agent.py": EXITING_AGENT})
    try:
        call = _deploy(recorder, directory, check=False)
    finally:
        stop_workflow_group(recorder, directory, clean=True)
    end = call.output[-3000:]
    assert call.code != 0, end
    assert EXIT_MESSAGE in call.output, end
    location = rf"\.py\"?(?::|, line |, | line ){EXIT_LINE_NUMBER}\b"
    assert EXIT_LINE in call.output or re.search(location, call.output), end


def test_a_slow_start_names_its_agent(recorder, images, tmp_path):
    directory = _stage(recorder, tmp_path, {"hello_agent.py": SLOW_AGENT})
    try:
        call = _deploy(recorder, directory)
    finally:
        stop_workflow_group(recorder, directory, clean=True)
    assert "HelloAgent" in call.output, call.output[-3000:]
