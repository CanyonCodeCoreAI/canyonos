# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""On venv, a Global Controller whose `run-deploy` process was killed still runs, so
`canyonos status` says so and `canyonos stop` stops it."""

import json
import os
import signal

import pytest

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    VENV_DIR,
    canyonos,
    stage,
    stop_workflow_group,
    workflow_dir,
    workflow_group_id,
)
from ..workflows import load_workflow


def test_stop_ends_a_global_controller_whose_run_deploy_was_killed(recorder, tmp_path):
    if recorder.target != "venv":
        pytest.skip("only venv runs the Global Controller as a host process")
    directory = stage(recorder, load_workflow("helloworld"), tmp_path, {})
    try:
        canyonos(
            recorder,
            ["deploy", str(workflow_dir(directory))],
            cwd=directory,
            timeout=DEPLOY_TIMEOUT,
        )
        group = VENV_DIR / "workspace" / workflow_group_id(directory)
        pid = json.loads((group / ".canyonos" / "controller.json").read_text())["pid"]
        os.kill(pid, signal.SIGKILL)
        status = canyonos(recorder, ["status", "--json"], cwd=directory).json()
        assert status["running"], status
        stop = stop_workflow_group(recorder, directory)
        assert stop is not None and stop.code == 0, stop
        with pytest.raises(ProcessLookupError):
            os.killpg(pid, 0)
    finally:
        stop_workflow_group(recorder, directory, clean=True)
