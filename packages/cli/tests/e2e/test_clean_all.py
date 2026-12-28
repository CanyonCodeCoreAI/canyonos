# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos clean --all` through the installed command, with usage reporting reachable: it
leaves no `~/.canyonos` behind, and never reports itself, shows the usage notice or
changes the usage choice. A stand-in `docker` reports a running CanyonOS API, played by
this test, that holds no workflow group."""

from __future__ import annotations

import hashlib
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from .harness import CliCase

# Reporting is on, but nothing listens there, so an event stays where a test sees it.
USAGE_URL = {"CANYONOS_USAGE_URL": "http://127.0.0.1:9"}
NO_DOCKER = {"DOCKER_HOST": "unix:///nonexistent.sock"}
NOTICE = "CanyonOS shares anonymous usage"
DEPLOY_KEY = "e2e-deploy-key"
FAKE_DOCKER = """#!/bin/sh
case "$*" in
  *"--format {{.Image}}"*|"image inspect"*) echo sha256:e2e ;;
  "container inspect canyonos-api")
    echo '[{"NetworkSettings": {"Ports": {"8080/tcp": [
      {"HostIp": "127.0.0.1", "HostPort": "%(port)d"}]}}}]' ;;
  *inspect*) exit 1 ;;
esac
"""


class _Api(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"workflow_groups": []}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@pytest.fixture
def running_stack(cli_case: CliCase):
    """A CanyonOS stack that already runs with this machine's deploy key, so `clean
    --all` finds nothing to start and removes everything."""
    api = ThreadingHTTPServer(("127.0.0.1", 0), _Api)
    threading.Thread(target=api.serve_forever, daemon=True).start()
    bin_dir = cli_case.root / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(FAKE_DOCKER % {"port": api.server_port})
    docker.chmod(0o755)
    cli_case.env["PATH"] = f"{bin_dir}{os.pathsep}{cli_case.env['PATH']}"
    stack = cli_case.home / ".canyonos" / "stack"
    stack.mkdir(parents=True)
    (stack / "deploy_key").write_text(f"{DEPLOY_KEY}\n")
    key_hash = hashlib.sha256(DEPLOY_KEY.encode()).hexdigest()
    (stack / ".env").write_text(f"CANYONOS_DEPLOY_KEY_HASH={key_hash}\n")
    yield
    api.shutdown()
    api.server_close()


def _choose_usage(case: CliCase, choice: str | None) -> None:
    if choice is not None:
        chosen = case.run_cli(["usage", choice], env=USAGE_URL)
        assert chosen.returncode == 0, chosen.stderr


def _files(folder: Path) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}


@pytest.mark.parametrize("choice", ["off", "on", None])
def test_clean_all_leaves_nothing_behind(
    cli_case: CliCase, running_stack, choice: str | None
):
    _choose_usage(cli_case, choice)

    result = cli_case.run_cli(["clean", "--all", "--yes"], env=USAGE_URL, timeout=60)

    said = result.stdout + result.stderr
    assert result.returncode == 0, said
    assert "CanyonOS is removed from this machine" in said
    assert NOTICE not in said
    assert not (cli_case.home / ".canyonos").exists()


@pytest.mark.parametrize("choice", ["off", "on", None])
@pytest.mark.parametrize("flags", [["--yes"], ["--dry-run"]], ids=["failed", "dry-run"])
def test_a_clean_all_that_removes_nothing_leaves_usage_reporting_as_it_was(
    cli_case: CliCase, choice: str | None, flags: list[str]
):
    _choose_usage(cli_case, choice)
    usage = cli_case.home / ".canyonos" / "usage"
    before = _files(usage)

    result = cli_case.run_cli(
        ["clean", "--all", *flags], env={**USAGE_URL, **NO_DOCKER}, timeout=60
    )

    said = result.stdout + result.stderr
    assert result.returncode == 1, said
    assert NOTICE not in said
    assert _files(usage) == before
