# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`scripts/core-rules-check.py`, which `bun run check` runs, fails when core code decides
by itself whether a call may run again: when it reads `MAX_RERUNS_KEY` outside
`governance.py`, or compares a value named `reruns` or `max_reruns`."""

from pathlib import Path
import shutil
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[3]
# A core module of its own, so no place the rule allows covers it.
ADDED = Path("packages/core/canyonos_core/controller/can_1307_added.py")
READS_THE_LIMIT = """\
from canyonos_core.controller import governance


def limit_of(client, workflow):
    return governance.workflow_limit(client, governance.MAX_RERUNS_KEY, workflow, 0)


LIMIT_OF = limit_of
"""
COMPARES_RERUNS = """\
def has_run_out(reruns, limit):
    return reruns >= limit


HAS_RUN_OUT = has_run_out
"""
COMPARES_MAX_RERUNS = """\
def has_runs_left(runs, max_reruns):
    return runs < max_reruns


HAS_RUNS_LEFT = has_runs_left
"""


@pytest.fixture(scope="module")
def checkout(tmp_path_factory):
    """A copy of this checkout's files in a Git repository of its own."""
    copy = tmp_path_factory.mktemp("can1307-rule") / "repo"
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    for name in filter(None, listed):
        if (REPO / name).is_file():
            (copy / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(REPO / name, copy / name)
    subprocess.run(["git", "init", "-q"], cwd=copy, check=True)
    return copy


def _check(checkout):
    return subprocess.run(
        [sys.executable, "scripts/core-rules-check.py"],
        cwd=checkout,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.parametrize(
    ("code", "line"),
    [(READS_THE_LIMIT, 5), (COMPARES_RERUNS, 2), (COMPARES_MAX_RERUNS, 2)],
    ids=["reads-the-limit", "compares-reruns", "compares-max-reruns"],
)
def test_the_core_rules_reject_a_rerun_decision_of_its_own(checkout, code, line):
    clean = _check(checkout)
    assert clean.returncode == 0, clean.stdout + clean.stderr
    added = checkout / ADDED
    added.write_text(code)
    try:
        checked = _check(checkout)
    finally:
        added.unlink()
    assert checked.returncode == 1, checked.stdout + checked.stderr
    assert f"{ADDED}:{line}:" in checked.stdout, checked.stdout + checked.stderr
