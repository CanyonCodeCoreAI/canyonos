# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Redis stops for longer than a replica may go without a heartbeat while two calls run,
then starts again. The call whose replica restarted in place meanwhile is sent to it
again at once: the time Redis was down doesn't count against a replica that could not
report then. The call whose replica kept running is neither failed nor sent again, and
it finishes. A real Local Controller forwards the calls to two stand-in replicas, whose
heartbeats the test writes, so what each last reported is known."""

import importlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from concurrent import futures
from dataclasses import dataclass, field
from pathlib import Path

import grpc
import pytest
import redis

from canyonos_core.controller.utils.redis_client import load_functions

from ..harness import poll

REPO_ROOT = Path(__file__).resolve().parents[3]
PROTO_DIR = REPO_ROOT / "packages/core/canyonos_core/controller/proto"
WORKFLOW = "Can1312"
REQUEST_ID = "can-1312-request"
HEARTBEAT_SECONDS = 2
# Longer than the six heartbeats a replica may miss.
OUTAGE_SECONDS = 8 * HEARTBEAT_SECONDS
# Within six heartbeats of Redis being back, as neither replica reports before it is over.
RERUN_TIMEOUT = 5 * HEARTBEAT_SECONDS
START_TIMEOUT = 60

pytestmark = pytest.mark.skipif(
    shutil.which("redis-server") is None, reason="needs redis-server"
)


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@dataclass
class Redis:
    """A redis-server that keeps its data in `folder` while it is stopped."""

    folder: Path
    port: int = field(default_factory=_free_port)

    def start(self, port=None):
        port = port or self.port
        self.process = subprocess.Popen(
            ["redis-server", "--port", str(port), "--bind", "127.0.0.1"]
            + ["--dir", str(self.folder), "--save", ""],
            stdout=subprocess.DEVNULL,
        )
        self.client = redis.Redis(
            host="127.0.0.1", port=port, decode_responses=True, client_name="e2e-test"
        )

        def answers():
            try:
                return self.client.ping()
            except redis.RedisError:
                return False

        poll(answers, timeout=START_TIMEOUT, interval=0.1, what="Redis to answer")

    def stop(self):
        self.client.shutdown(save=True)
        self.process.wait(timeout=START_TIMEOUT)


class StandInReplica:
    """A replica of `agent` that takes every call sent to it and finishes none. It
    keeps the calls it took, and reports a heartbeat only when told to."""

    def __init__(self, agent, messages, services):
        self.agent = f"{WORKFLOW}.{agent}"
        self.started_at = str(time.time() - 60)
        self.taken = []
        stand_in = self

        class Servicer(services.LocalControllerServicer):
            def Execute(self, request, context):
                context.set_trailing_metadata(
                    (("canyonos-started-at", stand_in.started_at),)
                )
                stand_in.taken.append(json.loads(request.response))
                return messages.JsonResponse(response="Request queued")

        self.server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
        services.add_LocalControllerServicer_to_server(Servicer(), self.server)
        self.address = f"127.0.0.1:{self.server.add_insecure_port('127.0.0.1:0')}"
        self.server.start()

    def report(self, client, observed_at=None):
        client.hset(
            f"controller:{self.address}:metrics",
            mapping={
                "started_at": self.started_at,
                "observed_at": observed_at or time.time(),
            },
        )

    def runs_of(self, future_id):
        return [call for call in self.taken if call["future_id"] == future_id]


@pytest.fixture
def grpc_modules(tmp_path, monkeypatch):
    """The Local Controller's generated gRPC modules, in a folder of their own."""
    folder = tmp_path / "stubs"
    folder.mkdir()
    subprocess.run(
        [sys.executable, "-m", "grpc_tools.protoc", f"-I{PROTO_DIR}"]
        + [f"--python_out={folder}", f"--grpc_python_out={folder}"]
        + ["local_controller.proto"],
        check=True,
    )
    monkeypatch.syspath_prepend(str(folder))
    return (
        folder,
        importlib.import_module("local_controller_pb2"),
        importlib.import_module("local_controller_pb2_grpc"),
    )


@pytest.fixture
def store(tmp_path):
    folder = tmp_path / "redis"
    folder.mkdir()
    server = Redis(folder)
    server.start()
    # As the Global Controller does before a replica starts.
    load_functions(server.client)
    yield server
    server.process.kill()
    server.process.wait()


