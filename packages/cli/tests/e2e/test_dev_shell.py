# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The dev shell exposes the checkout and the installed CLI side by side."""

import os
import subprocess
from pathlib import Path

import pytest


def test_dev_shell_exposes_cli_dev_without_shadowing_canyonos(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    repo = Path(__file__).resolve().parents[4]
    cli_env = repo / "packages/cli/.env"
    if not cli_env.exists():
        request.addfinalizer(lambda: cli_env.unlink(missing_ok=True))
    commands = tmp_path / "installed commands"
    commands.mkdir()
    # Isolate Docker builds and kind updates. The checkout CLI itself runs from uv.
    for name, script in {
        "docker": 'test "$1 $2" = "buildx bake"',
        "kind": 'test "$1 $2" = "get clusters"',
        "canyonos": 'test "$1" = "--version" && echo "canyonos installed release"',
    }.items():
        command = commands / name
        command.write_text(f"#!/bin/sh\n{script}\n")
        command.chmod(0o755)

    shell = subprocess.run(
        ["bun", "run", "canyonos:dev"],
        cwd=repo,
        env={
            **os.environ,
            "PATH": f"{commands}{os.pathsep}{os.environ['PATH']}",
            "SHELL": "/bin/sh",
            "CANYONOS_ENV": "development",
            "DEV_SHELL_TEST_CWD": str(tmp_path),
        },
        input='set -e\ncd "$DEV_SHELL_TEST_CWD"\ncli-dev --version\ncanyonos --version\n',
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert shell.returncode == 0, shell.stdout + shell.stderr
    assert {"canyonos development", "canyonos installed release"} <= set(
        shell.stdout.splitlines()
    )
