# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The E2E cases picked for pr_review, whose agents never log, leave out the one that
waits for an agent's logs and keep the rest. portfolio and tradingagents keep it."""

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
LOGS_CASE = "tests/e2e/cases/test_3_api.py::test_logs_come_from_agent_replicas"
OTHER_TRAIT_CASES = {
    "tests/e2e/cases/test_3_api.py::test_llm_calls_of_the_query",
    "tests/e2e/cases/test_2_query.py::test_twenty_queries_at_once_all_finish",
}


def _picked_cases(workflow: str) -> set[str]:
    command = [sys.executable, "-m", "pytest", "tests/e2e/cases"]
    command += [f"--workflow={workflow}", "--collect-only", "-q"]
    collected = subprocess.run(command, cwd=REPO, capture_output=True, text=True)
    assert collected.returncode == 0, collected.stdout + collected.stderr
    return {line for line in collected.stdout.splitlines() if "::" in line}


def test_pr_review_leaves_out_the_logs_case():
    for workflow in ("portfolio", "tradingagents"):
        assert LOGS_CASE in _picked_cases(workflow), workflow
    pr_review = _picked_cases("pr_review")
    assert OTHER_TRAIT_CASES <= pr_review
    assert LOGS_CASE not in pr_review