@pytest.fixture
def replicas(grpc_modules, store):
    """A stand-in replica each of the agents Restarted and Steady, both routed."""
    _, messages, services = grpc_modules
    both = [
        StandInReplica(agent, messages, services) for agent in ("Restarted", "Steady")
    ]
    routed = {replica.agent: json.dumps([replica.address]) for replica in both}
    store.client.sadd("routing_table:agents", *routed)
    for table in ("addresses", "replicas"):
        store.client.hset(f"routing_table:{table}", mapping=routed)
    store.client.hset("limits:max_reruns", WORKFLOW, 1)
    for replica in both:
        store.client.sadd("routing_table:up", replica.agent)
        replica.report(store.client)
    yield both
    for replica in both:
        replica.server.stop(0)


@pytest.fixture
def controller(grpc_modules, store, replicas, tmp_path):
    """A running Local Controller with no agent of its own, as (stub, log file)."""
    stubs, _, services = grpc_modules
    port = _free_port()
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("CANYONOS_")
    }
    log = tmp_path / "local_controller.log"
    with log.open("w") as output:
        process = subprocess.Popen(
            [sys.executable, "-m", "canyonos_core.controller.local_controller"]
            + ["--port", str(port)],
            env={
                **environment,
                "PYTHONPATH": str(stubs),
                "PYTHONUNBUFFERED": "1",
                "CANYONOS_AGENT_HOST": "127.0.0.1",
                "CANYONOS_AGENT_NAME": "endpoint",
                "CANYONOS_REDIS_HOST": "127.0.0.1",
                "CANYONOS_REDIS_PORT": str(store.port),
                "CANYONOS_POLL_INTERVAL": str(HEARTBEAT_SECONDS),
                "CANYONOS_MEMORY_LIMIT_MB": "1024",
            },
            stdout=output,
            stderr=subprocess.STDOUT,
        )

    def healthy():
        assert process.poll() is None, log.read_text()[-4000:]
        return store.client.get(f"controller:127.0.0.1:{port}:status") == "healthy"

    try:
        poll(healthy, timeout=START_TIMEOUT, interval=0.5, what="a Local Controller")
        with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
            yield services.LocalControllerStub(channel), log
    finally:
        process.send_signal(signal.SIGKILL)
        process.wait()
        print(log.read_text()[-8000:])


def _send(controller, messages, client, replica):
    """Send a call to `replica`'s agent through the Local Controller, as a running call
    of the same request would, and return its ID once the replica took it."""
    future_id = f"call-{replica.agent}"
    call = {
        "future_id": future_id,
        "request_id": REQUEST_ID,
        "parent": "root-call",
        "service": replica.agent,
        "args": {"name": "World"},
        "created_at": time.time_ns(),
    }
    client.hset(
        f"future:{future_id}",
        mapping={**call, "method": "hello", "args": json.dumps(call["args"])},
    )
    client.sadd(f"request:{REQUEST_ID}:futures", future_id)
    controller.Execute(
        messages.JsonResponse(response=json.dumps({**call, "function": "hello"})),
        timeout=10,
    )
    poll(
        lambda: replica.runs_of(future_id),
        timeout=START_TIMEOUT,
        interval=0.2,
        what=f"{replica.agent} to take its call",
    )
    return future_id


def test_time_redis_was_down_counts_against_no_replica(
    grpc_modules, store, replicas, controller
):
    _, messages, _ = grpc_modules
    stub, log = controller
    restarted, steady = replicas
    lost_call = _send(stub, messages, store.client, restarted)
    steady_call = _send(stub, messages, store.client, steady)
    for replica in replicas:
        replica.report(store.client)

    store.stop()
    stopped_at = time.time()
    # The new process at the same address reported just as Redis stopped.
    restarted.started_at = str(stopped_at)
    store.start(port=_free_port())
    restarted.report(store.client, observed_at=stopped_at)
    store.stop()
    time.sleep(stopped_at + OUTAGE_SECONDS - time.time())
    store.start()

    poll(
        lambda: len(restarted.runs_of(lost_call)) == 2,
        timeout=RERUN_TIMEOUT,
        interval=0.2,
        what="the call to run again on its replica, which restarted in place",
    )
    for replica in replicas:
        replica.report(store.client)
    # Two more passes of the Local Controller.
    time.sleep(2 * HEARTBEAT_SECONDS + 1)
    assert len(restarted.runs_of(lost_call)) == 2, log.read_text()[-4000:]
    assert len(steady.runs_of(steady_call)) == 1, log.read_text()[-4000:]

    for future_id in (lost_call, steady_call):
        result = {
            "future_id": future_id,
            "request_id": REQUEST_ID,
            "result": json.dumps("Hello, World!"),
            "failed": 0,
            "error": "",
        }
        stub.WriteResult(messages.JsonResponse(response=json.dumps(result)), timeout=10)
        record = store.client.hgetall(f"future:{future_id}")
        assert record.get("result") == result["result"], record
        assert record.get("failed") in (None, "0"), record
