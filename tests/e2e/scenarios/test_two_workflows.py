# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Two `canyonos new-app` workflows deployed as one workflow group from the folder that
holds them, each answer at their own route, `canyonos curl` with no `--route` and no
terminal names both routes instead of waiting on a menu, `canyonos sync` of one leaves
the other in the workflow group, and a redeploy of one of them into the workflow group,
by `--workflow-group`, reuses the Global Controller, replaces that workflow and keeps
the other. Each workflow's `config/` is copied into the workflow group's record on its
first deploy, so that redeploy works with its own `config/` deleted from its folder.
A folder deployed into a workflow group that lacks it, or with `--add` one it has, is
added, restarting none of its containers; swapping one with new code replaces only
its replicas, and removing one stops only its replicas; a folder it has twice asks
which to replace or sync. Two folders of the same name are two workflows, each with
its own workflow_id, kept across redeploys, and a redeploy of the same folders from
another folder finds the same workflow group by their paths."""

import shutil
import time

import pytest

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    canyonos,
    cli_value,
    deployment_group,
    docker,
    group_settings,
    record,
    stop_workflow_group,
    workflow_config_dir,
    workflow_name,
)

WORKFLOWS = ("alpha", "beta")
TEST_TIMEOUT = 300
# Longer than a refusal takes: a menu waiting on a key no one can type runs out.
CURL_TIMEOUT = 60
# How long the replicas of a swapped workflow take to be replaced.
SWAP_TIMEOUT = 120


@pytest.fixture
def deployment(recorder, images, tmp_path):
    """The folder that holds two fresh starters, which the workflow group is deployed
    from; whatever it deploys is stopped afterwards."""
    for name in WORKFLOWS:
        (tmp_path / name).mkdir()
        canyonos(recorder, ["new-app"], cwd=tmp_path / name)
    yield tmp_path
    stop_workflow_group(recorder, tmp_path)


def _workflow_ids(folders):
    """The workflow_id the workflow group gave each of `folders`, sorted."""
    workflows = group_settings(folders[0])["workflows"]
    return sorted(workflows[workflow_name(folder)]["workflow_id"] for folder in folders)


def _answered_routes(recorder, folder):
    """The route paths `canyonos test` got an answer from."""
    call = canyonos(
        recorder, ["test", "--json"], cwd=folder, timeout=TEST_TIMEOUT, check=False
    )
    assert call.code == 0, call.output
    return sorted(r["url"].split("/", 3)[3] for r in call.json()["results"])


def _assert_curl_asks_for_a_route(recorder, folder, workflows):
    """`canyonos curl` without `--route` and with no terminal fails at once, naming
    the route of each of `workflows` to pick, instead of opening a menu."""
    call = canyonos(
        recorder,
        ["curl", '{"query": "hello"}'],
        cwd=folder,
        timeout=CURL_TIMEOUT,
        check=False,
    )
    assert call.code == 1, call.output
    assert "pick one with --route" in call.output, call.output
    for workflow in workflows:
        assert f"{workflow}/" in call.output, call.output


def _holds(recorder, controller, workflow):
    """Whether the Global Controller `controller` holds the workflow `workflow`."""
    held = docker(
        recorder,
        [
            "exec",
            controller,
            "test",
            "-f",
            f"/workspace/{workflow}/config/workflow_config.yaml",
        ],
        check=False,
    )
    return held.code == 0


def test_two_workflows_share_a_workflow_group_and_sync_one(recorder, deployment):
    canyonos(recorder, ["deploy", *WORKFLOWS], cwd=deployment, timeout=DEPLOY_TIMEOUT)
    group = record(deployment)
    assert not (deployment / "workflow_group.yaml").exists()
    alpha_config, beta_config = (
        workflow_config_dir(deployment / name) for name in WORKFLOWS
    )
    for kept in (alpha_config, beta_config):
        assert (kept / "workflow_config.yaml").is_file(), kept
    routes = _workflow_ids([deployment / name for name in WORKFLOWS])
    assert _answered_routes(recorder, deployment) == routes
    _assert_curl_asks_for_a_route(
        recorder, deployment, [workflow_name(deployment / name) for name in WORKFLOWS]
    )

    canyonos(recorder, ["sync", "../alpha"], cwd=deployment / "beta")

    controller = cli_value(
        recorder,
        deployment,
        "gc_container_name()",
        "from canyonos.deployment import gc_container_name",
    )
    beta = workflow_name(deployment / "beta")
    assert _holds(recorder, controller, beta), "syncing alpha removed beta"
    assert _answered_routes(recorder, deployment) == routes

    # The record's copy is what the redeploy uploads, so the folder's can go.
    shutil.rmtree(deployment / "alpha" / "config")
    redeploy = canyonos(
        recorder,
        ["deploy", "--workflow-group", group.name, "alpha"],
        cwd=deployment,
        timeout=DEPLOY_TIMEOUT,
    )
    assert "Global Controller already running" in redeploy.output, redeploy.output
    assert "this replaces its workflow" in redeploy.output, redeploy.output
    assert record(deployment) == group
    assert _holds(recorder, controller, beta), "redeploying alpha dropped beta"
    assert (alpha_config / "workflow_config.yaml").is_file(), alpha_config
    assert _answered_routes(recorder, deployment) == routes


def _containers(recorder, folder):
    """The ID of each container the workflow group of `folder` runs, by its name."""
    listed = docker(
        recorder,
        [
            "ps",
            "--filter",
            f"label=com.docker.compose.project={deployment_group(recorder, folder)}",
            "--format",
            "{{.Names}} {{.ID}}",
        ],
    )
    return dict(line.split() for line in listed.output.splitlines() if line.strip())


def test_adding_a_workflow_restarts_none_of_the_others(recorder, deployment):
    canyonos(recorder, ["deploy", "alpha"], cwd=deployment, timeout=DEPLOY_TIMEOUT)
    group = record(deployment)
    before = _containers(recorder, deployment / "alpha")

    canyonos(
        recorder,
        ["deploy", "beta", "--workflow-group", group.name],
        cwd=deployment,
        timeout=DEPLOY_TIMEOUT,
    )

    canyonos(
        recorder,
        ["deploy", "alpha", "--workflow-group", group.name, "--add"],
        cwd=deployment,
        timeout=DEPLOY_TIMEOUT,
    )

    assert record(deployment) == group
    workflows = group_settings(deployment / "alpha")["workflows"].values()
    assert sorted(entry["path"] for entry in workflows) == [
        str(deployment / name) for name in ("alpha", "alpha", "beta")
    ]
    routes = sorted(entry["workflow_id"] for entry in workflows)
    assert _answered_routes(recorder, deployment) == routes
    # alpha's replicas and the Global Controller are the same containers.
    after = _containers(recorder, deployment / "alpha")
    assert {name: after.get(name) for name in before} == before

    # Swapping beta with new code replaces only beta's replicas.
    before = after
    agent = deployment / "beta" / "agents" / "my_agent.py"
    agent.write_text(agent.read_text() + "\n# changed\n")
    canyonos(
        recorder,
        ["deploy", "beta", "--workflow-group", group.name],
        cwd=deployment,
        timeout=DEPLOY_TIMEOUT,
    )
    beta = workflow_name(deployment / "beta").replace(".", "-")
    deadline = time.monotonic() + SWAP_TIMEOUT
    while True:
        after = _containers(recorder, deployment / "alpha")
        replaced = {name for name in before if after.get(name) != before[name]}
        if replaced and all(beta in name for name in replaced):
            break
        assert time.monotonic() < deadline, (beta, replaced)
        time.sleep(2)
    assert _answered_routes(recorder, deployment) == routes

    ambiguous = canyonos(
        recorder,
        ["deploy", "alpha", "--workflow-group", group.name],
        cwd=deployment,
        check=False,
    )
    assert ambiguous.code != 0, ambiguous.output
    assert "has 2 workflows in" in ambiguous.output, ambiguous.output
    unsynced = canyonos(recorder, ["sync", "."], cwd=deployment / "alpha", check=False)
    assert unsynced.code != 0, unsynced.output
    assert "pick the one to sync" in unsynced.output, unsynced.output

    # Removing beta, by the start of its ID, stops only its replicas.
    before = _containers(recorder, deployment / "alpha")
    beta_id = next(e["workflow_id"] for e in workflows if e["path"].endswith("beta"))
    canyonos(
        recorder,
        ["remove", beta_id[:8], "--workflow-group", group.name],
        cwd=deployment,
        timeout=DEPLOY_TIMEOUT,
    )
    deadline = time.monotonic() + SWAP_TIMEOUT
    while any(beta in name for name in _containers(recorder, deployment / "alpha")):
        assert time.monotonic() < deadline, beta
        time.sleep(2)
    after = _containers(recorder, deployment / "alpha")
    assert after == {name: id for name, id in before.items() if beta not in name}
    routes.remove(beta_id)
    assert _answered_routes(recorder, deployment) == routes


def test_two_folders_of_the_same_name_are_two_workflows(recorder, images, tmp_path):
    folders = [tmp_path / "testing" / "app", tmp_path / "production" / "app"]
    for folder in folders:
        folder.mkdir(parents=True)
        canyonos(recorder, ["new-app"], cwd=folder)
    # The second deploy runs from another folder, with the same folders.
    deploys = [
        (tmp_path, ["testing/app", "production/app"]),
        (tmp_path / "testing", ["app", "../production/app"]),
    ]
    first = group = None
    try:
        for cwd, paths in deploys:
            canyonos(recorder, ["deploy", *paths], cwd=cwd, timeout=DEPLOY_TIMEOUT)
            group = group or record(tmp_path)
            assert record(tmp_path) == group
            routes = _workflow_ids(folders)
            assert len(set(routes)) == 2, routes
            assert _answered_routes(recorder, tmp_path) == routes
            # A redeploy keeps each folder's workflow_id.
            first = first or routes
            assert routes == first
    finally:
        stop_workflow_group(recorder, tmp_path)
