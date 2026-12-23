# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos quickstart` goes from an empty folder to an answered first request with
`target: venv` on a machine whose `docker` doesn't work, and shows no dashboard."""

import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import pytest
import yaml

from ..harness import (
    REPO_ROOT,
    Api,
    api_url,
    canyonos,
    cli_env,
    poll,
    run,
    run_in_terminal,
    session_api_key,
)

STARTER_MENU = "Select a workflow to get started"
PROMPT = "canyonos-quickstart $"
# The endpoint in the `curl` quickstart shows, which ends in the workflow's ID.
ENDPOINT = re.compile(r"curl -X POST http://[\w.]+:\d+/([0-9a-f-]{36})")
QUICKSTART_TIMEOUT = 900
TRACE_TIMEOUT = 60


@pytest.fixture
def without_docker(recorder, tmp_path):
    """The environment of a machine where every `docker` command fails."""
    if recorder.target != "venv":
        pytest.skip("quickstart deploys on venv")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text("#!/bin/sh\nexit 127\n")
    docker.chmod(0o755)
    environment = cli_env(recorder.api_key)
    environment["PATH"] = f"{bin_dir}{os.pathsep}{environment['PATH']}"
    return environment


def _traces_of_the_last_weeks(api, workflow_id):
    """Every trace the CanyonOS API has of workflow `workflow_id`, over the week the
    dashboard's example runs were spread on and one more."""
    [group_id] = [
        workflow["workflow_group_id"]
        for workflow in api.get("/v1/workflows").json()
        if workflow["id"] == workflow_id
    ]
    now = datetime.now(timezone.utc)
    window = urlencode(
        {
            "from": (now - timedelta(days=14)).isoformat(),
            "to": (now + timedelta(minutes=5)).isoformat(),
        }
    )
    return api.get(
        f"/v1/workflow-groups/{group_id}"
        f"/workflows/{workflow_id}/monitoring/traces?{window}"
    ).json()["traces"]


def test_quickstart_answers_a_first_request_without_docker(
    recorder, tmp_path, without_docker
):
    run(recorder, ["bun", "run", "starters:bundle"], cwd=REPO_ROOT)
    here = tmp_path / "work"
    here.mkdir()
    group = here / "helloworld"
    argv = ["uv", "run", "--project", str(REPO_ROOT), "--frozen", "canyonos"]
    try:
        shown = run_in_terminal(
            recorder,
            [*argv, "quickstart"],
            cwd=here,
            env=without_docker,
            timeout=QUICKSTART_TIMEOUT,
            answers=[
                (STARTER_MENU, "\r"),
                (PROMPT, "\r"),  # cd into the workflow group folder
                (PROMPT, "\r"),  # canyonos deploy
                (PROMPT, "\r"),  # canyonos status
                (PROMPT, "\r"),  # the first request
                (PROMPT, "skip\r"),  # canyonos clean, left for the checks below
            ],
        ).output

        assert "greeting" in shown, shown
        assert "quickstart completed" in shown, shown
        # `canyonos status` has a "Dashboard" row; quickstart's own lines are lowercase.
        assert "dashboard" not in shown, shown
        assert "example runs" not in shown.lower(), shown

        config = yaml.safe_load((group / "workflow_group.yaml").read_text())
        assert config["target"] == "venv", config
        status = canyonos(recorder, ["status", "--json"], cwd=group).json()
        assert status["running"] is True, status

        workflow_id = ENDPOINT.search(shown)[1]
        api = Api(recorder, api_url(recorder), session_api_key(recorder))
        traces = poll(
            lambda: _traces_of_the_last_weeks(api, workflow_id),
            timeout=TRACE_TIMEOUT,
            what="the first request's trace",
        )
        assert len(traces) == 1, traces
        assert traces[0]["trace_id"] in shown, traces
    finally:
        if group.is_dir():
            canyonos(recorder, ["clean", "--yes"], cwd=group, check=False)
