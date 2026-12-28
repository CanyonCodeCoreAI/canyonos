# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos list` reports a workflow group's deploy as it runs, on every target: a
running deploy of a fresh `canyonos new-app` workflow is listed as running, with
`deployed` and `running` true in `canyonos list --json`, and only a deploy with no API
key is marked `(unauthenticated)`. On venv no `state.json` is written, so the list
must not rely on one."""

import pytest

from ..conftest import DEPLOY_TIMEOUT
from ..harness import canyonos, cli_value, stop_workflow_group, workflow_dir


@pytest.fixture
def starter(recorder, images, tmp_path):
    """The workflow group folder of a fresh `canyonos new-app` workflow, which is in it;
    whatever it deploys is stopped and cleaned afterwards."""
    directory = tmp_path / "starter"
    workflow_dir(directory).mkdir(parents=True)
    canyonos(recorder, ["new-app"], cwd=workflow_dir(directory))
    yield directory
    stop_workflow_group(recorder, directory, clean=True)


def _deploy(recorder, directory, *, keyed):
    no_key = [] if keyed else ["--no-api-key"]
    canyonos(
        recorder,
        [
            "deploy",
            "--target",
            recorder.target,
            str(workflow_dir(directory)),
            *no_key,
            "--serve",
            "false",
        ],
        cwd=directory,
        timeout=DEPLOY_TIMEOUT,
        keyed=keyed,
    )
    return cli_value(
        recorder,
        directory,
        "workflow_group_name()",
        "from canyonos.workflow_group import workflow_group_name",
    )


def _listed(recorder, directory, name):
    """The `canyonos list` line and the `canyonos list --json` entry of `name`."""
    listed = canyonos(recorder, ["list"], cwd=directory)
    lines = [line for line in listed.stdout.splitlines() if f" {name} " in line]
    assert len(lines) == 1, listed.output
    as_json = canyonos(recorder, ["list", "--json"], cwd=directory).json()
    entries = [e for e in as_json["workflow_groups"] if e["name"] == name]
    assert len(entries) == 1, as_json
    return lines[0], entries[0]


def _marks(line, name):
    """The marks after the name and ID on a `canyonos list` line."""
    return line.split(name, 1)[1].split(maxsplit=1)[1]


def test_a_running_deploy_is_listed_as_running(recorder, starter):
    name = _deploy(recorder, starter, keyed=True)
    line, entry = _listed(recorder, starter, name)
    marks = _marks(line, name)
    assert marks.startswith("running"), line
    assert "not deployed" not in marks and "not running" not in marks, line
    assert "(unauthenticated)" not in marks, line
    assert entry["deployed"] is True, entry
    assert entry["running"] is True, entry
    assert entry["unauthenticated"] is False, entry


def test_a_running_deploy_without_an_api_key_is_listed_as_unauthenticated(
    recorder, starter
):
    name = _deploy(recorder, starter, keyed=False)
    line, entry = _listed(recorder, starter, name)
    marks = _marks(line, name)
    assert marks.startswith("running"), line
    assert "(unauthenticated)" in marks, line
    assert entry["deployed"] is True, entry
    assert entry["running"] is True, entry
    assert entry["unauthenticated"] is True, entry
