# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A Docker restart, `canyonos stop --all` and `canyonos serve`. helloworld deploys
from two folders, `kept` and `gone`, one after the other, and each answers and sends
its traces to the CanyonOS API. Only each workflow's machine-metrics collector and Global
Controller and the stack's containers have a restart policy, the controller's only
for a crash, so stopping every container but the stack and the collectors, and
restarting the stack, stands in for a Docker restart: `canyonos serve` then lists
both workflows with their traces. With `gone`'s folder deleted, `canyonos stop --all`
removes both workflow groups and stops the stack, and `kept`'s next deploy gets
Redis 6379 and the CanyonOS API 8080 with no port warning. The cases are steps on one fleet:
once one fails, the rest are skipped."""

import re
import shutil
from dataclasses import dataclass
from pathlib import Path

import pytest

from ..harness import (
    Api,
    api_url,
    canyonos,
    stack_containers,
    session_api_key,
    deployed_endpoint,
    deployed_workflow_id,
    deployment_group,
    docker,
    greets,
    poll,
    record,
    workflow_group_containers,
    workflow_dir,
    redis_port,
    stage,
    traces,
)
from ..workflows import load_workflow

pytestmark = pytest.mark.steps

COPIES = ("kept", "gone")
STACK_GROUP = "canyonos-stack"
DEPLOY_TIMEOUT = 1800
TRACE_TIMEOUT = 60


@dataclass
class Fleet:
    """Each copy's folder, the folder above both, and each copy's Docker group and
    CanyonOS API id once it is deployed."""

    dirs: dict[str, Path]
    parent: Path
    groups: dict[str, str]
    ids: dict[str, str]


def _stop_all_and_clean(recorder, dirs: dict[str, Path], parent: Path) -> None:
    """`canyonos stop --all`, then `canyonos clean` each copy's workflow group, whose
    record `stop --all` keeps."""
    canyonos(recorder, ["stop", "--all"], cwd=parent, check=False)
    for directory in dirs.values():
        found = record(directory, missing_ok=True)
        if found is not None:
            canyonos(recorder, ["clean", found.name], cwd=parent, check=False)


@pytest.fixture(scope="module")
def fleet(request, recorder, images, tmp_path_factory) -> Fleet:
    """helloworld staged under `kept/` and `gone/`, after `canyonos serve`, as for the
    `deployed` fixture: the CanyonOS API reads the hash of the session's API key
    only when it starts, and a deploy leaves a running stack as it is. Every workflow group on the
    machine is stopped afterwards, the copies' records removed and the stack removed,
    whether the steps passed or not."""
    parent = tmp_path_factory.mktemp("restart")
    dirs = {}
    # Finalizers run last-added first, so this runs after `stop --all`.
    request.addfinalizer(
        lambda: docker(
            recorder,
            ["compose", "-p", STACK_GROUP, "down", "--remove-orphans"],
            check=False,
        )
    )
    request.addfinalizer(lambda: _stop_all_and_clean(recorder, dirs, parent))
    canyonos(recorder, ["serve"], cwd=parent, timeout=600)
    for copy in COPIES:
        (parent / copy).mkdir()
        dirs[copy] = stage(recorder, load_workflow("helloworld"), parent / copy, {})
    return Fleet(dirs=dirs, parent=parent, groups={}, ids={})


def _deploy(recorder, directory: Path):
    return canyonos(
        recorder,
        ["deploy", str(workflow_dir(directory))],
        cwd=directory,
        timeout=DEPLOY_TIMEOUT,
    )


def test_two_workflow_groups_deploy_one_after_the_other_and_answer(recorder, fleet):
    for copy in COPIES:
        _deploy(recorder, fleet.dirs[copy])
        fleet.groups[copy] = deployment_group(recorder, fleet.dirs[copy])
        greets(recorder, fleet.dirs[copy], copy)
    api = Api(recorder, api_url(recorder), session_api_key(recorder))
    for copy in COPIES:
        workflow_id = deployed_workflow_id(api, fleet.dirs[copy])
        fleet.ids[copy] = workflow_id
        poll(
            lambda: traces(api, fleet.dirs[copy], workflow_id),
            timeout=TRACE_TIMEOUT,
            interval=2,
            what=f"{copy}'s traces on the CanyonOS API",
        )


def test_after_docker_stops_everything_serve_lists_both_with_their_history(
    recorder, fleet
):
    containers = [
        *(
            name
            for group in fleet.groups.values()
            for name in workflow_group_containers(recorder, group)
        ),
        *stack_containers(recorder),
    ]
    inspected = docker(
        recorder,
        ["inspect", "-f", "{{.Name}} {{.HostConfig.RestartPolicy.Name}}", *containers],
    ).output
    policies = dict(line.lstrip("/").split(" ") for line in inspected.splitlines())
    collectors = {f"{group}-metrics-localhost" for group in fleet.groups.values()}
    redis = {f"{group}-redis-localhost" for group in fleet.groups.values()}
    controllers = {f"{group}-global-controller" for group in fleet.groups.values()}
    stack = set(stack_containers(recorder))
    restarted = {name: policy for name, policy in policies.items() if policy != "no"}
    expected = {
        **dict.fromkeys(collectors | redis | stack, "unless-stopped"),
        **dict.fromkeys(controllers, "on-failure"),
    }
    assert restarted == expected, policies
    # What Docker would not start again; Redis, with its data volume, comes back.
    docker(recorder, ["stop", *(set(containers) - collectors - redis - stack)])
    docker(recorder, ["restart", *stack])

    canyonos(recorder, ["serve"], cwd=fleet.dirs["kept"])

    api = Api(recorder, api_url(recorder), session_api_key(recorder))
    listed = {workflow["id"] for workflow in api.get("/v1/workflows").json()}
    assert set(fleet.ids.values()) <= listed, listed
    for copy in COPIES:
        assert traces(api, fleet.dirs[copy], fleet.ids[copy]), (
            f"{copy}'s traces are gone"
        )


def test_stop_all_tears_down_a_workflow_group_whose_folder_is_gone(recorder, fleet):
    shutil.rmtree(fleet.dirs["gone"])

    canyonos(recorder, ["stop", "--all"], cwd=fleet.parent)

    for group in fleet.groups.values():
        left = workflow_group_containers(recorder, group, every=True)
        assert not left, left
    assert not stack_containers(recorder), stack_containers(recorder)


def test_the_next_deploy_gets_the_default_ports(recorder, fleet):
    kept = fleet.dirs["kept"]

    call = _deploy(recorder, kept)

    taken = re.findall(r"[^.]*is taken[^.]*", " ".join(call.output.split()))
    assert not taken, taken
    assert redis_port(recorder, kept) == 6379
    assert deployed_endpoint(recorder, kept).url == "http://127.0.0.1:8080"
