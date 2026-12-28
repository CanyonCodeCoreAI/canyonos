# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The dashboard's Stop on one of two workflows deployed as one workflow group, asked for
with the workflow group's key: only that workflow stops running and answering, and can
then be deleted, while the other keeps its replicas, its endpoint and its answers."""

import json
from pathlib import Path

import pytest

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    Api,
    Endpoint,
    api_url,
    canyonos,
    controller_headers,
    http,
    poll,
    result_of,
    stop_workflow_group,
    workflow_group_id,
    workflow_group_redis,
    workflow_name,
)

STOPPED, KEPT = "alpha", "beta"
OPENAPI = Path(__file__).parents[3] / "packages/api/openapi.json"
STOP_TIMEOUT = 300
ANSWER_TIMEOUT = 120
REPLICAS_GONE_TIMEOUT = 240
NOT_RUNNING_TIMEOUT = 30


@pytest.fixture
def group(recorder, images, tmp_path):
    """The folder that holds two fresh starters, deployed as one workflow group."""
    for name in (STOPPED, KEPT):
        (tmp_path / name).mkdir()
        canyonos(recorder, ["new-app"], cwd=tmp_path / name)
    try:
        canyonos(
            recorder,
            ["deploy", "--target", recorder.target, STOPPED, KEPT],
            cwd=tmp_path,
            timeout=DEPLOY_TIMEOUT,
        )
        yield tmp_path
    finally:
        stop_workflow_group(recorder, tmp_path, clean=True)


def _endpoints(recorder, group) -> dict[str, Endpoint]:
    """Each running workflow's endpoint, by the workflow's name."""
    group_id = workflow_group_id(group)
    status = http(
        recorder,
        "GET",
        f"{api_url(recorder)}/v1/workflow-groups/{group_id}",
        headers=controller_headers(recorder, group),
    ).json()
    return {
        route["workflow"]: Endpoint(
            url=api_url(recorder),
            workflow_group_id=group_id,
            route=route["workflow_id"],
            agent=f"{route['workflow']}.{route['agent']}",
            argument=route["arguments"][0],
            api_key=recorder.api_key,
            arguments=tuple(route["arguments"]),
        )
        for route in (status.get("endpoint") or {"routes": []})["routes"]
    }


def _stop(recorder, api, group_path, endpoint) -> None:
    """Asks the API to stop one workflow as the dashboard does: through its `/stop` route,
    or without one by stopping each agent the workflow has."""
    workflow_path = f"{group_path}/{endpoint.route}"
    paths = json.loads(OPENAPI.read_text())["paths"]
    if any("{workflow_id}" in path and path.endswith("/stop") for path in paths):
        calls = [("POST", f"{workflow_path}/stop", None)]
    else:
        agents = api.get(f"{workflow_path}/governance").json()["agents"]
        assert agents, "the workflow lists no agents to stop"
        calls = [
            (
                "PUT",
                f"{workflow_path}/governance/agents/{agent['agent_id']}/stopped",
                {"stopped": True},
            )
            for agent in agents
        ]
    for method, path, body in calls:
        stop = http(
            recorder,
            method,
            api_url(recorder) + path,
            json=body,
            headers=endpoint.headers,
            timeout=STOP_TIMEOUT,
            check=False,
        )
        assert stop.code in (200, 202, 204), f"Stop was refused: {stop.output}"


def _replicas(redis_client, workflow) -> set[str]:
    """The Redis key of each replica of `workflow`, named by the replica's ID."""
    return {
        key
        for key in redis_client.scan_iter("agent_instance:*")
        if (redis_client.hget(key, "agent_name") or "").startswith(f"{workflow}.")
    }


def test_stopping_one_workflow_leaves_the_others_of_its_group_running(recorder, group):
    stopped, kept = (workflow_name(group / name) for name in (STOPPED, KEPT))
    endpoints = _endpoints(recorder, group)
    assert set(endpoints) == {stopped, kept}
    for endpoint in endpoints.values():
        result_of(recorder, endpoint, "hello", timeout=ANSWER_TIMEOUT)
    redis_client = workflow_group_redis(recorder, group)
    kept_replicas = _replicas(redis_client, kept)
    assert kept_replicas and _replicas(redis_client, stopped)

    api = Api(recorder, api_url(recorder), recorder.api_key)
    group_path = f"/v1/workflow-groups/{workflow_group_id(group)}/workflows"
    _stop(recorder, api, group_path, endpoints[stopped])

    def endpoint_read(name):
        path = f"{group_path}/{endpoints[name].route}/monitoring/endpoint"
        return api.get(path, check=False)

    still_up = endpoint_read(kept)
    assert still_up.code == 200, f"{kept} stopped too: {still_up.output}"
    result_of(recorder, endpoints[kept], "hello", timeout=ANSWER_TIMEOUT)

    poll(
        lambda: not _replicas(redis_client, stopped),
        timeout=REPLICAS_GONE_TIMEOUT,
        what=f"the replicas of {stopped} to stop",
    )
    not_running = poll(
        lambda: (read := endpoint_read(stopped)).code == 404 and read,
        timeout=NOT_RUNNING_TIMEOUT,
        what=f"{stopped} to read as not running",
    )
    assert not_running.json()["error"] == "registry.workflow_not_running"
    refused = http(
        recorder,
        "POST",
        f"{endpoints[stopped].url}/{endpoints[stopped].route}",
        json={endpoints[stopped].argument: "hello"},
        headers=endpoints[stopped].headers,
        check=False,
    )
    assert refused.code >= 400, f"{stopped} still takes requests: {refused.output}"

    api.delete(f"{group_path}/{endpoints[stopped].route}/history")
    listed = {workflow["id"] for workflow in api.get("/v1/workflows").json()}
    assert endpoints[stopped].route not in listed
    assert endpoints[kept].route in listed

    assert endpoint_read(kept).json()["endpoint"]
    result_of(recorder, endpoints[kept], "hello", timeout=ANSWER_TIMEOUT)
    assert _replicas(redis_client, kept) == kept_replicas, f"{kept} was restarted"
