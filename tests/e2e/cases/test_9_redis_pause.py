# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A workflow group's Redis that stops answering for a while, as when the machine it
runs on is reclaimed and comes back, takes no replica down with it. With every agent at
two replicas, and the scaler's own sample counting them, a request is sent and Redis is
paused for 45 seconds: no replica can write its heartbeat, yet once Redis answers again
the request finishes, every replica runs in the same container it ran in before, and the
Global Controller removed none (the reconciler counts a heartbeat stale from when it
first sees it so, and a replica's liveness check ignores a heartbeat that fails on
Redis). After test_9_crash, so the Redis paused is one that started again."""

import json
import time

import pytest

from ..fleet import agent_status, replica_containers, routed_replicas, store
from ..harness import docker, finished, poll, submit, workflow_name

pytestmark = pytest.mark.trait("lifecycle")

REPLICAS = 2
POLICY = {
    "min_replicas": REPLICAS,
    "max_replicas": REPLICAS,
    "metric": "queue_length_total",
    "scale_up_above": 10,
    "scale_down_below": 1,
}
SCALE_TIMEOUT = 240
PAUSE_SECONDS = 45
# Past the reconciler's stale window (3 polls of 5 s) after Redis is back, twice over.
AFTER_PAUSE_SECONDS = 30
# From the request sent to its answer, the pause included.
REQUEST_TIMEOUT = 300
REMOVED = ("Removing replica", "Removed replica")


def _scaling_path(deployed):
    return (
        f"/v1/workflow-groups/{deployed.workflow_group_id}"
        f"/workflows/{deployed.workflow_id}/scaling"
    )


def _policy(deployed):
    """The workflow's scaling policy as the dashboard reports it."""
    return deployed.api.get(_scaling_path(deployed)).json()["workflows"][
        workflow_name(deployed.workflow_dir)
    ]


def _sampled_at(redis_client, agent, count):
    """Whether the newest scaling sample of `agent` the Global Controller wrote counts
    `count` replicas expected and running: the scaler decides from it."""
    raw = redis_client.lindex(f"agent:{agent}:samples", 0)
    sample = json.loads(raw) if raw else {}
    return sample.get("replicas_expected") == sample.get("replicas_running") == count


def _all_at(recorder, deployed, count):
    """Whether every agent runs `count` replicas, routed, with no other container, and
    the scaler has seen it."""
    redis_client = store(recorder, deployed)
    return all(
        agent_status(recorder, deployed, agent) == (count, count, None)
        and len(routed_replicas(redis_client, agent)) == count
        and len(replica_containers(recorder, deployed, agent)) == count
        and _sampled_at(redis_client, agent, count)
        for agent in deployed.agents
    )


def _replica_runs(recorder, deployed):
    """Every replica container by name, with its id, start time and restart count."""
    names = [
        name
        for agent in deployed.agents
        for name in replica_containers(recorder, deployed, agent)
    ]
    listing = docker(
        recorder,
        ["inspect", "-f", "{{.Name}} {{.Id}} {{.State.StartedAt}} {{.RestartCount}}"]
        + names,
    ).output
    return dict(line.lstrip("/").split(" ", 1) for line in listing.splitlines())


def _routed(recorder, deployed):
    redis_client = store(recorder, deployed)
    return {
        agent: sorted(r.replica_id for r in routed_replicas(redis_client, agent))
        for agent in deployed.agents
    }


def test_replicas_outlast_a_redis_that_stops_answering(recorder, deployed):
    path = _scaling_path(deployed)
    start = _policy(deployed)
    starting = {agent_status(recorder, deployed, a)[0] for a in deployed.agents}
    starting_count = starting.pop() if len(starting) == 1 else 1
    redis_container = f"{deployed.group}-redis-localhost"
    controller = f"{deployed.group}-global-controller"
    passed = False
    deployed.api.put(path, json=POLICY)
    try:
        poll(
            lambda: _all_at(recorder, deployed, REPLICAS),
            timeout=SCALE_TIMEOUT,
            what=f"every agent at {REPLICAS} replicas",
        )
        runs = _replica_runs(recorder, deployed)
        routed = _routed(recorder, deployed)

        paused_at = int(time.time()) - 1
        request_id = submit(recorder, deployed.endpoint, deployed.query)
        docker(recorder, ["pause", redis_container])
        try:
            time.sleep(PAUSE_SECONDS)
        finally:
            docker(recorder, ["unpause", redis_container], check=False)

        status = finished(
            recorder,
            deployed.endpoint,
            request_id,
            timeout=REQUEST_TIMEOUT - PAUSE_SECONDS,
        )
        assert status["status"] == "done", status
        time.sleep(AFTER_PAUSE_SECONDS)

        assert _replica_runs(recorder, deployed) == runs, "a replica was replaced"
        assert _routed(recorder, deployed) == routed, "the routed replicas changed"
        logs = docker(recorder, ["logs", "--since", str(paused_at), controller]).output
        removals = [
            line for line in logs.splitlines() if any(r in line for r in REMOVED)
        ]
        assert not removals, "\n".join(removals)
        passed = True
    finally:
        _restore(recorder, deployed, start, starting_count, check=passed)


def _restore(recorder, deployed, start, count, *, check):
    """Pin every agent back to `count` replicas, wait for it, then put back the
    workflow's own policy, or none. With `check` off it is cleanup after a failure and
    raises nothing."""
    path = _scaling_path(deployed)
    pinned = {**POLICY, "min_replicas": count, "max_replicas": count}
    deployed.api.put(path, json=pinned, check=check)
    try:
        poll(
            lambda: _all_at(recorder, deployed, count),
            timeout=SCALE_TIMEOUT,
            what=f"every agent back at {count} replicas",
        )
    except AssertionError:
        if check:
            raise
    if start["status"] == "applied":
        deployed.api.put(path, json=start["policy"], check=check)
    else:
        deployed.api.delete(path, check=check)
