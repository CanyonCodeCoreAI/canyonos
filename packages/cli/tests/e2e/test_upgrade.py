# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos upgrade` on a CLI `uv tool install` pinned to a development build, with
this checkout's CLI built as that build and as the release after it."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from .harness import CliCase

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

CLI_SOURCE = Path(__file__).resolve().parents[2]
SHARED_SOURCE = CLI_SOURCE.parent / "core" / "shared"
# Far above any published release, so the newest canyonos is the one built here.
PINNED_VERSION = "99.0.0.dev1"
LATEST_VERSION = "99.0.0"
INSTALL_TIMEOUT = 300.0

UV = shutil.which("uv")
pytestmark = pytest.mark.skipif(UV is None, reason="needs uv on PATH")


def _uv_dir(kind: str) -> str:
    """The cache or Python directory uv uses outside the case, so its isolated HOME
    reuses what is already downloaded."""
    return subprocess.run(
        [UV, kind, "dir"], capture_output=True, text=True, check=True
    ).stdout.strip()


def _build_cli(version: str, into: Path, scratch: Path) -> None:
    """Build this checkout's CLI as `version` into the folder `into`."""
    source = scratch / version
    shutil.copytree(
        CLI_SOURCE,
        source,
        ignore=shutil.ignore_patterns(
            "tests", "build", "dist", "*.egg-info", "__pycache__"
        ),
    )
    pyproject = source / "pyproject.toml"
    pyproject.write_text(
        re.sub(
            r'^version = ".*"$',
            f'version = "{version}"',
            pyproject.read_text(encoding="utf-8"),
            count=1,
            flags=re.MULTILINE,
        ),
        encoding="utf-8",
    )
    subprocess.run(
        [UV, "build", "--wheel", "--out-dir", into, source],
        capture_output=True,
        check=True,
    )


def test_upgrade_lifts_the_version_pin_and_keeps_the_install_options(
    cli_case: CliCase, tmp_path: Path
):
    wheels = tmp_path / "wheels"
    for version in (PINNED_VERSION, LATEST_VERSION):
        _build_cli(version, wheels, tmp_path / "sources")
    subprocess.run(
        [UV, "build", "--wheel", "--out-dir", wheels, SHARED_SOURCE],
        capture_output=True,
        check=True,
    )
    tool_dir, bin_dir = tmp_path / "tools", tmp_path / "bin"
    uv_env = {
        "UV_TOOL_DIR": str(tool_dir),
        "UV_TOOL_BIN_DIR": str(bin_dir),
        "UV_CACHE_DIR": _uv_dir("cache"),
        "UV_PYTHON_INSTALL_DIR": _uv_dir("python"),
    }
    python = f"{sys.version_info.major}.{sys.version_info.minor}"
    installed = cli_case.run(
        [
            UV,
            "tool",
            "install",
            "--python",
            python,
            "--with",
            "six>=1.16",
            "--find-links",
            wheels,
            f"canyonos=={PINNED_VERSION}",
        ],
        env=uv_env,
        timeout=INSTALL_TIMEOUT,
    )
    assert installed.returncode == 0, installed.stderr
    canyonos = bin_dir / "canyonos"

    upgraded = cli_case.run(
        [canyonos, "upgrade", "--json"], env=uv_env, timeout=INSTALL_TIMEOUT
    )

    assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr
    assert json.loads(upgraded.stdout)["upgraded"] is True, upgraded.stdout
    reported = cli_case.run(
        [
            tool_dir / "canyonos" / "bin" / "python",
            "-c",
            "import importlib.metadata; print(importlib.metadata.version('canyonos'))",
        ]
    )
    assert reported.stdout.strip() == LATEST_VERSION, reported.stdout
    receipt = tomllib.loads(
        (tool_dir / "canyonos" / "uv-receipt.toml").read_text(encoding="utf-8")
    )["tool"]
    assert receipt["requirements"] == [
        {"name": "canyonos"},
        {"name": "six", "specifier": ">=1.16"},
    ]
    assert receipt["python"] == python
    assert receipt["options"]["find-links"] == [wheels.as_uri()]
