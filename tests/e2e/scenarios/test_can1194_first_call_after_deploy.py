# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The first call to a workflow whose agents have `requires` rules, sent the moment
`canyonos deploy` returns, with no wait for the reconciler: examples/pr_review, whose
MergeAgent requires TestRunnerAgent. A deploy that has returned is ready for calls, so
that first query must not be refused with DependencyDown. On venv, whose
replicas start fast, it was refused every time; Docker shares the code path."""

import os

import pytest

from ..harness import canyonos, stage, stop_workflow_group, workflow_dir
from ..workflows import load_check, load_workflow

DEPLOY_TIMEOUT = 1800
DEFAULT_SWITCH_MODEL = "meta.llama3-8b-instruct-v1:0"
REQUEST_TIMEOUT = 300
# The PR as `canyonos query` sends it: its title, then its diff.
QUERY = {"title": "Add retry", "diff": "+def retry(): ..."}
TEXT_QUERY = f"{QUERY['title']}\n{QUERY['diff']}"


@pytest.fixture
def deployed_pr_review(recorder, images, tmp_path):
    """pr_review staged and deployed without the dashboard. Its Bedrock calls go to
    the fake Bedrock, so placeholder AWS keys do when the environment has none.
    Nothing waits after the deploy returns. Cleaned up afterwards."""
    workflow = load_workflow("pr_review")
    secrets = {
        name: os.environ.get(name) or f"not-a-real-{name.lower()}"
        for name in workflow.secrets
    }
    # governance.yaml's spend rule names it; any model does, nothing reaches it here.
    secrets["BEDROCK_SWITCH_MODEL_ID"] = (
        os.environ.get("BEDROCK_SWITCH_MODEL_ID") or DEFAULT_SWITCH_MODEL
    )
    directory = stage(recorder, workflow, tmp_path, secrets)
    try:
        canyonos(
            recorder,
            ["deploy", str(workflow_dir(directory)), "--serve", "false"],
            cwd=directory,
            timeout=DEPLOY_TIMEOUT,
        )
        yield directory
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
    assert stop is None or stop.code == 0, stop.output[-2000:]


def test_first_query_right_after_deploy_is_not_refused(recorder, deployed_pr_review):
    """`canyonos query` straight after `canyonos deploy` answers with the real review,
    MergeAgent admitted, rather than refused because TestRunnerAgent was not yet
    counted up."""
    call = canyonos(
        recorder,
        ["query", TEXT_QUERY, "--json", "--timeout", str(REQUEST_TIMEOUT)],
        cwd=deployed_pr_review,
        timeout=REQUEST_TIMEOUT + 120,
        check=False,
    )
    report = call.json()
    error = report.get("error") or ""
    assert "DependencyDown" not in error, (
        "the first query after the deploy returned was refused with DependencyDown:"
        f"\n{call.output[-3000:]}"
    )
    assert call.code == 0 and not error, call.output[-3000:]
    result = report["results"][0]["result"]
    problems = list(load_check(load_workflow("pr_review")).problems(result))
    assert not problems, problems
