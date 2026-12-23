# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A workflow group stays finishing (RUNTIME_CONTRACT.md) when its Global Controller
restarts: the new process applies the deploy the old one applied, which ends nothing.
helloworld deploys, finishing starts through the CanyonOS API, the Global Controller's
container restarts at once, and once its new process has started the workflow group
still refuses new calls. Ending finishing through the API takes them again."""

from dataclasses import dataclass
from pathlib import Path

import pytest

from canyonos_core.deploy_progress import WORKFLOW_UP

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    Endpoint,
    canyonos,
    deployed_endpoint,
    deployment_group,
    docker,
    http,
    poll,
    stage,
    stop_workflow_group,
    workflow_dir,
)
from ..workflows import load_workflow

pytestmark = pytest.mark.steps

START_TIMEOUT = 300


@dataclass
class FinishingDeploy:
    """helloworld's workflow group folder, its first route and its Global Controller's
    container."""

    directory: Path
    endpoint: Endpoint
    controller: str


@pytest.fixture(scope="module")
def finishing_deploy(recorder, images, tmp_path_factory):
    directory = stage(
        recorder, load_workflow("helloworld"), tmp_path_factory.mktemp("finishing"), {}
    )
    try:
        canyonos(
            recorder,
            ["deploy", str(workflow_dir(directory))],
            cwd=directory,
            timeout=DEPLOY_TIMEOUT,
        )
        yield FinishingDeploy(
            directory=directory,
            endpoint=deployed_endpoint(recorder, directory),
            controller=f"{deployment_group(recorder, directory)}-global-controller",
        )
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
        assert stop is None or stop.code == 0, stop.output[-2000:]


def _finishing_url(endpoint: Endpoint) -> str:
    return f"{endpoint.url}/v1/workflow-groups/{endpoint.workflow_group_id}/finishing"


def _set_finishing(recorder, endpoint: Endpoint, finishing: bool):
    call = http(
        recorder,
        "PUT",
        _finishing_url(endpoint),
        json={"finishing": finishing},
        headers=endpoint.headers,
    )
    assert call.json()["finishing"] is finishing, call.output


def _finishing(recorder, endpoint: Endpoint) -> bool:
    return http(
        recorder, "GET", _finishing_url(endpoint), headers=endpoint.headers
    ).json()["finishing"]


def _call(recorder, endpoint: Endpoint):
    return http(
        recorder,
        "POST",
        f"{endpoint.url}/{endpoint.route}",
        json={endpoint.argument: "World"},
        headers=endpoint.headers,
        check=False,
    )


def _starts(recorder, controller: str) -> int:
    """How many times the Global Controller in `controller` logged that it started."""
    started = WORKFLOW_UP.partition("%")[0]
    return docker(recorder, ["logs", controller]).output.count(started)


def test_finishing_refuses_new_calls(recorder, finishing_deploy):
    endpoint = finishing_deploy.endpoint

    _set_finishing(recorder, endpoint, True)

    call = _call(recorder, endpoint)
    assert call.code == 409, call.output
    assert call.json()["error_name"] == "requests.finishing", call.output


def test_a_restarted_global_controller_keeps_finishing(recorder, finishing_deploy):
    endpoint, controller = finishing_deploy.endpoint, finishing_deploy.controller
    starts = _starts(recorder, controller)

    docker(recorder, ["restart", "-s", "KILL", controller])
    poll(
        lambda: _starts(recorder, controller) > starts,
        timeout=START_TIMEOUT,
        interval=2,
        what="the restarted Global Controller to start",
    )

    assert _finishing(recorder, endpoint) is True
    call = _call(recorder, endpoint)
    assert call.code == 409, call.output
    assert call.json()["error_name"] == "requests.finishing", call.output


def test_ending_finishing_takes_new_calls_again(recorder, finishing_deploy):
    endpoint = finishing_deploy.endpoint

    _set_finishing(recorder, endpoint, False)

    call = _call(recorder, endpoint)
    assert call.code == 202, call.output
