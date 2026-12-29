# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""With a max input size far under 0.1 MB, the refusal of an input over it gives the
input's size and the limit closely enough to tell them apart, both from the CanyonOS API
and from a replica that gets the call itself."""

import json
import re
import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest
import redis
from google.protobuf.wrappers_pb2 import StringValue

from canyonos_core.controller.utils import internal_ca
from canyonos_core.controller.utils.grpc_options import open_channel
from canyonos_shared.internal_tls import CA_CERT_ENV, CA_KEY_ENV

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    Endpoint,
    canyonos,
    deployed_endpoint,
    http,
    stage,
    stop_workflow_group,
    venv_controller_env,
    workflow_dir,
    workflow_group_redis,
)
from ..workflows import load_workflow

MAX_INPUT_MB = 0.01
MAX_INPUT_BYTES = MAX_INPUT_MB * 1024 * 1024
QUERY = "x" * 20 * 1024
WORKFLOW = """\
class Workflow:
    def main(self, query: str):
        return {"size": len(query)}
"""
POLICY = f"rules: []\nlimits:\n  max_input_mb: {MAX_INPUT_MB}\n"
REFUSAL = re.compile(
    r"The input is (?P<size>[\d.,]+ \w+)\. "
    r"Workflow \S+ accepts at most (?P<limit>[\d.,]+ \w+)\."
)
UNIT_BYTES = {"B": 1, "byte": 1, "bytes": 1, "KB": 1024, "MB": 1024 * 1024}


@dataclass(frozen=True)
class SmallLimitDeploy:
    directory: Path
    endpoint: Endpoint
    store: redis.Redis


@pytest.fixture(scope="module")
def small_limit(recorder, images, tmp_path_factory):
    """A workflow whose policy.yaml sets a max input size of MAX_INPUT_MB."""
    directory = stage(
        recorder,
        load_workflow("helloworld"),
        tmp_path_factory.mktemp("small-input-limit"),
        {},
    )
    folder = workflow_dir(directory)
    (folder / "agents" / "workflow.py").write_text(WORKFLOW)
    (folder / "config" / "policy.yaml").write_text(POLICY)
    try:
        canyonos(
            recorder, ["deploy", str(folder)], cwd=directory, timeout=DEPLOY_TIMEOUT
        )
        yield SmallLimitDeploy(
            directory=directory,
            endpoint=deployed_endpoint(recorder, directory),
            store=workflow_group_redis(recorder, directory),
        )
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
        assert stop is None or stop.code == 0, stop.output[-2000:]


def _bytes(text):
    """The bytes a size such as `1.5 KB` stands for."""
    number, unit = text.split()
    return float(number.replace(",", "")) * UNIT_BYTES[unit]


def _assert_tells_size_from_limit(message):
    refusal = REFUSAL.search(message)
    assert refusal, message
    assert refusal["size"] != refusal["limit"], message
    # A tenth off leaves room for rounding, and for a KB of 1000 bytes.
    assert _bytes(refusal["size"]) == pytest.approx(len(QUERY), rel=0.1), message
    assert _bytes(refusal["limit"]) == pytest.approx(MAX_INPUT_BYTES, rel=0.1), message


def test_the_api_tells_a_small_input_from_its_limit(recorder, small_limit):
    endpoint = small_limit.endpoint
    call = http(
        recorder,
        "POST",
        f"{endpoint.url}/{endpoint.route}",
        json={endpoint.argument: QUERY},
        headers=endpoint.headers,
        check=False,
    )
    assert call.code == 413, call.output[-500:]
    refusal = call.json()
    assert refusal["error_name"] == "InputTooLarge", refusal
    _assert_tells_size_from_limit(refusal["error"])


def test_a_replica_tells_a_small_input_from_its_limit(
    recorder, small_limit, monkeypatch
):
    if recorder.target != "venv":
        pytest.skip("only a venv replica can be called from this machine")
    # A certificate of the workflow group, as each replica has.
    controller_env = venv_controller_env(small_limit.directory)
    for name in (CA_CERT_ENV, CA_KEY_ENV):
        monkeypatch.setenv(name, controller_env[name])
    for name, value in internal_ca.certificate_env(["127.0.0.1"]).items():
        monkeypatch.setenv(name, value)

    agent = small_limit.endpoint.agent
    [replica] = json.loads(small_limit.store.hget("routing_table:addresses", agent))
    root_call = {
        "service": agent,
        "function": "main",
        "args": {"query": QUERY},
        "future_id": uuid.uuid4().hex[:16],
        "parent": "",
        "request_id": uuid.uuid4().hex,
    }
    with open_channel(replica) as channel:
        # StringValue is JsonResponse on the wire: one string, field 1.
        reply = channel.unary_unary(
            "/local_controller.LocalController/Execute",
            request_serializer=StringValue.SerializeToString,
            response_deserializer=StringValue.FromString,
        )(StringValue(value=json.dumps(root_call)), timeout=30)
    refused = json.loads(reply.value)["refused"]
    assert refused["error_name"] == "InputTooLarge", refused
    _assert_tells_size_from_limit(refused["error"])
