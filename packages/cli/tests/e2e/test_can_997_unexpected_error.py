# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A command that hits an error nobody planned for prints a short message with an error
ID and a `canyonos feedback` command to copy, never a Python traceback, and keeps the
traceback in a file named by that ID. A `sitecustomize` module makes the command crash."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from .harness import CliCase

# Shell syntax in the message must not run when the feedback command is pasted.
CRASH = 'it\'s "odd" [/tmp/x] $(touch pasted-code-ran)'
CRASH_AT_STARTUP = """\
import {module}


def crash(*args, **kwargs):
    raise ZeroDivisionError({message!r})


{module}.{function} = crash
"""


@pytest.fixture
def feedback_server() -> Iterator[tuple[str, list[dict]]]:
    """A stand-in usage API: its URL and the feedback it received."""
    received: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path == "/feedback":
                received.append(json.loads(body))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format, *args):
            """Keep requests out of the test output."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", received
    server.shutdown()
    server.server_close()


def _crashing(case: CliCase, module: str, function: str) -> dict[str, str]:
    """The environment in which the CLI's `module.function` raises."""
    startup = case.root / "startup"
    startup.mkdir()
    (startup / "sitecustomize.py").write_text(
        CRASH_AT_STARTUP.format(module=module, function=function, message=CRASH)
    )
    return {"PYTHONPATH": str(startup)}


def _error_id(output: str) -> str:
    found = re.search(r"(?:error|request)[ _]id\W+([\w-]{6,})", output, re.IGNORECASE)
    assert found, f"no error ID in: {output}"
    return found[1]


def _feedback_command(text: str, error_id: str) -> str:
    """The `canyonos feedback` command in `text` that names `error_id`, as a user copies
    it: to the end of its line, or to the line that closes its quotes, without backticks
    around it."""
    for found in re.finditer(r"(`?)canyonos feedback ", text):
        copied = text[found.end(1) :]
        if found[1]:
            copied = copied.split("`")[0]
        command = ""
        for line in copied.splitlines():
            command = f"{command}\n{line}" if command else line
            try:
                shlex.split(command)
            except ValueError:
                continue
            break
        if error_id in command:
            return command.strip()
    raise AssertionError(f"no `canyonos feedback` command names {error_id} in: {text}")


def _texts(value: object) -> list[str]:
    """Every string in a JSON value."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        value = list(value.values())
    return (
        [text for item in value for text in _texts(item)]
        if isinstance(value, list)
        else []
    )


def _paste(
    case: CliCase, command: str, usage_url: str
) -> subprocess.CompletedProcess[str]:
    """Run the copied command in a shell. `--yes` answers the question it asks at a
    terminal before it sends anything."""
    if "--yes" not in shlex.split(command):
        command = command.replace("canyonos feedback", "canyonos feedback --yes", 1)
    return case.run(
        ["sh", "-c", command],
        env={
            "PATH": f"{case.cli.parent}{os.pathsep}{case.env['PATH']}",
            "CANYONOS_USAGE_URL": usage_url,
        },
        timeout=30,
    )


def _reports(case: CliCase, error_id: str) -> list[Path]:
    """The files under `~/.canyonos` named by `error_id`."""
    return [
        path
        for path in (case.home / ".canyonos").rglob(f"*{error_id}*")
        if path.is_file()
    ]


def test_an_unexpected_error_prints_an_id_and_saves_the_traceback(cli_case: CliCase):
    result = cli_case.run_cli(
        ["list"], env=_crashing(cli_case, "canyonos.context", "run_list"), timeout=30
    )

    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "Traceback" not in output, output
    assert CRASH in output, output
    reports = _reports(cli_case, _error_id(output))
    assert len(reports) == 1, output
    saved = reports[0].read_text()
    assert "Traceback" in saved and "ZeroDivisionError" in saved, saved
    assert str(
        reports[0]
    ) in output or f"~/{reports[0].relative_to(cli_case.home)}" in (output), output


def test_an_unexpected_error_is_one_json_object(cli_case: CliCase):
    result = cli_case.run_cli(
        ["list", "--json"],
        env=_crashing(cli_case, "canyonos.context", "run_list"),
        timeout=30,
    )

    assert result.returncode == 1, result.stderr
    assert "Traceback" not in result.stderr, result.stderr
    report = json.loads(result.stdout)
    assert report["ok"] is False, report
    assert report["code"] == "unexpected_error", report
    assert CRASH in " ".join(report["errors"]), report
    assert len(_reports(cli_case, report["error_id"])) == 1, report


@pytest.mark.parametrize("flags", [[], ["--json"]], ids=["terminal", "json"])
def test_the_printed_feedback_command_sends_the_error_id(
    cli_case: CliCase, feedback_server: tuple[str, list[dict]], flags: list[str]
):
    usage_url, received = feedback_server
    result = cli_case.run_cli(
        ["list", *flags],
        env=_crashing(cli_case, "canyonos.context", "run_list"),
        timeout=30,
    )
    output = result.stdout + result.stderr
    assert "Traceback" not in output, output
    if flags:
        report = json.loads(result.stdout)
        error_id = report["error_id"]
        command = _feedback_command("\n".join(_texts(report)), error_id)
    else:
        error_id = _error_id(output)
        command = _feedback_command(output, error_id)

    pasted = _paste(cli_case, command, usage_url)

    assert pasted.returncode == 0, f"{command}\n{pasted.stdout}{pasted.stderr}"
    assert len(received) == 1, received
    message = received[0]["message"]
    assert error_id in message, received
    assert "list" in message or "ZeroDivisionError" in message, received
    assert not (cli_case.cwd / "pasted-code-ran").exists(), command


def test_an_api_key_on_the_command_line_is_not_reported(cli_case: CliCase):
    key = "e2e-secret-key-997"
    workflow = cli_case.cwd / "echo"
    (workflow / "config").mkdir(parents=True)
    (workflow / "config" / "workflow_config.yaml").write_text("agents: {}\n")

    result = cli_case.run_cli(
        ["deploy", str(workflow), "--api-key", key],
        env=_crashing(cli_case, "canyonos.deploy", "run_deploy"),
        timeout=30,
    )

    output = result.stdout + result.stderr
    assert CRASH in output, output
    assert "Traceback" not in output, output
    reports = _reports(cli_case, _error_id(output))
    assert len(reports) == 1, output
    assert key not in output, output
    assert key not in reports[0].read_text()
