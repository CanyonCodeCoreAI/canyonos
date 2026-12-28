# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Errors at startup and in a method say what to fix. A deploy whose agent can't start
ends on that agent's error and the line of the workflow's code that raised it, however
long the traceback, also when the code calls `sys.exit` or turned logging off. A deploy
names an agent that is slow to start while it waits and once it is up. Both hold for a
workflow deployed into a running workflow group. A method that sets a signal handler is
told that methods run in threads, one that calls `sys.exit` fails its call, and a call's
result or arguments over 64 MB are refused with their size and the limit."""

import re
import shutil
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    Call,
    Endpoint,
    canyonos,
    deployed_endpoint,
    finished,
    qualified,
    record,
    stage,
    stop_workflow_group,
    submit,
    workflow_dir,
)
from ..workflows import load_workflow

# Longer than slow_starts.SLOW_START_SECONDS, after which a deploy names an agent.
SLOW_SECONDS = 15
TOO_LARGE = 65 * 1024 * 1024
REQUEST_TIMEOUT = 300

# A traceback longer than the 40 lines a deploy shows of a failed replica's log.
SETTINGS = """\
def load(steps):
    return load_next(steps - 1) if steps else missing()


def load_next(steps):
    return load(steps - 1) if steps else missing()


def missing():
    raise ValueError("e2e-start: 1 setting is missing\\nMODEL")
"""
RAISES = """\
from agents import settings


class HelloAgent:
    def __init__(self):
        self.model = settings.load(40)

    def hello(self, name: str) -> str:
        return name
"""
EXITS = """\
import logging.config
import sys

logging.config.dictConfig({"version": 1})
sys.exit("e2e-start: set MODEL first")


class HelloAgent:
    def hello(self, name: str) -> str:
        return name
"""
EXITS_CAUSE = (
    "SystemExit: e2e-start: set MODEL first (line 5 of its entrypoint: "
    'sys.exit("e2e-start: set MODEL first"))'
)
HELLO_AGENT = f"""\
import time


class HelloAgent:
    def __init__(self):
        time.sleep({SLOW_SECONDS})

    def hello(self, name: str) -> str:
        if name == "result":
            return "x" * {TOO_LARGE}
        return str(len(name))
"""
WORKFLOW = f"""\
import signal
import sys

from agents.hello_agent import HelloAgent


class Workflow:
    def main(self, query: str):
        if query == "signal":
            signal.signal(signal.SIGALRM, signal.SIG_IGN)
        if query == "exit":
            sys.exit("e2e-run: no such query")
        name = "x" * {TOO_LARGE} if query == "arguments" else query
        return {{"length": len(str(HelloAgent().hello(name=name)))}}
