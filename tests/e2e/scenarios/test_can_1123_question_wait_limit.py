# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A workflow's policy.yaml sets how long each question to a person waits, under
`limits:`, with `limits.max_waiting_seconds` as its ceiling: an `input()` the person
does not answer in time raises TimeoutError once that limit passes, not after an hour,
and a request whose max waiting time is shorter than the question limit never lets a
question wait past it. A bad value for the setting fails the deploy, as every
`limits:` setting does."""

from dataclasses import dataclass
from pathlib import Path

import pytest

from canyonos_core.controller import governance

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    Endpoint,
    canyonos,
    deployed_endpoint,
    finished,
    http,
    poll,
    stage,
    stop_workflow_group,
    submit,
    workflow_dir,
)
from ..workflows import load_workflow

# The `limits:` settings that existed before the per-question limit.
EARLIER_LIMITS = {
    "max_input_mb",
    "max_running_seconds",
    "max_waiting_seconds",
    "max_reruns",
}
# The per-question wait limit the first workflow sets, short so a test can wait it out.
QUESTION_WAIT_SECONDS = 30
# The second workflow's max waiting time: well under the default per-question limit.
MAX_WAITING_SECONDS = 45
# How long input() waits by default, before this setting.
DEFAULT_QUESTION_WAIT_SECONDS = 3600
QUESTION = "What should the workflow remember?"
WORKFLOW = f'''\
class Workflow:
    def main(self, query: str):
        try:
            return {{"answer": input("{QUESTION}")}}
        except TimeoutError:
            return {{"timed_out": True}}
'''


def _question_limit_setting():
    """The name and unit (in seconds) of the `limits:` setting for one question's wait,
    as the policy reader lists its settings."""
    names = set(governance.LIMIT_SETTINGS)
    try:
        governance.parse_limits({"limits": {"__probe__": 1}}, "policy.yaml")
    except ValueError as error:
        listed = str(error).rpartition("; use ")[2]
        names |= {name.strip() for name in listed.split(",") if name.strip()}
    new = sorted(names - EARLIER_LIMITS)
    if len(new) != 1:
        pytest.fail(
            "policy.yaml's limits: should have exactly one new setting for how long "
            f"one question waits; it has {new or 'none'}"
        )
    [name] = new
    unit = governance.LIMIT_SETTINGS.get(name, (None, 1))[1]
    return name, unit


@dataclass(frozen=True)
class QuestionDeploy:
    directory: Path
    endpoint: Endpoint


def _deploy(recorder, tmp_path_factory, label, policy):
    """Stage helloworld with WORKFLOW and `policy` as its policy.yaml, and deploy it."""
    directory = stage(
        recorder, load_workflow("helloworld"), tmp_path_factory.mktemp(label), {}
    )
    folder = workflow_dir(directory)
    (folder / "agents" / "workflow.py").write_text(WORKFLOW)
    (folder / "config" / "policy.yaml").write_text(policy)
    return directory, folder


@pytest.fixture
def short_question_deploy(recorder, images, tmp_path_factory):
    """A workflow whose policy.yaml sets a short wait for each question."""
    name, unit = _question_limit_setting()
    value = QUESTION_WAIT_SECONDS / unit
    policy = f"rules: []\nlimits:\n  {name}: {value:g}\n"
    directory, folder = _deploy(recorder, tmp_path_factory, "question-wait", policy)
    try:
        canyonos(
            recorder, ["deploy", str(folder)], cwd=directory, timeout=DEPLOY_TIMEOUT
        )
        yield QuestionDeploy(directory, deployed_endpoint(recorder, directory))
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
        assert stop is None or stop.code == 0, stop.output[-2000:]


@pytest.fixture
def short_waiting_deploy(recorder, images, tmp_path_factory):
    """A workflow whose policy.yaml sets only a max waiting time, shorter than the
    default wait of one question."""
    policy = f"rules: []\nlimits:\n  max_waiting_seconds: {MAX_WAITING_SECONDS}\n"
    directory, folder = _deploy(recorder, tmp_path_factory, "waiting-ceiling", policy)
    try:
        canyonos(
            recorder, ["deploy", str(folder)], cwd=directory, timeout=DEPLOY_TIMEOUT
        )
        yield QuestionDeploy(directory, deployed_endpoint(recorder, directory))
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
        assert stop is None or stop.code == 0, stop.output[-2000:]


def _waiting_question(recorder, deploy, request_id):
    """The request's one waiting question, as `/status` lists it."""
    url = f"{deploy.endpoint.url}/status/{request_id}"

    def waiting():
        call = http(recorder, "GET", url, headers=deploy.endpoint.headers, check=False)
        if call.code != 200:
            return None
        status = call.json()
        if status["status"] != "input_required" or len(status["questions"]) != 1:
            return None
        return status["questions"][0]

    return poll(waiting, timeout=120, interval=1, what=f"the question of {request_id}")


def test_a_question_waits_only_as_long_as_the_policy_sets(
    recorder, short_question_deploy
):
    endpoint = short_question_deploy.endpoint
    request_id = submit(recorder, endpoint, "pause")
    question = _waiting_question(recorder, short_question_deploy, request_id)
    assert question["question"] == QUESTION, question
    expected = question["asked_at"] + QUESTION_WAIT_SECONDS * 1000
    assert abs(question.get("expires_at", 0) - expected) <= 2000, question

    # Nobody answers: input() raises TimeoutError once the limit passes, and the
    # workflow goes on.
    status = finished(
        recorder, endpoint, request_id, timeout=QUESTION_WAIT_SECONDS + 120
    )
    assert status == {
        "request_id": request_id,
        "status": "done",
        "result": {"timed_out": True},
    }, status


def test_a_question_never_waits_past_the_max_waiting_time(
    recorder, short_waiting_deploy
):
    request_id = submit(recorder, short_waiting_deploy.endpoint, "pause")
    question = _waiting_question(recorder, short_waiting_deploy, request_id)
    waits_ms = question.get("expires_at", 0) - question["asked_at"]
    assert 0 < waits_ms <= MAX_WAITING_SECONDS * 1000 + 2000, (
        f"the question waits {waits_ms / 1000:g} s, past the request's max waiting "
        f"time of {MAX_WAITING_SECONDS} s (the default question wait is "
        f"{DEFAULT_QUESTION_WAIT_SECONDS} s)",
        question,
    )


@pytest.mark.parametrize("bad_value", ["0", "soon"])
def test_a_bad_question_wait_limit_fails_the_deploy(
    recorder, images, tmp_path_factory, bad_value
):
    name, _ = _question_limit_setting()
    policy = f"rules: []\nlimits:\n  {name}: {bad_value}\n"
    directory, folder = _deploy(recorder, tmp_path_factory, "bad-question-wait", policy)
    try:
        deploy = canyonos(
            recorder,
            ["deploy", str(folder)],
            cwd=directory,
            timeout=DEPLOY_TIMEOUT,
            check=False,
        )
        assert deploy.code != 0, deploy.output[-2000:]
        assert f"limits.{name}" in deploy.output, deploy.output[-2000:]
        assert "policy.yaml" in deploy.output, deploy.output[-2000:]
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
        assert stop is None or stop.code == 0, stop.output[-2000:]
