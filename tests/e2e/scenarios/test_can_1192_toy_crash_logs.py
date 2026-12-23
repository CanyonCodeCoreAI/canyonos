# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A crashed toy replica's saved output shows under each of its agents.

With `deploy_mode: toy`, and always on venv, one `<workflow>.toy` replica runs every
agent of a workflow. When it dies, the API's agent logs route and `canyonos logs
<agent>` list its stored last lines under the stopped replica, asked by the agent's
own name, `<workflow>.<Agent>`, as on a replica per agent."""

from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    Api,
    Endpoint,
    api_url,
    canyonos,
    deployed_endpoint,
    poll,
    qualified,
    session_api_key,
    stage,
    stop_workflow_group,
    submit,
    workflow_dir,
    workflow_group_id,
)
from ..workflows import load_workflow

LAST_LINE = "e2e-toy-crash: the last line before the kill"
STDERR_LINE = "e2e-toy-crash: RuntimeError: out of memory, as the kernel would say"
WORKFLOW = f"""\
import os
import signal
import sys


class Workflow:
    def main(self, query: str):
        if query == "crash":
            print("e2e-toy-crash: starting")
            print({STDERR_LINE!r}, file=sys.stderr)
            print({LAST_LINE!r})
            os.kill(os.getpid(), signal.SIGKILL)
        return {{"query": query}}
"""
STORED_TIMEOUT = 180


@dataclass(frozen=True)
class ToyCrash:
    directory: Path
    endpoint: Endpoint
    api: Api
    workflow_group_id: str
    agent: str


@pytest.fixture(scope="module")
def toy_crash(recorder, images, tmp_path_factory):
    """helloworld with logs on and `deploy_mode: toy`, its one agent swapped for one
    that kills its own process when asked, deployed, and sent `crash` once."""
    directory = stage(
        recorder, load_workflow("helloworld"), tmp_path_factory.mktemp("toycrash"), {}
    )
    folder = workflow_dir(directory)
    (folder / "agents" / "workflow.py").write_text(WORKFLOW)
    group_config = directory / "workflow_group.yaml"
    settings = yaml.safe_load(group_config.read_text()) or {}
    settings["logs"] = True
    settings["deploy_mode"] = "toy"
    group_config.write_text(yaml.safe_dump(settings))
    try:
        canyonos(
            recorder, ["deploy", str(folder)], cwd=directory, timeout=DEPLOY_TIMEOUT
        )
        deploy = ToyCrash(
            directory=directory,
            endpoint=deployed_endpoint(recorder, directory),
            api=Api(recorder, api_url(recorder), session_api_key(recorder)),
            workflow_group_id=workflow_group_id(directory),
            agent=qualified(folder, "Workflow"),
        )
        submit(recorder, deploy.endpoint, "crash")
        yield deploy
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
        assert stop is None or stop.code == 0, stop.output[-2000:]


def _stored_under_agent(deploy):
    """The agent's stopped replica whose stored lines hold LAST_LINE, and its lines."""
    path = (
        f"/v1/workflow-groups/{deploy.workflow_group_id}/logs/agents/"
        f"{deploy.agent}?tail=50"
    )
    stopped = deploy.api.get(path).json().get("stopped") or {}
    for replica_id, lines in stopped.items():
        if LAST_LINE in lines:
            return replica_id, lines
    return None


def test_api_lists_the_crashed_toy_replica_under_its_agent(toy_crash):
    _, lines = poll(
        lambda: _stored_under_agent(toy_crash),
        timeout=STORED_TIMEOUT,
        what=f"the crashed toy replica's stored output under {toy_crash.agent}",
    )
    assert lines.count(LAST_LINE) == 1, lines
    assert lines.count(STDERR_LINE) == 1, lines
    assert lines.index("e2e-toy-crash: starting") < lines.index(LAST_LINE), lines


def test_canyonos_logs_agent_prints_the_crashed_toy_replica(recorder, toy_crash):
    def printed():
        result = canyonos(
            recorder,
            ["logs", toy_crash.agent, "--no-follow", "--tail", "50"],
            cwd=toy_crash.directory,
            check=False,
        )
        return result.output if "(stopped) ---" in result.output else None

    output = poll(
        printed,
        timeout=STORED_TIMEOUT,
        interval=5,
        what=f"`canyonos logs {toy_crash.agent}` to list the stopped toy replica",
    )
    assert LAST_LINE in output, output
    assert STDERR_LINE in output, output
