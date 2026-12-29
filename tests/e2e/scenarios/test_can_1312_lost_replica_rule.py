# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""scripts/core-rules-check.py keeps the decision that a replica is lost in
utils/request_end.py: it passes on the repo as it is, and fails on each line of core
that uses one of that decision's names anywhere else."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
CONTROLLER = Path("packages/core/canyonos_core/controller")
NAMES = (
    "HEARTBEAT_MISSED_LIMIT",
    "GoneFromRouting",
    "why_lost",
    "heartbeats",
    "ROUTING_REPLICAS_KEY",
)
IMPORTS = """
from canyonos_core.controller.utils import request_end
from canyonos_shared.routing import ROUTING_REPLICAS_KEY
"""


@pytest.fixture
def checkout(tmp_path):
    """A copy of the repo's files, which git lists as in the repo."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    copy = tmp_path / "checkout"
    for name in filter(None, listed):
        source = REPO_ROOT / name
        if source.is_file():
            (copy / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(source, copy / name)
    subprocess.run(["git", "init", "-q"], cwd=copy, check=True)
    return copy


def _check(checkout):
    return subprocess.run(
        [sys.executable, "scripts/core-rules-check.py"],
        cwd=checkout,
        capture_output=True,
        text=True,
    )


def _use(name):
    """A line that uses `name`, outside any function."""
    prefix = "" if name == "ROUTING_REPLICAS_KEY" else "request_end."
    return f"PROBE = {prefix}{name}"


@pytest.mark.parametrize("module", ["can_1312_probe.py", "lost_root_calls.py"])
def test_the_check_fails_on_each_use_outside_request_end(checkout, module):
    clean = _check(checkout)
    assert clean.returncode == 0, clean.stdout + clean.stderr

    path = checkout / CONTROLLER / module
    text = path.read_text() if path.exists() else ""
    # The module may import none of the names itself, so the uses bring their imports.
    lines = [*text.splitlines(), *IMPORTS.splitlines(), *map(_use, NAMES)]
    path.write_text("\n".join(lines) + "\n")
    used_at = {name: lines.index(_use(name)) + 1 for name in NAMES}

    planted = _check(checkout)

    unreported = [
        name
        for name, line in used_at.items()
        if f"{CONTROLLER / module}:{line}:" not in planted.stdout
    ]
    assert not unreported, planted.stdout + planted.stderr
    assert planted.returncode == 1, planted.stdout + planted.stderr
