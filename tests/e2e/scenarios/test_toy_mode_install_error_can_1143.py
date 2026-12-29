# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A `deploy_mode: toy` deploy whose packages fail to install, which a toy replica does
from its start script rather than in an image build, names the install's own error in
its Root Cause, as a distributed deploy does: a package that needs a protobuf CanyonOS
does not install, and a requirement uv finds no solution for."""

import pytest

from ..conftest import DEPLOY_TIMEOUT
from ..harness import canyonos, stop_workflow_group, workflow_dir

ROOT_CAUSE = "✗ Root Cause: "
GENERIC = "failed to become healthy"


@pytest.fixture
def toy_starter(recorder, images, tmp_path):
    """A fresh `canyonos new-app` workflow in a workflow group folder whose
    workflow_group.yaml sets `deploy_mode: toy`; stopped afterwards."""
    directory = tmp_path / "starter"
    workflow_dir(directory).mkdir(parents=True)
    canyonos(recorder, ["new-app"], cwd=workflow_dir(directory))
    (directory / "workflow_group.yaml").write_text(
        f"deploy_mode: toy\ntarget: {recorder.target}\n"
    )
    yield directory
    stop_workflow_group(recorder, directory, clean=True)


def _require(directory, requirement):
    config = workflow_dir(directory) / "config" / "workflow_config.yaml"
    text = config.read_text()
    entrypoint = "    entrypoint: agents/my_agent.py\n"
    assert entrypoint in text, text
    config.write_text(
        text.replace(entrypoint, f"{entrypoint}    requirements: [{requirement}]\n")
    )


def _failed_deploy(recorder, directory):
    call = canyonos(
        recorder,
        ["deploy", str(workflow_dir(directory))],
        cwd=directory,
        timeout=DEPLOY_TIMEOUT,
        check=False,
    )
    assert call.code != 0, call.output
    causes = [
        line.split(ROOT_CAUSE, 1)[1]
        for line in call.output.splitlines()
        if ROOT_CAUSE in line
    ]
    assert causes, call.output
    return call, causes


def test_toy_install_needing_another_protobuf_names_it(recorder, toy_starter):
    """grpcio-status 1.71 needs a protobuf below the floor CanyonOS forces; the toy
    replica's install fails on it, and the Root Cause says so."""
    _require(toy_starter, "grpcio-status==1.71.0")
    call, causes = _failed_deploy(recorder, toy_starter)
    expected = (
        "error: grpcio-status needs protobuf>=5.26.1,<6.0.dev0, "
        "but CanyonOS installs protobuf>=6.31.1,<7."
    )
    assert any(expected in cause for cause in causes), (causes, call.output[-4000:])
    assert not any(GENERIC in cause for cause in causes), causes


def test_toy_install_with_no_solution_names_uv_error(recorder, toy_starter):
    """A requirement no published version satisfies: uv's `error: No solution found`
    line becomes the Root Cause, not the generic readiness failure."""
    _require(toy_starter, "requests==0.0.1")
    call, causes = _failed_deploy(recorder, toy_starter)
    assert any("No solution found" in cause for cause in causes), (
        causes,
        call.output[-4000:],
    )
    assert not any(GENERIC in cause for cause in causes), causes
