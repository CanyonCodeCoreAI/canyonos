# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos query` with no query, on a fresh deploy of examples/pr_review: it sends the
example's own test query as the title-then-diff text `Workflow.review` parses, so every
agent gets the pull request and its tests pass."""

import pytest

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    canyonos,
    manifest,
    poll,
    qualified,
    stage,
    stop_workflow_group,
    workflow_dir,
    workflow_group_redis,
)
from ..workflows import load_check, load_workflow

UP_KEY = "routing_table:up"
UP_TIMEOUT = 120


@pytest.fixture(scope="module")
def pr_review():
    return load_workflow("pr_review")


@pytest.fixture(scope="module")
def answer(recorder, images, pr_review, tmp_path_factory):
    """The one result `canyonos query --json` reports when given no query. The fake
    Bedrock answers the review, so the AWS keys are placeholders."""
    secrets = {name: f"not-a-real-{name.lower()}" for name in pr_review.secrets}
    directory = stage(
        recorder, pr_review, tmp_path_factory.mktemp("test-query"), secrets
    )
    folder = workflow_dir(directory)
    try:
        canyonos(
            recorder,
            ["deploy", str(folder), "--serve", "false"],
            cwd=directory,
            timeout=DEPLOY_TIMEOUT,
        )
        agents = {
            qualified(folder, spec["name"]) for spec in manifest(folder)["agents"]
        }
        store = workflow_group_redis(recorder, directory)
        poll(
            lambda: agents <= store.smembers(UP_KEY),
            timeout=UP_TIMEOUT,
            interval=1,
            what=f"every agent in {UP_KEY}: {sorted(agents)}",
        )
        report = canyonos(
            recorder,
            ["query", "--json", "--timeout", str(pr_review.timeout)],
            cwd=directory,
            timeout=pr_review.timeout + 120,
        ).json()
        assert report["error"] is None, report
        assert len(report["results"]) == 1, report
        yield report["results"][0]
    finally:
        stop_workflow_group(recorder, directory, clean=True)


def test_the_example_passes_on_its_own_test_query(answer, pr_review):
    problems = list(
        load_check(pr_review).problems(answer["result"], query=answer["query"])
    )
    assert not problems, problems


def test_the_test_query_is_the_title_then_the_diff(answer, pr_review):
    assert answer["query"] == pr_review.cli_query, answer
