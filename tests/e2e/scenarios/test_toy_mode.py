# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""portfolio deployed with `deploy_mode: toy`: one replica runs every agent of the
workflow, and the test query still passes, with each call
reaching its agent and each LLM call telling the gateway which agent made it. A toy
bundle installs its packages when its replica starts, and a deploy whose install fails
names the install's own error as its Root Cause."""

import re

import pytest

from ..conftest import DEPLOY_TIMEOUT, secrets_of
from ..harness import (
    canyonos,
    deployed_endpoint,
    docker_group,
    docker_name,
    manifest,
    poll,
    workflow_group_containers,
    workflow_dir,
    workflow_group_redis,
    qualified,
    query_for,
    result_of,
    spans_of,
    stage,
    stop_workflow_group,
    workflow_root,
)
from ..workflows import load_check, load_workflow

WORKFLOW = "portfolio"
UP_KEY = "routing_table:up"
CALLS = (
    "IntentAgent.parse",
    "MetricsAgent.compute",
    "PriceAgent.get_history",
    "RiskAgent.assess",
    "AdvisorAgent.summarize",
)
LLM_CALLS = ("IntentAgent.parse", "AdvisorAgent.summarize")
# grpcio-status 1.71 needs a protobuf below the floor CanyonOS forces.
CONFLICT = "grpcio-status==1.71.0"
CONFLICT_ERROR = (
    "error: grpcio-status needs protobuf>=5.26.1,<6.0.dev0, "
    "but CanyonOS installs protobuf>=6.31.1,<7."
)


@pytest.fixture
def toy(recorder, images, tmp_path):
    """portfolio staged with the AWS keys from the environment and `deploy_mode: toy`,
    and deployed; stopped afterwards."""
    workflow = load_workflow(WORKFLOW)
    directory = stage(recorder, workflow, tmp_path, secrets_of(workflow))
    settings = directory / "workflow_group.yaml"
    settings.write_text(f"{settings.read_text()}\ndeploy_mode: toy\n")
    try:
        canyonos(
            recorder,
            ["deploy", str(workflow_dir(directory))],
            cwd=directory,
            timeout=DEPLOY_TIMEOUT,
        )
        yield directory
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
        assert stop is None or stop.code == 0, stop.output[-2000:]


def test_one_replica_runs_every_agent(recorder, toy):
    """Every agent counts as up once the deploy returns and the query passes, though
    only one replica runs; the query's calls reach each agent, and the gateway records
    the tokens and the agent's own prompt version on each LLM call."""
    workflow = load_workflow(WORKFLOW)
    folder = workflow_dir(toy)
    store = workflow_group_redis(recorder, toy)
    agents = {qualified(folder, spec["name"]) for spec in manifest(folder)["agents"]}
    not_up = agents - store.smembers(UP_KEY)
    assert not not_up, f"the deploy returned with {sorted(not_up)} not in {UP_KEY}"

    query = query_for(workflow, folder)
    request_id, result = result_of(
        recorder, deployed_endpoint(recorder, toy), query, timeout=workflow.timeout
    )
    check = load_check(workflow)
    problems = list(check.problems(result, query=query, request_id=request_id))
    assert not problems, problems

    group = docker_group(recorder, toy)
    replica = re.compile(rf"{re.escape(group)}-(.+)-[0-9a-f]{{8}}")
    running = sorted(
        match[1]
        for name in workflow_group_containers(recorder, group)
        if (match := replica.fullmatch(name))
    )
    assert running == [docker_name(qualified(folder, "toy"))], running

    expected = {qualified(folder, name) for name in CALLS}

    def recorded_calls():
        calls = {span["name"]: span for span in spans_of(recorder, request_id)}
        return calls if expected <= calls.keys() else None

    calls = poll(recorded_calls, timeout=120, what=f"the calls of {request_id}")
    for name in LLM_CALLS:
        attributes = calls[qualified(folder, name)]["attributes"]
        assert int(attributes.get("gen_ai.usage.input_tokens") or 0) > 0, (
            name,
            attributes,
        )
        # The gateway finds the prompt by the agent header, so this proves it arrived.
        assert attributes.get("prompt_version"), (name, attributes)


def test_a_failed_package_install_is_the_root_cause(recorder, images, staged):
    """helloworld in toy mode with a package that conflicts with the protobuf CanyonOS
    forces. Its replica's install fails at start, and the Root Cause is the install's
    `error:` line, named after the bundle, from the replica's log. On venv, which
    installs during the deploy, it is that line alone."""
    directory = staged("helloworld")
    settings = directory / "workflow_group.yaml"
    settings.write_text(f"{settings.read_text()}\ndeploy_mode: toy\n")
    folder = workflow_dir(directory)
    config = workflow_root(folder) / "config" / "workflow_config.yaml"
    text = config.read_text()
    entrypoint = "    entrypoint: agents/hello_agent.py\n"
    assert entrypoint in text, text
    config.write_text(
        text.replace(entrypoint, f"{entrypoint}    requirements: [{CONFLICT}]\n")
    )
    try:
        call = canyonos(
            recorder,
            ["deploy", str(folder)],
            cwd=directory,
            timeout=DEPLOY_TIMEOUT,
            check=False,
        )
        assert call.code != 0, call.output
        bundle = "" if recorder.target == "venv" else f"{qualified(folder, 'toy')}: "
        expected = f"✗ Root Cause: {bundle}{CONFLICT_ERROR}"
        assert expected in call.output.splitlines(), call.output
    finally:
        stop_workflow_group(recorder, directory, clean=True)
