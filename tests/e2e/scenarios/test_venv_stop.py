# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""On venv, a replica slow to start is left to start, on ports no outgoing connection can
take from it, and a Global Controller whose `run-deploy` process was killed still runs, so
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
    workflow_group_redis,
)
from ..workflows import load_workflow

# Python runs this as each of the replica's processes starts: it holds up the LLM gateway,
# which the replica waits for before its first heartbeat, past the 3 seconds a heartbeat
# stays fresh at venv's one-second `poll_interval`.
SLOW_GATEWAY = """\
import sys, time

if "canyonos_core.llm_gateway" in sys.orig_argv:
    time.sleep(8)
"""
# Linux gives outgoing connections ports from this one up.
FIRST_OUTGOING_PORT = 32768


def test_a_replica_slow_to_start_keeps_its_place_and_its_ports(recorder, tmp_path):
    if recorder.target != "venv":
        pytest.skip("only venv runs a replica's LLM gateway on this machine")
    slow = tmp_path / "slow"
    slow.mkdir()
    (slow / "sitecustomize.py").write_text(SLOW_GATEWAY)
    env = {"PYTHONPATH": str(slow)}
    directory = stage(recorder, load_workflow("helloworld"), tmp_path, env)
    try:
        canyonos(
            recorder,
            ["deploy", str(workflow_dir(directory))],
            cwd=directory,
            timeout=DEPLOY_TIMEOUT,
        )
        group = VENV_DIR / "workspace" / workflow_group_id(directory)
        log = (group / ".canyonos" / "controller.log").read_text()
        assert log.count("Replica ready: ") == 1, log
        store = workflow_group_redis(recorder, directory)
        (key,) = store.scan_iter("agent_instance:*")
        replica = store.hgetall(key)
        for field in ("host_port", "gateway_port", "proxy_port"):
            assert int(replica[field]) < FIRST_OUTGOING_PORT, replica
    finally:
        stop_workflow_group(recorder, directory, clean=True)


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
