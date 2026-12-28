# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The dashboard's Stop workflow, sent as its Status page sends it: a stop of each of the
workflow's agents, with the workflow group's key, on Docker through the dashboard's web
port. The workflow then isn't running and takes no calls, while the other workflow of its
workflow group keeps its replicas and answers. It can be started again, or deleted."""

import pytest

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    Api,
    api_url,
    canyonos,
    dashboard_port,
    group_settings,
    poll,
    stop_workflow_group,
    workflow_group_id,
    workflow_group_redis,
    workflow_name,
)

STOP_TIMEOUT = 240
START_TIMEOUT = 120


@pytest.fixture
def folders(recorder, images, tmp_path):
    """The folders of two fresh starters deployed as one workflow group, cleaned up
    afterwards."""
    pair = [tmp_path / "alpha", tmp_path / "beta"]
    for folder in pair:
        folder.mkdir()
        canyonos(recorder, ["new-app"], cwd=folder)
    canyonos(
        recorder,
        ["deploy", "--target", recorder.target, *(folder.name for folder in pair)],
        cwd=tmp_path,
        timeout=DEPLOY_TIMEOUT,
    )
    yield pair
    stop_workflow_group(recorder, tmp_path, clean=True)


def _replicas(recorder, folder) -> set[str]:
    """The IDs of the replicas the workflow in `folder` has, draining ones too."""
    with workflow_group_redis(recorder, folder) as redis_client:
        names = [
            key.split(":", 1)[1] for key in redis_client.scan_iter("agent_instance:*")
        ]
    return {name for name in names if name.startswith(f"{workflow_name(folder)}.")}


def test_a_workflow_stops_alone_starts_again_and_can_be_deleted_once_stopped(
    recorder, folders
):
    alpha, beta = folders
    workflows = group_settings(alpha)["workflows"]
    alpha_id, beta_id = (workflows[workflow_name(f)]["workflow_id"] for f in folders)
    routes = f"/v1/workflow-groups/{workflow_group_id(alpha)}/workflows/{alpha_id}"
    api = Api(recorder, api_url(recorder), recorder.api_key)
    dashboard = api
    if recorder.target != "venv":
        web_url = f"http://127.0.0.1:{dashboard_port(recorder)}/api"
        dashboard = Api(recorder, web_url, recorder.api_key)

    def set_stopped(stopped):
        for agent in dashboard.get(f"{routes}/governance").json()["agents"]:
            path = f"{routes}/governance/agents/{agent['agent_id']}/stopped"
            dashboard.put(path, json={"stopped": stopped})

    def stop():
        set_stopped(True)
        endpoint = f"{routes}/monitoring/endpoint"
        poll(
            lambda: dashboard.get(endpoint, check=False).code == 404,
            timeout=STOP_TIMEOUT,
            interval=1,
            what="alpha stopped",
        )
        assert not _replicas(recorder, alpha)

    def answers(workflow_id):
        call = api.post(f"/{workflow_id}", json={"query": "hello"}, check=False)
        if call.code != 202:
            return False
        status = f"/status/{call.json()['request_id']}"
        return poll(
            lambda: api.get(status).json()["status"] == "done",
            timeout=START_TIMEOUT,
            interval=1,
            what=f"an answer from {workflow_id}",
        )

    assert answers(alpha_id)
    refused = dashboard.delete(f"{routes}/history", check=False)
    assert refused.json()["error"] == "workflows.running", refused.output
    kept = _replicas(recorder, beta)

    stop()
    assert not answers(alpha_id)
    assert answers(beta_id)
    assert _replicas(recorder, beta) == kept

    set_stopped(False)
    poll(
        lambda: answers(alpha_id),
        timeout=START_TIMEOUT,
        interval=2,
        what="alpha started again",
    )

    stop()
    dashboard.delete(f"{routes}/history")
    listed = {workflow["id"] for workflow in dashboard.get("/v1/workflows").json()}
    assert alpha_id not in listed and beta_id in listed, listed
    assert _replicas(recorder, beta) == kept
