# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The variables that name a workflow group's Redis: the CLI and core import their names
from canyonos_shared, and every core process given an empty CANYONOS_REDIS_PORT uses
6379. The processes run as they do in an agent image, from the build context `canyonos
deploy` generates, and from the core package. Port 6379 may be taken on the machine, so
connections to it are led to a Redis the test starts on a free port."""

import ast
import contextlib
import os
import shutil
import socket
import subprocess
import sys
import time

import pytest
import redis
import requests
from canyonos_core.stub_generator import generate_docker

from ..harness import REPO_ROOT

REDIS_VARIABLES = {"CANYONOS_REDIS_HOST", "CANYONOS_REDIS_PORT"}
SHARED = REPO_ROOT / "packages/core/shared/canyonos_shared"
IMPORTERS = (
    REPO_ROOT / "packages/cli/canyonos",
    REPO_ROOT / "packages/core/canyonos_core",
)
PROTOS = REPO_ROOT / "packages/core/canyonos_core/controller/proto"
START_TIMEOUT = 60

# Python runs a `sitecustomize` module on its path at startup, in child processes too.
LEAD_6379_TO_TEST_REDIS = """
import os
import socket

_getaddrinfo = socket.getaddrinfo


def getaddrinfo(host, port, *args, **kwargs):
    if str(port) == "6379":
        host, port = "127.0.0.1", int(os.environ["TEST_REDIS_PORT"])
    return _getaddrinfo(host, port, *args, **kwargs)


socket.getaddrinfo = getaddrinfo
"""

# The gateway without its HTTPS proxy, whose mitmproxy only agent images install.
SERVE_GATEWAY = """
import sys

from canyonos_core.llm_gateway.app import create_app

create_app().run(host="127.0.0.1", port=int(sys.argv[1]), threaded=True)
"""


def _free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def _string_literals(path):
    """Each string literal in a Python file, with its line."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.lineno, node.value


@pytest.fixture
def test_redis(tmp_path):
    """A client of an empty Redis on a free port."""
    if shutil.which("redis-server") is None:
        pytest.skip("needs redis-server")
    port = _free_port()
    server = subprocess.Popen(
        ["redis-server", "--port", str(port), "--bind", "127.0.0.1", "--save", ""],
        cwd=tmp_path,
        stdout=subprocess.DEVNULL,
    )
    client = redis.Redis(
        host="127.0.0.1", port=port, decode_responses=True, client_name="e2e-test"
    )
    try:
        deadline = time.monotonic() + START_TIMEOUT
        while True:
            try:
                client.ping()
                break
            except redis.ConnectionError:
                assert time.monotonic() < deadline, "redis-server did not start"
                time.sleep(0.1)
        yield client
    finally:
        client.close()
        server.kill()
        server.wait()


@pytest.fixture
def replica_files(tmp_path):
    """The files of an agent image, generated as `canyonos deploy` does."""
    stubs = tmp_path / "grpc_stubs"
    stubs.mkdir()
    subprocess.run(
        [
            sys.executable,
            "-m",
            "grpc_tools.protoc",
            f"-I{PROTOS}",
            f"--python_out={stubs}",
            f"--grpc_python_out={stubs}",
            str(PROTOS / "local_controller.proto"),
        ],
        check=True,
    )
    workflow = tmp_path / "workflow"
    workflow.mkdir()
    agent = workflow / "greeter.py"
    agent.write_text("class Greeter:\n    pass\n")
    image = tmp_path / "image"
    generate_docker(
        "Greeter",
        {"Greeter": agent.name},
        output_dir=str(image),
        grpc_stubs_dir=str(stubs),
        workflow_dir=str(workflow),
    )
    return image


@pytest.fixture
def core_process(tmp_path, test_redis):
    """Start `python <args>` with an empty CANYONOS_REDIS_PORT, and wait until `ready`
    returns something truthy; fail with its output if it exits first."""
    startup = tmp_path / "startup"
    startup.mkdir()
    (startup / "sitecustomize.py").write_text(LEAD_6379_TO_TEST_REDIS)
    inherited = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("CANYONOS_", "GATEWAY_"))
    }

    @contextlib.contextmanager
    def started(args, *, cwd, variables, ready):
        log = tmp_path / "process.log"
        with log.open("w") as output:
            process = subprocess.Popen(
                [sys.executable, *args],
                cwd=cwd,
                env={
                    **inherited,
                    "PYTHONPATH": str(startup),
                    "TEST_REDIS_PORT": str(
                        test_redis.connection_pool.connection_kwargs["port"]
                    ),
                    "CANYONOS_REDIS_HOST": "127.0.0.1",
                    "CANYONOS_REDIS_PORT": "",
                    **variables,
                },
                stdout=output,
                stderr=subprocess.STDOUT,
            )
        try:
            deadline = time.monotonic() + START_TIMEOUT
            while not (answer := ready()):
                assert process.poll() is None, f"it exited:\n{log.read_text()}"
                assert time.monotonic() < deadline, f"not ready:\n{log.read_text()}"
                time.sleep(0.2)
            yield answer
        finally:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    return started


def test_the_cli_and_core_import_the_redis_variable_names():
    shared = {
        value for path in SHARED.glob("*.py") for _, value in _string_literals(path)
    }
    assert REDIS_VARIABLES <= shared, "canyonos_shared does not hold both names"
    copies = [
        f"{path.relative_to(REPO_ROOT)}:{line} {value}"
        for package in IMPORTERS
        for path in sorted(package.rglob("*.py"))
        for line, value in _string_literals(path)
        if value in REDIS_VARIABLES
    ]
    assert not copies, "\n".join(copies)


def test_a_replica_with_an_empty_redis_port_uses_6379(
    core_process, replica_files, test_redis
):
    port = _free_port()
    with core_process(
        ["canyonos_replica_output.py", "local_controller.py", "--port", str(port)],
        cwd=replica_files,
        variables={
            "CANYONOS_AGENT_HOST": "127.0.0.1",
            "CANYONOS_AGENT_NAME": "Greeter",
            "CANYONOS_REPLICA_AGENT": "Greeter",
            "CANYONOS_REPLICA_UID": "1a2b3c4d-0000-0000-0000-000000000000",
        },
        ready=lambda: test_redis.get(f"controller:127.0.0.1:{port}:status"),
    ) as status:
        assert status != "failed"


def test_the_llm_gateway_with_an_empty_redis_port_uses_6379(
    core_process, replica_files, test_redis
):
    port = _free_port()

    def answers():
        try:
            return requests.get(f"http://127.0.0.1:{port}/healthz", timeout=2).ok
        except requests.ConnectionError:
            return False

    before = test_redis.info("stats")["total_connections_received"]
    with core_process(
        ["-c", SERVE_GATEWAY, str(port)],
        cwd=replica_files,
        variables={},
        ready=answers,
    ):
        assert test_redis.info("stats")["total_connections_received"] > before


def test_the_metrics_collector_with_an_empty_redis_port_uses_6379(
    core_process, tmp_path, test_redis
):
    with core_process(
        ["-m", "canyonos_core.machine_metrics_poller.poller"],
        cwd=tmp_path,
        variables={"CANYONOS_AGENT_HOST": "127.0.0.1"},
        ready=lambda: test_redis.hgetall("machine:127.0.0.1:metrics"),
    ) as metrics:
        assert int(metrics["canyonos.machine.cpu.count"]) > 0
