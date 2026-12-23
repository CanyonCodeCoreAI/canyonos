# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Two `canyonos new-app` workflows deployed as one workflow group from the folder that
holds them, each answer at their own route, `canyonos query --body` with no `--route` and no
terminal names both routes instead of waiting on a menu, `canyonos sync` of one leaves
the other in the workflow group, and a redeploy of one of them into the workflow group,
by `--workflow-group`, reuses the Global Controller, replaces that workflow and keeps
the other. Each workflow's `config/` is copied into the workflow group's record on its
first deploy, so that redeploy works with its own `config/` deleted from its folder.
A folder deployed into a workflow group that lacks it, or with `--add` one it has, is
added, restarting none of its containers; swapping one with new code replaces only
its replicas, one at a time with an extra one, so each agent keeps its replicas up,
new code that never comes up leaves the old replicas serving, and removing one stops
only its replicas; a folder it has twice asks which to replace or sync. Two folders
of the same name are two workflows, each with its own workflow_id, kept across
redeploys, and a redeploy of the same folders from another folder finds the same
workflow group by their paths."""

import shutil
import time
from collections import Counter

import pytest
import yaml

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    canyonos,
    cli_value,
    deployment_group,
    docker,
    group_settings,
    poll,
    record,
    stop_workflow_group,
    workflow_config_dir,
    workflow_group_redis,
    workflow_name,
)

WORKFLOWS = ("alpha", "beta")
TEST_TIMEOUT = 300
# Longer than a refusal takes: a menu waiting on a key no one can type runs out.
CURL_TIMEOUT = 60
# How long the replicas of a swapped workflow take to be replaced, one at a time.
SWAP_TIMEOUT = 240
# Two replicas per agent of beta, so replacing them all at once would show.
REPLICAS = 2
SCALING = {
    "scaling": {
        "min_replicas": REPLICAS,
        "max_replicas": REPLICAS,
        "metric": "queue_length_total",
        "scale_up_above": 10,
        "scale_down_below": 1,
    }
}
# The reconciler's: a replica whose heartbeat is older is not up.
STALE_AFTER = 15
# Long enough for new code that crashes to be started, and fail, more than once.
BROKEN_WATCH = 60


@pytest.fixture
def deployment(recorder, images, tmp_path):
    """The folder that holds two fresh starters, which the workflow group is deployed
    from; whatever it deploys is stopped afterwards."""
    for name in WORKFLOWS:
        (tmp_path / name).mkdir()
        canyonos(recorder, ["new-app"], cwd=tmp_path / name)
    yield tmp_path
    stop_workflow_group(recorder, tmp_path, clean=True)


def _workflow_ids(folders):
    """The workflow_id the workflow group gave each of `folders`, sorted."""
    workflows = group_settings(folders[0])["workflows"]
    return sorted(workflows[workflow_name(folder)]["workflow_id"] for folder in folders)


def _answered_routes(recorder, folder):
    """The route paths `canyonos query` got an answer from."""
    call = canyonos(
        recorder, ["query", "--json"], cwd=folder, timeout=TEST_TIMEOUT, check=False
    )
    assert call.code == 0, call.output
    return sorted(r["url"].split("/", 3)[3] for r in call.json()["results"])


def _assert_a_body_needs_a_route(recorder, folder, workflows):
    """`canyonos query --body` without `--route` fails at once, naming the route of
    each of `workflows` to pick."""
    call = canyonos(
        recorder,
        ["query", "--body", '{"query": "hello"}'],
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
    canyonos(
        recorder,
        ["deploy", "--target", "docker", *WORKFLOWS],
        cwd=deployment,
        timeout=DEPLOY_TIMEOUT,
    )
    group = record(deployment)
    assert not (deployment / "workflow_group.yaml").exists()
    alpha_config, beta_config = (
        workflow_config_dir(deployment / name) for name in WORKFLOWS
    )
    for kept in (alpha_config, beta_config):
        assert (kept / "workflow_config.yaml").is_file(), kept
    routes = _workflow_ids([deployment / name for name in WORKFLOWS])
    assert _answered_routes(recorder, deployment) == routes
    _assert_a_body_needs_a_route(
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


def _replica_counts(redis_client, workflow):
    """For each agent of `workflow`: how many replicas are up, as the reconciler counts
    them (started, not draining, healthy with a fresh heartbeat), and how many are live."""
    up, live = Counter(), Counter()
    for key in redis_client.scan_iter("agent_instance:*"):
        replica = redis_client.hgetall(key)
        agent = replica.get("agent_name", "")
        started = replica.get("address") and "draining_at" not in replica
        if not started or not agent.startswith(f"{workflow}."):
            continue
        live[agent] += 1
        address = replica["address"]
        observed = redis_client.hget(f"controller:{address}:metrics", "observed_at")
        if (
            redis_client.get(f"controller:{address}:status") == "healthy"
            and time.time() - float(observed or 0) <= STALE_AFTER
        ):
            up[agent] += 1
    return up, live


def _keep_up(redis_client, workflow, agents, until, timeout):
    """Poll twice a second until `until()`, failing if one of `agents` of `workflow` has
    fewer than REPLICAS replicas up meanwhile; return the most live any of them had."""
    most = 0
    deadline = time.monotonic() + timeout
    while not until():
        up, live = _replica_counts(redis_client, workflow)
        low = {agent: up[agent] for agent in agents if up[agent] < REPLICAS}
        assert not low, f"fewer than {REPLICAS} replicas up: {low}"
        most = max(most, *(live[agent] for agent in agents))
        assert time.monotonic() < deadline, f"{until} still false after {timeout}s"
        time.sleep(0.5)
    return most


def test_adding_a_workflow_restarts_none_of_the_others(recorder, deployment):
    canyonos(
        recorder,
        ["deploy", "--target", "docker", "alpha"],
        cwd=deployment,
        timeout=DEPLOY_TIMEOUT,
    )
    group = record(deployment)
    before = _containers(recorder, deployment / "alpha")

    (deployment / "beta" / "config" / "scaling.yaml").write_text(
        yaml.safe_dump(SCALING)
    )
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

    # Swapping beta with new code replaces only beta's replicas, one at a time with an
    # extra one, so each of its agents keeps its replicas up.
    before = after
    beta = workflow_name(deployment / "beta")
    redis_client = workflow_group_redis(recorder, deployment / "alpha")

    def all_up():
        up, live = _replica_counts(redis_client, beta)
        return live and all(up[agent] >= REPLICAS for agent in live)

    poll(
        all_up, timeout=SWAP_TIMEOUT, what=f"{REPLICAS} replicas of every beta agent up"
    )
    agents = set(_replica_counts(redis_client, beta)[1])
    agent = deployment / "beta" / "agents" / "my_agent.py"
    agent.write_text(agent.read_text() + "\n# changed\n")
    canyonos(
        recorder,
        ["deploy", "beta", "--workflow-group", group.name],
        cwd=deployment,
        timeout=DEPLOY_TIMEOUT,
    )
    in_beta = beta.replace(".", "-")
    beta_before = {name for name in before if in_beta in name}

    def all_replaced():
        after = _containers(recorder, deployment / "alpha")
        replaced = {name for name in before if after.get(name) != before[name]}
        assert replaced <= beta_before, replaced
        return replaced == beta_before

    most = _keep_up(redis_client, beta, agents, all_replaced, SWAP_TIMEOUT)
    assert most > REPLICAS, "no extra replica ran while beta's were replaced"

    # New code that never comes up leaves the old replicas serving; putting the code
    # back keeps them and removes the broken ones.
    def beta_containers():
        listed = _containers(recorder, deployment / "alpha")
        return {name: id for name, id in listed.items() if in_beta in name}

    serving = beta_containers()
    # Each agent runs from its own file, so every one is broken.
    files = [agent, agent.with_name("workflow.py")]
    working = {path: path.read_text() for path in files}
    for path in files:
        path.write_text('raise RuntimeError("broken on purpose")\n' + working[path])
    canyonos(
        recorder,
        ["deploy", "beta", "--workflow-group", group.name],
        cwd=deployment,
        timeout=DEPLOY_TIMEOUT,
    )
    watched = time.monotonic() + BROKEN_WATCH
    _keep_up(
        redis_client,
        beta,
        agents,
        lambda: time.monotonic() > watched,
        BROKEN_WATCH + SWAP_TIMEOUT,
    )
    still = beta_containers()
    assert {name: still.get(name) for name in serving} == serving, still
    for path, text in working.items():
        path.write_text(text)
    canyonos(
        recorder,
        ["deploy", "beta", "--workflow-group", group.name],
        cwd=deployment,
        timeout=DEPLOY_TIMEOUT,
    )
    _keep_up(
        redis_client, beta, agents, lambda: beta_containers() == serving, SWAP_TIMEOUT
    )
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

    # Cleaning beta, by the start of its ID, removes only its replicas and images.
    before = _containers(recorder, deployment / "alpha")
    beta_id = next(e["workflow_id"] for e in workflows if e["path"].endswith("beta"))
    canyonos(
        recorder,
        ["clean", group.name, "--workflow", beta_id[:8]],
        cwd=deployment,
        timeout=DEPLOY_TIMEOUT,
    )
    listed = docker(recorder, ["images", "--format", "{{.Repository}}"]).output
    images = [i for i in listed.split() if i.startswith(f"canyonos-{group.name}-")]
    assert images and not [image for image in images if beta in image], images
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
            canyonos(
                recorder,
                ["deploy", "--target", "docker", *paths],
                cwd=cwd,
                timeout=DEPLOY_TIMEOUT,
            )
            group = group or record(tmp_path)
            assert record(tmp_path) == group
            routes = _workflow_ids(folders)
            assert len(set(routes)) == 2, routes
            assert _answered_routes(recorder, tmp_path) == routes
            # A redeploy keeps each folder's workflow_id.
            first = first or routes
            assert routes == first
    finally:
        stop_workflow_group(recorder, tmp_path, clean=True)
