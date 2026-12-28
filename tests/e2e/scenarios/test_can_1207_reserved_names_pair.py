# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The convert skill's prepare.py refuses a source folder with the name of one the
build skips at the workflow root. `copied-values:check` passes while its list holds the
same names as core's, and fails, naming the folder, once either has one the other
lacks."""

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
CHECK = "scripts/copied-values-check.py"
CORE_FILE = "packages/core/canyonos_core/stub_generator.py"
SKILL_FILE = "skills/converting-to-canyonos/prepare.py"
NEW_FOLDER = "canyon_new_folder"


def _run_check(checkout):
    return subprocess.run(
        [sys.executable, str(checkout / CHECK)],
        cwd=checkout,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _edit(file, pattern, replacement):
    text, count = re.subn(pattern, replacement, file.read_text(), flags=re.M)
    assert count == 1, f"{pattern} matches {count} times in {file}"
    file.write_text(text)


def _assert_reports(result, folder):
    assert result.returncode == 1, result.stdout + result.stderr
    lines = [line for line in result.stderr.splitlines() if SKILL_FILE in line]
    assert len(lines) == 1, result.stderr
    assert CORE_FILE in lines[0], result.stderr
    assert folder in lines[0], result.stderr


@pytest.fixture
def checkout(tmp_path):
    """A copy of this checkout's files, on which the check passes."""
    copy = tmp_path / "checkout"
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    for path in filter(None, listed.split("\0")):
        source = REPO_ROOT / path
        if source.is_file() and not source.is_symlink():
            target = copy / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
    subprocess.run(["git", "init", "-q", str(copy)], check=True)
    unchanged = _run_check(copy)
    assert unchanged.returncode == 0, unchanged.stdout + unchanged.stderr
    return copy


def test_a_folder_core_starts_to_generate_fails_the_check(checkout):
    _edit(
        checkout / CORE_FILE,
        r"^(_?GENERATED_DIRS\b[^=\n]*=[^{\n]*\{)",
        rf'\1"{NEW_FOLDER}", ',
    )
    _assert_reports(_run_check(checkout), NEW_FOLDER)


def test_a_folder_core_starts_to_skip_at_the_root_fails_the_check(checkout):
    _edit(
        checkout / CORE_FILE,
        r"^(_?ROOT_SKIPPED_DIRS\b[^=\n]*=[^{\n]*\{)",
        rf'\1"{NEW_FOLDER}", ',
    )
    _assert_reports(_run_check(checkout), NEW_FOLDER)


def test_a_name_missing_from_the_convert_skill_fails_the_check(checkout):
    _edit(
        checkout / SKILL_FILE,
        r'^(RESERVED_NAMES\b[^=\n]*=.*)"grpc_stubs",?\s*',
        r"\1",
    )
    _assert_reports(_run_check(checkout), "grpc_stubs")
