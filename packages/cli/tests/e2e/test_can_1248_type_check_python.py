# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The checkout's type check gives a contributor on Python 3.12 the result CI gets."""

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[4]


@pytest.fixture(scope="module")
def python_312(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The workspace's virtualenv as `uv sync` makes it on Python 3.12."""
    environment = tmp_path_factory.mktemp("python-3.12") / "venv"
    synced = subprocess.run(
        ["uv", "sync", "--frozen", "--python", "3.12"],
        cwd=REPO,
        env={**os.environ, "UV_PROJECT_ENVIRONMENT": str(environment)},
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert synced.returncode == 0, synced.stdout + synced.stderr
    config = (environment / "pyvenv.cfg").read_text(encoding="utf-8")
    assert re.search(r"^version_info = 3\.12\b", config, re.MULTILINE), config
    return environment


def _type_check(environment: Path, *paths: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [environment / "bin/ty", "check", "--python", environment, *paths],
        cwd=REPO,
        env={**os.environ, "VIRTUAL_ENV": str(environment), "NO_COLOR": "1"},
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def test_type_check_passes_on_a_python_312_virtualenv(python_312: Path) -> None:
    checked = _type_check(python_312)
    assert checked.returncode == 0, checked.stdout + checked.stderr


def test_type_check_assumes_the_python_version_ci_uses(
    python_312: Path, tmp_path: Path
) -> None:
    ci = yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    versions = {
        tuple(str(step["with"]["python-version"]).split(".")[:2])
        for job in ci["jobs"].values()
        for step in job["steps"]
        if "python-version" in step.get("with", {})
    }
    assert len(versions) == 1, versions
    major, minor = versions.pop()

    probe = tmp_path / "probe.py"
    probe.write_text(
        "import sys\n\nreveal_type(sys.version_info[:2])\n", encoding="utf-8"
    )
    checked = _type_check(python_312, str(probe))
    revealed = re.search(r"`tuple\[(.+)\]`", checked.stdout)
    assert revealed, checked.stdout + checked.stderr
    assert re.findall(r"\d+", revealed[1]) == [major, minor]
