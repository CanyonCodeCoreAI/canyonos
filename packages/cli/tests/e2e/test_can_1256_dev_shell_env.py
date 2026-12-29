# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The dev shell test leaves `packages/cli/.env` as it found it."""

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[4]
CLI_ENV = REPO / "packages/cli/.env"
DEV_SHELL_TEST = Path(__file__).with_name("test_dev_shell.py")


@pytest.fixture
def no_cli_env() -> Iterator[None]:
    """Start without `packages/cli/.env`, and put the developer's own back after."""
    saved = CLI_ENV.read_bytes() if CLI_ENV.exists() else None
    CLI_ENV.unlink(missing_ok=True)
    try:
        yield
    finally:
        if saved is None:
            CLI_ENV.unlink(missing_ok=True)
        else:
            CLI_ENV.write_bytes(saved)


def _run_dev_shell_test(
    tmp_path: Path, path: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Run the dev shell test in a pytest of its own, as a separate suite run. Its own
    temp directory keeps it off the lock this session holds."""
    temp = tmp_path / "tmp"
    temp.mkdir(exist_ok=True)
    outer = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    return subprocess.run(
        [sys.executable, "-m", "pytest", str(DEV_SHELL_TEST), "-q"],
        cwd=REPO,
        env={
            **outer,
            "TMPDIR": str(temp),
            "PATH": path or os.environ["PATH"],
        },
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def _run_failing_dev_shell_test(tmp_path: Path) -> None:
    """Run the dev shell test with a dev shell that sets up `.env`, then fails."""
    commands = tmp_path / "failing commands"
    commands.mkdir()
    started = tmp_path / "started"
    bun = commands / "bun"
    bun.write_text(
        "#!/bin/sh\n"
        "[ -e packages/cli/.env ] || cp packages/cli/.env.example packages/cli/.env\n"
        f'touch "{started}"\n'
        "exit 1\n",
        encoding="utf-8",
    )
    bun.chmod(0o755)
    run = _run_dev_shell_test(
        tmp_path, path=f"{commands}{os.pathsep}{os.environ['PATH']}"
    )
    assert run.returncode == 1, run.stdout + run.stderr
    assert started.exists(), run.stdout + run.stderr


@pytest.mark.usefixtures("no_cli_env")
def test_dev_shell_test_removes_the_env_file_it_created(tmp_path: Path) -> None:
    run = _run_dev_shell_test(tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert not CLI_ENV.exists(), "the dev shell test left packages/cli/.env behind"


@pytest.mark.usefixtures("no_cli_env")
def test_failed_dev_shell_test_removes_only_the_env_file_it_created(
    tmp_path: Path,
) -> None:
    (tmp_path / "missing").mkdir()
    _run_failing_dev_shell_test(tmp_path / "missing")
    assert not CLI_ENV.exists(), "the failed test left packages/cli/.env behind"

    developers = "# the developer's own\nCANYONOS_ENV=development\n"
    CLI_ENV.write_text(developers, encoding="utf-8")
    (tmp_path / "existing").mkdir()
    _run_failing_dev_shell_test(tmp_path / "existing")
    assert CLI_ENV.read_text(encoding="utf-8") == developers
