# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos clean --all` leaves no `~/.canyonos` behind and never turns usage reporting
on, whatever the usage setting was. A stand-in `docker` says the CanyonOS API runs and
nothing else does, so no real container, image or volume is touched."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from .harness import CliCase, run_ok

DEPLOY_KEY = "e2e-deploy-key"
NOTICE = "shares anonymous usage"
FAKE_DOCKER = """#!/bin/sh
case "$*" in
  *"{{.Image}} canyonos-api" | "image inspect "*) echo "sha256:e2e" ;;
  "container inspect canyonos-api")
    echo '[{"NetworkSettings": {"Ports": {"8080/tcp":' \\
      '[{"HostIp": "127.0.0.1", "HostPort": "%d"}]}}}]' ;;
  "container inspect "* | "volume inspect "*) echo "No such object" >&2; exit 1 ;;
esac
"""


@dataclass
class Machine:
    """One case's machine with CanyonOS on it: its `~/.canyonos` and the bodies its
    usage API received."""

    case: CliCase
    home: Path
    usage_url: str
    received: list[dict] = field(default_factory=list)

    def run(self, *args: str) -> str:
        return run_ok(
            self.case, [*args], env={"CANYONOS_USAGE_URL": self.usage_url}, timeout=60
        )

    def clean_all(self) -> str:
        """Remove CanyonOS from this machine and return what the command showed, once
        a sender it may have started in the background had time to finish."""
        shown = self.run("clean", "--all", "--yes")
        assert "CanyonOS is removed from this machine" in shown
        time.sleep(1)
        return shown

    def events(self) -> list[dict]:
        """Every usage event received or still waiting to be sent."""
        waiting = (self.home / "usage" / "outbox").glob("*.json")
        return [
            *(event for body in self.received for event in body["events"]),
            *(json.loads(path.read_text()) for path in waiting),
        ]


@pytest.fixture
def machine(cli_case: CliCase) -> Iterator[Machine]:
    """A machine whose CanyonOS API and usage API are one stand-in server."""

    class Api(BaseHTTPRequestHandler):
        def _answer(self, body: dict):
            answer = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def do_GET(self):
            self._answer({"workflow_groups": []})

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/usage/events":
                machine.received.append(json.loads(body))
            self._answer({})

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Api)
    home = cli_case.home / ".canyonos"
    machine = Machine(cli_case, home, f"http://127.0.0.1:{server.server_port}")
    threading.Thread(target=server.serve_forever, daemon=True).start()

    stack = home / "stack"
    stack.mkdir(parents=True)
    (stack / "deploy_key").write_text(DEPLOY_KEY + "\n")
    key_hash = hashlib.sha256(DEPLOY_KEY.encode()).hexdigest()
    (stack / ".env").write_text(f"CANYONOS_DEPLOY_KEY_HASH={key_hash}\n")

    bin_dir = cli_case.root / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(FAKE_DOCKER % server.server_port)
    docker.chmod(0o755)
    cli_case.env["PATH"] = f"{bin_dir}{os.pathsep}{cli_case.env['PATH']}"
    try:
        yield machine
    finally:
        server.shutdown()
        server.server_close()


def _left_behind(home: Path) -> str:
    return subprocess.run(
        ["find", str(home)], capture_output=True, text=True, check=False
    ).stdout


@pytest.mark.parametrize("usage", ["on", "never set"])
def test_clean_all_leaves_no_canyonos_folder(machine: Machine, usage: str):
    installation_id = None
    if usage == "on":
        installation_id = json.loads(machine.run("usage", "on", "--json"))[
            "installation_id"
        ]

    shown = machine.clean_all()

    assert not machine.home.exists(), _left_behind(machine.home)
    assert NOTICE not in shown, shown
    # It may report its own run, but only as the installation the user already had.
    assert {event["installation_id"] for event in machine.events()} <= {installation_id}


def test_clean_all_keeps_usage_reporting_off(machine: Machine):
    machine.run("usage", "off")

    shown = machine.clean_all()

    assert machine.events() == []
    settings = machine.home / "usage" / "settings.json"
    if settings.exists():
        assert json.loads(settings.read_text())["usage_reporting"] is False
    assert NOTICE not in shown, shown
    assert not machine.home.exists(), _left_behind(machine.home)
