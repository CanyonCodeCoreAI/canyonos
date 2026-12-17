# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The LLM gateway and proxy inside an agent replica, checked from inside its
container against a fake provider: calls reach the gateway, streams arrive chunk
by chunk, a child process is caught, other calls pass through, a call or log line
after its future was deleted leaves no key behind, published prices load, and a killed
gateway comes back. It kills a gateway, so it runs after the
queries.

The check runs as its own process in the replica, outside the agent's, so it sets
the future-id header itself; that the agent's own calls carry it is shown by the
tokens the query's model calls record (test_3, `llm` trait). It changes the LLM config
and routing, then puts them back, as the Global Controller's Redis user: the replica's own
may write only a request's keys."""

from pathlib import Path

from ..fleet import routed_replicas, store
from ..harness import REPO_ROOT, docker, manifest, qualified, redis_password

GATEWAY_CHECK = Path(__file__).parent.parent / "gateway_check.py"
IN_REPLICA = "/tmp/gateway_check.py"
# The Global Controller's cleanup, which no replica image carries, beside the check that runs it.
REQUEST_CLEANUP = (
    REPO_ROOT / "packages/core/canyonos_core/controller/utils/request_cleanup.py"
)
CLEANUP_IN_REPLICA = "/tmp/request_cleanup.py"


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
    try:
        docker(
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
            ],
            timeout=300,
            env={"CANYONOS_REDIS_PASSWORD": redis_password(recorder, deployed.dir)},
        )
    finally:
        docker(
            recorder,
            ["exec", replica, "rm", "-f", IN_REPLICA, CLEANUP_IN_REPLICA],
            check=False,
        )
