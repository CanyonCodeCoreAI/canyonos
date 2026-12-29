# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""On `target: venv`, a command whose CanyonOS API exits before it answers fails as soon
as that process is gone, and one whose API is only slow to answer waits for it. A
stand-in `bun` runs as the API."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time

import pytest

from canyonos.tools import OTELCOL, write_program

from .harness import CliCase

# Well under the 30 seconds a command gives an API that still runs.
PROMPT_SECONDS = 10
COMMAND_TIMEOUT = 90
CRASH_MESSAGE = "error: Cannot find module 'elysia'"
BUN = """\
#!%(python)s
import os, sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer

time.sleep(%(delay)r)
if %(crashes)r:
    print(%(message)r, file=sys.stderr, flush=True)
    with open(%(exited_at)r, "w") as file:
        file.write(str(time.monotonic()))
    sys.exit(1)


class Api(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_args):
        pass


HTTPServer(("127.0.0.1", int(os.environ["PORT"])), Api).serve_forever()
"""


def _write_bun(case: CliCase, *, crashes: bool, delay: float) -> None:
    """Make the API of the case's next command exit, or else answer, after `delay`
    seconds."""
    write_program(
        case.root / "bin" / "bun",
        (
            BUN
            % {
                "python": sys.executable,
                "delay": delay,
                "crashes": crashes,
                "message": CRASH_MESSAGE,
                "exited_at": str(case.root / "exited_at"),
            }
        ).encode(),
    )


@pytest.fixture
def venv_case(cli_case: CliCase):
    """A case whose folder holds a `target: venv` workflow group with the workflow
    `alpha`, and whose CanyonOS API is stopped at the end."""
    (cli_case.cwd / "workflow_group.yaml").write_text(
        "workflow_group_id: 0c1d2e3f-4a5b-4c6d-8e7f-9a0b1c2d3e4f\ntarget: venv\n"
    )
    workflow = cli_case.cwd / "alpha"
    (workflow / "config").mkdir(parents=True)
    (workflow / "config" / "workflow_config.yaml").write_text(
        "agents:\n  - name: Echo\n    entrypoint: agents/echo.py\n"
    )
    (workflow / "agents").mkdir()
    (workflow / "agents" / "echo.py").write_text("class Echo:\n    pass\n")
    bin_dir = cli_case.root / "bin"
    write_program(bin_dir / "redis-server", b"#!/bin/sh\nexit 0\n")
    write_program(bin_dir / "docker", b"#!/bin/sh\nexit 1\n")
    collector = f"{OTELCOL.name}-{OTELCOL.version}/{OTELCOL.name}"
    write_program(
        cli_case.home / ".canyonos" / "tools" / collector, b"#!/bin/sh\nexit 0\n"
    )
    cli_case.env["PATH"] = f"{bin_dir}{os.pathsep}{cli_case.env['PATH']}"
    yield cli_case
    with contextlib.suppress(OSError, ValueError):
        api = json.loads(
            (cli_case.home / ".canyonos" / "venv" / "api.json").read_text()
        )
        os.kill(api["pid"], signal.SIGTERM)


def _said(result: subprocess.CompletedProcess[str]) -> str:
    return " ".join((result.stdout + result.stderr).split())


def _assert_fails_once_the_api_exits(case: CliCase, args: list[str]) -> None:
    result = case.run_cli(args, timeout=COMMAND_TIMEOUT)
    ended_at = time.monotonic()

    said = _said(result)
    assert result.returncode != 0, said
    assert "This machine's CanyonOS API did not start" in said, said
    assert "api.log" in said, said
    log = (case.home / ".canyonos" / "venv" / "api.log").read_text()
    assert CRASH_MESSAGE in log, log
    waited = ended_at - float((case.root / "exited_at").read_text())
    assert waited < PROMPT_SECONDS, f"waited {waited:.1f}s after the API exited"


@pytest.mark.parametrize("delay", [0, 4], ids=["at-once", "after-a-few-seconds"])
def test_a_deploy_fails_as_soon_as_its_api_exits(venv_case: CliCase, delay: float):
    _write_bun(venv_case, crashes=True, delay=delay)

    _assert_fails_once_the_api_exits(
        venv_case, ["deploy", "alpha", "--yes", "--detach"]
    )


def test_serve_after_an_api_that_exited_waits_for_a_slow_one(venv_case: CliCase):
    _write_bun(venv_case, crashes=True, delay=0)
    _assert_fails_once_the_api_exits(venv_case, ["serve"])

    _write_bun(venv_case, crashes=False, delay=12)
    result = venv_case.run_cli(["serve"], timeout=COMMAND_TIMEOUT)

    assert result.returncode == 0, _said(result)
    api = json.loads((venv_case.home / ".canyonos" / "venv" / "api.json").read_text())
    assert f"http://127.0.0.1:{api['port']}" in _said(result), _said(result)
