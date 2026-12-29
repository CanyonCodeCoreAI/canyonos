# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Commands run on a home where usage reporting is on, but with no usage API to send
to: `CANYONOS_USAGE_URL=off`, or a `CANYONOS_*` variable the CLI refuses."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from .harness import CliCase

NO_USAGE_API = {"CANYONOS_USAGE_URL": "off"}
DELIVERY_TIMEOUT = 20.0
NO_DELIVERY_WAIT = 3.0


class UsageApi:
    """A loopback usage API that stores every event it is sent."""

    def __init__(self) -> None:
        self.events: list[dict] = []
        stored = self.events

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                stored.extend(json.loads(body)["events"])
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"


@pytest.fixture
def usage_api() -> Iterator[UsageApi]:
    api = UsageApi()
    thread = threading.Thread(target=api.server.serve_forever)
    thread.start()
    try:
        yield api
    finally:
        api.server.shutdown()
        thread.join()
        api.server.server_close()


def _usage_dir(case: CliCase) -> Path:
    return case.home / ".canyonos" / "usage"


def _queued_commands(case: CliCase) -> list[str]:
    outbox = _usage_dir(case) / "outbox"
    return sorted(
        json.loads(path.read_text())["command"] for path in outbox.glob("*.json")
    )


def _turn_reporting_on(case: CliCase) -> None:
    result = case.run_cli(["usage", "on"], env=NO_USAGE_API)
    assert result.returncode == 0, result.stdout + result.stderr


def _new_app(case: CliCase, name: str, env: dict[str, str]) -> None:
    """Run `canyonos new-app` in a new empty folder: a reported command that succeeds."""
    folder = case.cwd / name
    folder.mkdir()
    result = case.run_cli(["new-app"], cwd=folder, env=env)
    assert result.returncode == 0, result.stdout + result.stderr


def _failing_validate(case: CliCase, env: dict[str, str]) -> None:
    """Run `canyonos validate` on a missing folder: a reported command that fails."""
    result = case.run_cli(["validate", str(case.cwd / "missing.canyon")], env=env)
    assert result.returncode != 0, result.stdout + result.stderr


def test_commands_without_a_usage_api_queue_no_event(cli_case: CliCase):
    _turn_reporting_on(cli_case)
    settings = (_usage_dir(cli_case) / "settings.json").read_text()

    _new_app(cli_case, "app", NO_USAGE_API)
    _failing_validate(cli_case, NO_USAGE_API)

    assert _queued_commands(cli_case) == []
    assert (_usage_dir(cli_case) / "settings.json").read_text() == settings


def test_the_next_ordinary_command_sends_only_its_own_event(
    cli_case: CliCase, usage_api: UsageApi
):
    _turn_reporting_on(cli_case)
    _failing_validate(cli_case, NO_USAGE_API)

    _new_app(cli_case, "app", {"CANYONOS_USAGE_URL": usage_api.url})

    deadline = time.monotonic() + DELIVERY_TIMEOUT
    while _queued_commands(cli_case) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert _queued_commands(cli_case) == [], "the queued events were never sent"
    assert [event["command"] for event in usage_api.events] == ["new-app"]


def test_a_refused_variable_sends_no_waiting_event(
    cli_case: CliCase, usage_api: UsageApi
):
    _failing_validate(cli_case, {"CANYONOS_USAGE_URL": usage_api.url})
    assert _queued_commands(cli_case) == ["validate"]

    refused = {"CANYONOS_ENV": "bogus", "CANYONOS_USAGE_URL": usage_api.url}
    _failing_validate(cli_case, refused)

    deadline = time.monotonic() + NO_DELIVERY_WAIT
    while not usage_api.events and time.monotonic() < deadline:
        time.sleep(0.1)
    assert usage_api.events == []
    assert _queued_commands(cli_case) == ["validate"]
