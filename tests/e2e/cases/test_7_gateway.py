# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The LLM gateway and proxy inside an agent replica, checked from inside its
container against a fake provider: calls reach the gateway, streams arrive chunk
by chunk, a child process is caught, other calls pass through, OpenAI calls go to the
replay stand-in, a call or log line after its future was deleted leaves no key behind,
published prices load, calls whose cost can't be recorded are counted, and a killed
gateway comes back. Then, with Redis paused, a call's tokens are kept by the gateway and
arrive once Redis is back. It kills a gateway and pauses Redis, so it runs after the
queries.

The check runs as its own process in the replica, outside the agent's, so it sets
the future-id header itself; that the agent's own calls carry it is shown by the
tokens the query's model calls record (test_3, `llm` trait). It changes the LLM config
and routing, then puts them back, as the Global Controller's Redis user: the replica's own
may write only a request's keys."""

import time
from pathlib import Path

import pytest

from ..fleet import routed_replicas, store
from ..harness import REPO_ROOT, docker, manifest, qualified, redis_password

GATEWAY_CHECK = Path(__file__).parent.parent / "gateway_check.py"
IN_REPLICA = "/tmp/gateway_check.py"
# The Global Controller's cleanup, which no replica image carries, beside the check that runs it.
REQUEST_CLEANUP = (
    REPO_ROOT / "packages/core/canyonos_core/controller/utils/request_cleanup.py"
)
CLEANUP_IN_REPLICA = "/tmp/request_cleanup.py"


@pytest.mark.trait("gateway")
def test_gateway_inside_a_replica(recorder, deployed):
    served = {
        qualified(deployed.workflow_dir, route["agent"])
        for route in manifest(deployed.workflow_dir)["endpoint"]["routes"]
    }
    agent = next(name for name in deployed.agents if name not in served)
    routed = routed_replicas(store(recorder, deployed), agent)
    assert routed, f"{agent} has no routed replica"
    replica = routed[0].container
    state = docker(recorder, ["inspect", "-f", "{{.State.Status}}", replica]).output
    assert state.strip() == "running", f"{replica} is {state.strip()}"
    docker(recorder, ["cp", str(GATEWAY_CHECK), f"{replica}:{IN_REPLICA}"])
    docker(recorder, ["cp", str(REQUEST_CLEANUP), f"{replica}:{CLEANUP_IN_REPLICA}"])
    password = {"CANYONOS_REDIS_PASSWORD": redis_password(recorder, deployed.dir)}

    def run_check(*args, timeout=300):
        return docker(
            recorder,
            [
                "exec",
                "-e",
                "CANYONOS_REDIS_USERNAME=controller",
                "-e",
                "CANYONOS_REDIS_PASSWORD",
                replica,
                "python",
                IN_REPLICA,
                *args,
            ],
            timeout=timeout,
            env=password,
        )

    try:
        run_check()
        # A Redis that stops answering, as one that is slow or full would: the call
        # waits out the gateway's short retries, then the gateway keeps its tokens.
        redis_container = f"{deployed.group}-redis-localhost"
        paused_at = time.time()
        docker(recorder, ["pause", redis_container])
        try:
            future = (
                run_check("outage-call", timeout=180).stdout.strip().splitlines()[-1]
            )
        finally:
            docker(recorder, ["unpause", redis_container], check=False)
        logs = docker(
            recorder, ["logs", "--since", str(int(paused_at) - 5), replica]
        ).output
        assert f"Redis did not take the tokens of future:{future}" in logs, (
            "the gateway did not keep the tokens written while Redis was paused"
        )
        run_check("outage-check", future)
    finally:
        docker(
            recorder,
            ["exec", replica, "rm", "-f", IN_REPLICA, CLEANUP_IN_REPLICA],
            check=False,
        )