"""


def _staged(recorder, parent, files):
    """helloworld staged under `parent`, with `files` of its agents folder replaced."""
    directory = stage(recorder, load_workflow("helloworld"), parent, {})
    for name, code in files.items():
        (workflow_dir(directory) / "agents" / name).write_text(code)
    return directory


def _deploy(recorder, directory, check=True):
    return canyonos(
        recorder,
        ["deploy", str(workflow_dir(directory))],
        cwd=directory,
        timeout=DEPLOY_TIMEOUT,
        check=check,
    )


@pytest.mark.parametrize(
    ("files", "cause"),
    [
        pytest.param(
            {"hello_agent.py": RAISES, "settings.py": SETTINGS},
            "ValueError: e2e-start: 1 setting is missing MODEL (line 10 of "
            'agents/settings.py: raise ValueError("e2e-start: 1 setting is '
            'missing\\nMODEL"))',
            id="raises",
        ),
        pytest.param(
            {"hello_agent.py": EXITS},
            EXITS_CAUSE,
            id="exits",
        ),
    ],
)
def test_a_deploy_names_the_agents_error_and_its_line(
    recorder, images, tmp_path, files, cause
):
    directory = _staged(recorder, tmp_path, files)
    try:
        call = _deploy(recorder, directory, check=False)
        agent = qualified(workflow_dir(directory), "HelloAgent")
    finally:
        stop_workflow_group(recorder, directory, clean=True)
    assert call.code != 0, call.output
    root_cause = f"✗ Root Cause: {agent} could not start: {cause}"
    assert root_cause in call.output.splitlines(), call.output


@dataclass(frozen=True)
class RunningDeploy:
    directory: Path
    deploy: Call
    endpoint: Endpoint


@pytest.fixture(scope="module")
def running(recorder, images, tmp_path_factory):
    """helloworld with an agent that is slow to start, and methods that fail on what
    `query` names."""
    directory = _staged(
        recorder,
        tmp_path_factory.mktemp("clear-errors"),
        {"hello_agent.py": HELLO_AGENT, "workflow.py": WORKFLOW},
    )
    config = workflow_dir(directory) / "config" / "workflow_config.yaml"
    settings = yaml.safe_load(config.read_text())
    for agent in settings["agents"]:
        # Room for several copies of a value over the limit.
        agent["resources"] = {"cpu": 1, "memory": 2048}
    config.write_text(yaml.safe_dump(settings, sort_keys=False))
    try:
        deploy = _deploy(recorder, directory)
        yield RunningDeploy(directory, deploy, deployed_endpoint(recorder, directory))
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
        assert stop is None or stop.code == 0, stop.output[-2000:]


def _error(recorder, running, query):
    """What /status says of a request for `query`, which must fail."""
    request_id = submit(recorder, running.endpoint, query)
    status = finished(recorder, running.endpoint, request_id, timeout=REQUEST_TIMEOUT)
    assert status["status"] == "error", str(status)[:2000]
    return status["error"]


def _deploy_into_group(recorder, running, name, files, check=True):
    """Deploy a copy of the running workflow, in the folder `name` with `files` of its
    agents folder replaced, into its workflow group; return the folder and the call."""
    folder = running.directory / name
    shutil.copytree(workflow_dir(running.directory), folder)
    for file, code in files.items():
        (folder / "agents" / file).write_text(code)
    call = canyonos(
        recorder,
        ["deploy", str(folder), "--workflow-group", record(running.directory).name],
        cwd=running.directory,
        timeout=DEPLOY_TIMEOUT,
        check=check,
    )
    return folder, call


def _assert_names_the_slow_agent(output, folder):
    agent = re.escape(qualified(folder, "HelloAgent"))
    waiting = rf"^Starting agents \(\d/\d ready\), waiting for .*{agent}.*\.\.\.$"
    assert re.search(waiting, output, re.M), output
    took = re.search(rf"^✓ {agent} took (\d+)s to start$", output, re.M)
    assert took, output
    assert SLOW_SECONDS - 1 <= int(took[1]) < SLOW_SECONDS + 60, output


def test_a_deploy_names_the_agent_that_started_slowly(running):
    _assert_names_the_slow_agent(running.deploy.output, workflow_dir(running.directory))


def test_a_signal_handler_in_a_method_says_methods_run_in_threads(recorder, running):
    workflow = qualified(workflow_dir(running.directory), "Workflow")
    error = _error(recorder, running, "signal")
    assert error == (
        f"{workflow}.main failed: ValueError: signal only works in main thread of the "
        "main interpreter. CanyonOS runs agent methods in threads, so they can't set "
        "signal handlers: use a library's own timeout instead of signal.alarm, and set "
        "any other handler in the agent's __init__."
    ), error


def test_a_method_that_exits_fails_its_call(recorder, running):
    workflow = qualified(workflow_dir(running.directory), "Workflow")
    error = _error(recorder, running, "exit")
    assert error == f"{workflow}.main failed: SystemExit: e2e-run: no such query", error


def test_a_result_over_the_limit_is_refused_with_its_size(recorder, running):
    agent = qualified(workflow_dir(running.directory), "HelloAgent")
    error = _error(recorder, running, "result")
    assert error == (
        f"The result of {agent}.hello is too large to store: it is 65 MB, and the "
        "limit is 64 MB."
    ), error


def test_arguments_over_the_limit_are_refused_with_their_size(recorder, running):
    agent = qualified(workflow_dir(running.directory), "HelloAgent")
    workflow = qualified(workflow_dir(running.directory), "Workflow")
    error = _error(recorder, running, "arguments")
    # The argument's name and quotes around the 65 MB round it up.
    assert error == (
        f"{workflow}.main failed: ValueError: The arguments of {agent}.hello can't be "
        "sent: they are 65.1 MB, and the limit is 64 MB."
    ), error


def test_a_deploy_into_a_running_group_names_its_slow_agent(recorder, running):
    folder, call = _deploy_into_group(recorder, running, "slow", {})
    _assert_names_the_slow_agent(call.output, folder)


def test_a_deploy_into_a_running_group_names_the_agents_error(recorder, running):
    files = {"hello_agent.py": EXITS}
    folder, call = _deploy_into_group(recorder, running, "broken", files, check=False)
    assert call.code != 0, call.output
    error = f"{qualified(folder, 'HelloAgent')} could not start: {EXITS_CAUSE}"
    assert error in call.output.splitlines()[-1], call.output
