# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""What a failed call leaves behind: a request that timed out while its root call was
queued keeps that failure once a slot frees, and is never run; a caller whose result
could not be delivered gets a full failure record; a question closed with its request
reaches the agent even when the first try fails; and `scripts/core-rules-check.py`
refuses a failure record written by hand."""

import json
import shutil
import subprocess
import sys
import threading
import time
import uuid
from concurrent import futures
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import grpc
import pytest
import redis
from google.protobuf.wrappers_pb2 import StringValue

from canyonos_core.controller.utils import internal_ca
from canyonos_core.controller.utils.grpc_options import add_server_port, open_channel
from canyonos_shared.internal_tls import CA_CERT_ENV, CA_KEY_ENV

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    REPO_ROOT,
    Endpoint,
    canyonos,
    deployed_endpoint,
    finished,
    http,
    poll,
    result_of,
    stage,
    stop_workflow_group,
    submit,
    venv_controller_env,
    workflow_dir,
    workflow_group_redis,
)
from ..workflows import load_workflow

# The workflow's max running time, short so a queued request passes it.
MAX_RUNNING_SECONDS = 5
# How long a "hold" call keeps the replica's one slot: past MAX_RUNNING_SECONDS.
HOLD_SECONDS = 15
WORKFLOW = f"""\
import time

RAN = []


class Workflow:
    def main(self, query: str):
        if query == "ran":
            return {{"ran": list(RAN)}}
        RAN.append(query)
        if query == "hold":
            time.sleep({HOLD_SECONDS})
        return {{"query": query}}
"""
POLICY = f"rules: []\nlimits:\n  max_running_seconds: {MAX_RUNNING_SECONDS}\n"
SERVICE = "local_controller.LocalController"
RECORD_BY_HAND = '''\
"""A call's failure, written by hand."""

