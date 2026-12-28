# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A replica that dies keeps its full output: its last lines of stdout and stderr go
through its output stream in Redis to the Global Controller, which stores them in the
database. `canyonos logs <agent>` and the API list them after its container is gone, also
when the agent ran in a toy bundle's replica."""

from dataclasses import dataclass
from pathlib import Path

import pytest
import redis
import yaml

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    Api,
    Endpoint,
    api_url,
    canyonos,
    session_api_key,
    deployed_endpoint,
    poll,
    qualified,
    stage,
    stop_workflow_group,
    submit,
    workflow_dir,
    workflow_group_id,
    workflow_group_redis,
)
from ..workflows import load_workflow

LAST_LINE = "e2e-crash: the last line before the kill"
TRACEBACK_LINE = "e2e-crash: RuntimeError: out of memory, as the kernel would say"
# A kill no handler sees, as the kernel's out-of-memory killer sends it.
WORKFLOW = f"""\
import os
import signal
import sys


class Workflow:
    def main(self, query: str):
        if query == "crash":
            print("e2e-crash: starting")
            print({TRACEBACK_LINE!r}, file=sys.stderr)
            print({LAST_LINE!r})
            os.kill(os.getpid(), signal.SIGKILL)
        return {{"query": query}}
"""
STORED_TIMEOUT = 180


@dataclass(frozen=True)
class CrashDeploy:
    directory: Path
    endpoint: Endpoint
    store: redis.Redis
    api: Api
    workflow_group_id: str
    agent: str
    # The agent its replicas run as: the agent, or its toy bundle.
    replica_agent: str


@pytest.fixture(scope="module", params=[None, "toy"], ids=["default", "toy"])
def crash_deploy(request, recorder, images, tmp_path_factory):
    """A minimal workflow whose one agent kills itself when asked, with logs on; with
    `deploy_mode: toy`, its agents share one replica, which stores its output under the
    bundle's name, not the agent's."""
    deploy_mode = request.param
    if deploy_mode and recorder.target == "venv":
        pytest.skip("venv runs every workflow as a toy bundle already")
    directory = stage(
        recorder, load_workflow("helloworld"), tmp_path_factory.mktemp("crash"), {}
    )
    folder = workflow_dir(directory)
    (folder / "agents" / "workflow.py").write_text(WORKFLOW)
    # helloworld turns logs off; a replica keeps its output only with them on.
    group_config = directory / "workflow_group.yaml"
    settings = yaml.safe_load(group_config.read_text())
    settings["logs"] = True
    if deploy_mode:
        settings["deploy_mode"] = deploy_mode
    group_config.write_text(yaml.safe_dump(settings))
    try:
        canyonos(
            recorder, ["deploy", str(folder)], cwd=directory, timeout=DEPLOY_TIMEOUT
        )
        yield CrashDeploy(
            directory=directory,
            endpoint=deployed_endpoint(recorder, directory),
            store=workflow_group_redis(recorder, directory),
            api=Api(recorder, api_url(recorder), session_api_key(recorder)),
            workflow_group_id=workflow_group_id(directory),
            agent=qualified(folder, "Workflow"),
            replica_agent=qualified(
                folder,
                "toy" if deploy_mode or recorder.target == "venv" else "Workflow",
            ),
        )
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
        assert stop is None or stop.code == 0, stop.output[-2000:]


def _agent_logs(deploy):
    path = (
        f"/v1/workflow-groups/{deploy.workflow_group_id}/logs/agents/"
        f"{deploy.agent}?tail=50"
    )
    return deploy.api.get(path).json()


def _crashed(deploy):
    """The stopped replica whose stored output has LAST_LINE, and its lines."""
    logs = _agent_logs(deploy)
    for replica_id, lines in logs["stopped"].items():
        if LAST_LINE in lines:
            return replica_id, lines, logs
    return None


def test_a_killed_replica_keeps_its_last_lines(recorder, crash_deploy):
    before = set(_agent_logs(crash_deploy)["logs"])
    assert before, "no running replica before the crash"
    submit(recorder, crash_deploy.endpoint, "crash")

    replica_id, lines, logs = poll(
        lambda: _crashed(crash_deploy),
        timeout=STORED_TIMEOUT,
        what="the killed replica's stored output",
    )
    assert replica_id in before, (replica_id, before)
    assert replica_id.rpartition("-")[0] == crash_deploy.replica_agent, replica_id
    # Stored once each, stdout and stderr both, up to the line the kill cut off. Each
    # stream keeps its order; lines of the two may interleave either way.
    assert lines.count(LAST_LINE) == 1, lines
    assert lines.count(TRACEBACK_LINE) == 1, lines
    assert lines.index("e2e-crash: starting") < lines.index(LAST_LINE), lines
    # Its container is gone: it is not among the running replicas.
    assert replica_id not in logs["logs"], logs
    # The Global Controller emptied its stream once the lines were stored.
    poll(
        lambda: crash_deploy.store.xlen(f"replica:{replica_id}:output") == 0,
        timeout=60,
        what="the stored output to leave Redis",
    )

    printed = canyonos(
        recorder,
        ["logs", crash_deploy.agent, "--no-follow", "--tail", "50"],
        cwd=crash_deploy.directory,
    ).output
    assert f"--- {replica_id} (stopped) ---" in printed, printed
    assert LAST_LINE in printed and TRACEBACK_LINE in printed, printed
