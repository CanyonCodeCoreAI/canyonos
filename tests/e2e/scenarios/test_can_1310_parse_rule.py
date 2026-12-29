# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`scripts/core-rules-check.py` passes on this checkout, and fails, naming the line, on
a core module that parses a file or tests whether a path is inside a folder itself."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from ..harness import REPO_ROOT, run

CORE = Path("packages/core/canyonos_core")
MODULES = ("graph.py", "validate.py", "controller/lazy_values.py")
ANNOTATION = 'ast.parse("list[str]", mode="eval")'


@pytest.fixture
def checkout(recorder, tmp_path):
    """A copy of this checkout's files, as a git repository of its own."""
    copy = tmp_path / "checkout"
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    for name in filter(None, listed):
        source = REPO_ROOT / name
        if source.is_file() and not source.is_symlink():
            (copy / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, copy / name)
    run(recorder, ["git", "init", "-q"], cwd=copy)
    return copy


def _check(recorder, checkout):
    return run(
        recorder,
        [sys.executable, "scripts/core-rules-check.py"],
        cwd=checkout,
        check=False,
    )


@pytest.mark.parametrize(
    "statement",
    [
        pytest.param('ast.parse(open(__file__, "rb").read())', id="parse"),
        pytest.param('os.path.commonpath(["/a", "/a/b"])', id="commonpath"),
    ],
)
def test_core_rules_refuse_a_second_way_to_read_workflow_files(
    recorder, checkout, statement
):
    clean = _check(recorder, checkout)
    assert clean.code == 0, clean.output

    refused, allowed = [], []
    for module in MODULES:
        path = CORE / module
        source = (checkout / path).read_text(encoding="utf-8").rstrip("\n")
        added = f"{source}\n\nimport ast\nimport os\n\n{statement}\n{ANNOTATION}\n"
        (checkout / path).write_text(added, encoding="utf-8")
        last = len(added.splitlines())
        refused.append(f"{path}:{last - 1}:")
        allowed.append(f"{path}:{last}:")

    checked = _check(recorder, checkout)
    assert checked.code == 1, checked.output
    for place in refused:
        assert place in checked.output, checked.output
    for place in allowed:
        assert place not in checked.output, checked.output