NOTE = {"future_id": "", "failed": 1, "error": "The call failed"}
'''


@dataclass(frozen=True)
class OneSlotDeploy:
    directory: Path
    endpoint: Endpoint
    store: redis.Redis


@pytest.fixture(scope="module")
def one_slot(recorder, images, tmp_path_factory):
    """A workflow whose replica runs one call at a time and whose requests may run
    MAX_RUNNING_SECONDS."""
    directory = stage(
        recorder,
        load_workflow("helloworld"),
        tmp_path_factory.mktemp("failure-records"),
        {"CANYONOS_MAX_WORKERS": "1"},
    )
    folder = workflow_dir(directory)
    (folder / "agents" / "workflow.py").write_text(WORKFLOW)
    (folder / "config" / "policy.yaml").write_text(POLICY)
    try:
        canyonos(
            recorder, ["deploy", str(folder)], cwd=directory, timeout=DEPLOY_TIMEOUT
        )
        yield OneSlotDeploy(
            directory=directory,
            endpoint=deployed_endpoint(recorder, directory),
            store=workflow_group_redis(recorder, directory),
        )
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
        assert stop is None or stop.code == 0, stop.output[-2000:]


@pytest.fixture
def as_replica(recorder, one_slot, monkeypatch):
    """Give this process a certificate of the workflow group, as each replica has, so
    the group's controllers and it can call each other."""
    if recorder.target != "venv":
        pytest.skip("only a venv replica can call a server on this machine")
    controller_env = venv_controller_env(one_slot.directory)
    for name in (CA_CERT_ENV, CA_KEY_ENV):
        monkeypatch.setenv(name, controller_env[name])
    for name, value in internal_ca.certificate_env(["127.0.0.1"]).items():
        monkeypatch.setenv(name, value)


class Caller:
    """A replica's gRPC server, as another controller sees it: it answers the first
    `WriteResult` with `refusal` and accepts the rest, keeping each one's JSON."""

    def __init__(self, refusal):
        self.refusal = refusal
        self.address = ""
        self._received = []
        self._lock = threading.Lock()

    @property
    def received(self):
        with self._lock:
            return list(self._received)

    def write_result(self, request, context):
        with self._lock:
            self._received.append(json.loads(request.value))
            first = len(self._received) == 1
        if first:
            context.abort(self.refusal, "refused by the test")
        return StringValue(value="Result written")


# StringValue is JsonResponse on the wire: one string, field 1.
@contextmanager
def _caller(refusal):
    caller = Caller(refusal)
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    handler = grpc.unary_unary_rpc_method_handler(
        caller.write_result,
        request_deserializer=StringValue.FromString,
        response_serializer=StringValue.SerializeToString,
    )
    server.add_generic_rpc_handlers(
        (grpc.method_handlers_generic_handler(SERVICE, {"WriteResult": handler}),)
    )
    caller.address = f"127.0.0.1:{add_server_port(server, 0)}"
    server.start()
    try:
        yield caller
    finally:
        server.stop(grace=None).wait()


def _execute(address, call):
    """Send `call` to the replica at `address`, as another replica forwards one."""
    with open_channel(address) as channel:
        channel.unary_unary(
            f"/{SERVICE}/Execute",
            request_serializer=StringValue.SerializeToString,
            response_deserializer=StringValue.FromString,
        )(StringValue(value=json.dumps(call)), timeout=30)


def _status(recorder, deploy, request_id):
    url = f"{deploy.endpoint.url}/status/{request_id}"
    return http(recorder, "GET", url, headers=deploy.endpoint.headers).json()


def test_a_request_that_timed_out_in_the_queue_stays_failed_and_never_runs(
    recorder, one_slot
):
    store = one_slot.store
    submit(recorder, one_slot.endpoint, "hold")
    held_since = time.monotonic()
    request_id = submit(recorder, one_slot.endpoint, "queued")
    root_key = f"future:{store.get(f'request:{request_id}:future')}"
    # A call not finished yet keeps the request from being cleaned up, and so locked,
    # before the slot frees.
    calls_key, unfinished = f"request:{request_id}:futures", f"open-{request_id}"
    store.sadd(calls_key, unfinished)
    try:
        timed_out = {
            "request_id": request_id,
            "status": "error",
            "error": f"Request ran over {MAX_RUNNING_SECONDS} seconds",
        }
        status = finished(recorder, one_slot.endpoint, request_id, timeout=60)
        assert status == timed_out, status
        ended = store.hgetall(root_key)
        assert ended["error_name"] == "RequestTimedOut", ended
        assert time.monotonic() - held_since < HOLD_SECONDS, "the slot freed too early"

        # The slot frees, and the queued call's turn comes and goes.
        time.sleep(max(0, held_since + HOLD_SECONDS + 3 - time.monotonic()))
        _, ran = result_of(recorder, one_slot.endpoint, "ran", timeout=60)

        assert not store.exists(f"request:{request_id}:locked")
        assert _status(recorder, one_slot, request_id) == timed_out
        root = store.hgetall(root_key)
        for field in ("failed", "error", "error_name", "finished_at"):
            assert root.get(field) == ended[field], (field, ended, root)
        assert "hold" in ran["ran"] and "queued" not in ran["ran"], ran
    finally:
        store.srem(calls_key, unfinished)


def test_a_caller_whose_result_was_not_delivered_gets_a_full_failure(
    recorder, one_slot, as_replica
):
    routed = one_slot.store.hget("routing_table:addresses", one_slot.endpoint.agent)
    [replica] = json.loads(routed)
    future_id = str(uuid.uuid4())
    before = time.time_ns()
    # The caller refuses the result as gRPC refuses one over its size limit.
    with _caller(grpc.StatusCode.RESOURCE_EXHAUSTED) as caller:
        _execute(
            replica,
            {
                "service": one_slot.endpoint.agent,
                "function": "main",
                "args": {"query": "undelivered"},
                "future_id": future_id,
                "parent": str(uuid.uuid4()),
                "request_id": str(uuid.uuid4()),
                "origin": caller.address,
                "route_to": replica,
            },
        )
        result, note = poll(
            lambda: caller.received if len(caller.received) == 2 else None,
            timeout=60,
            interval=0.5,
            what="the caller to hear that its result was not delivered",
        )
    assert json.loads(result["result"]) == {"query": "undelivered"}, result
    assert note["future_id"] == future_id, note
    assert int(note["failed"]) == 1 and "result" not in note, note
    assert "Could not send the result of" in note["error"], note
    stored = one_slot.store.hgetall(f"future:{future_id}")
    assert note.get("error_name") == stored["error_name"] == "ResultNotDelivered", note
    assert before <= int(note.get("finished_at") or 0) <= time.time_ns(), note


def test_a_closed_question_reaches_its_agent_after_a_failed_try(
    recorder, one_slot, as_replica
):
    question_id = str(uuid.uuid4())
    with _caller(grpc.StatusCode.UNAVAILABLE) as asker:
        request_id = submit(recorder, one_slot.endpoint, "hold")
        now = time.time_ns() // 1_000_000
        # Its wait for an answer has passed, so the request's running time counts.
        question = {
            "future_id": question_id,
            "question": "Which one?",
            "asked_at": now - 2,
            "expires_at": now - 1,
            "address": asker.address,
        }
        one_slot.store.rpush(f"request:{request_id}:waiting", json.dumps(question))
        status = finished(recorder, one_slot.endpoint, request_id, timeout=60)
        assert status["status"] == "error", status
        poll(
            lambda: asker.received,
            timeout=30,
            interval=0.5,
            what="the first try to tell the agent its question was closed",
        )
        _, note = poll(
            lambda: asker.received if len(asker.received) == 2 else None,
            timeout=30,
            interval=0.5,
            what="a second try to tell the agent its question was closed",
        )
    assert note["future_id"] == question_id, note
    assert note["request_id"] == request_id, note
    assert int(note["failed"]) == 1, note
    assert note["error"] == "Request finished before the question was answered", note
    assert note["error_name"] == "RequestFinished" and note["finished_at"], note


def _core_rules(checkout):
    return subprocess.run(
        [sys.executable, "scripts/core-rules-check.py"],
        cwd=checkout,
        capture_output=True,
        text=True,
        timeout=300,
    )


def test_a_failure_record_written_by_hand_fails_the_core_rules_check(tmp_path):
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    checkout = tmp_path / "checkout"
    for name in filter(None, listed):
        source = REPO_ROOT / name
        if source.is_file() and not source.is_symlink():
            (checkout / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(source, checkout / name)
    subprocess.run(["git", "init", "-q"], cwd=checkout, check=True)

    clean = _core_rules(checkout)
    assert clean.returncode == 0, clean.stdout + clean.stderr

    by_hand = Path("packages/core/canyonos_core/controller/can_1308_by_hand.py")
    (checkout / by_hand).write_text(RECORD_BY_HAND)
    refused = _core_rules(checkout)
    assert refused.returncode == 1, refused.stdout + refused.stderr
    assert f"{by_hand}:3:" in refused.stdout, refused.stdout + refused.stderr
