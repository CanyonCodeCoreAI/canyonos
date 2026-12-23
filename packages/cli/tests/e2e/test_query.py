# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos query` through the installed command, each case in its own HOME: what it
refuses before it sends anything. The live call against a deployed workflow is in
`tests/e2e/cases/test_1_cli.py`."""

from __future__ import annotations

import json
import subprocess

from .harness import CliCase


def _said(result: subprocess.CompletedProcess[str]) -> str:
    return " ".join((result.stdout + result.stderr).split())


def test_query_without_a_workflow_group_says_how_to_pick_one(cli_case: CliCase):
    result = cli_case.run_cli(["query", "World"])

    output = _said(result)
    assert result.returncode == 1, output
    assert "No workflow group here" in output, output
    assert "canyonos context --set-group <workflow group>" in output, output
    assert "Traceback" not in result.stderr, result.stderr


def test_query_refuses_a_body_that_is_not_a_json_object(cli_case: CliCase):
    for body in ("{query: World}", "[1]"):
        result = cli_case.run_cli(["query", "--body", body, "--json"])

        assert result.returncode == 1, _said(result)
        report = json.loads(result.stdout)
        assert report["code"] == "invalid_input", report
        assert "--body takes a JSON object" in report["error"], report


def test_query_takes_a_prompt_or_a_body_not_both(cli_case: CliCase):
    result = cli_case.run_cli(["query", "World", "--body", "{}"])

    assert result.returncode == 2, _said(result)
    assert "not allowed with" in _said(result), _said(result)
