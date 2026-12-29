# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos clean --all` while a usage sender empties `~/.canyonos/usage/outbox/`: the
folder still goes, or the command fails and says so. A stand-in `docker` says the
CanyonOS API runs and nothing else does, so no real container, image or volume is
touched."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from .harness import CliCase

DEPLOY_KEY = "e2e-deploy-key"
REMOVED = "CanyonOS is removed from this machine"
FAKE_DOCKER = """#!/bin/sh
case "$*" in
  *"{{.Image}} canyonos-api" | "image inspect "*) echo "sha256:e2e" ;;
  "container inspect canyonos-api")
    echo '[{"NetworkSettings": {"Ports": {"8080/tcp":' \\
      '[{"HostIp": "127.0.0.1", "HostPort": "%d"}]}}}]' ;;
  "container inspect "* | "volume inspect "*) echo "No such object" >&2; exit 1 ;;
esac
"""
# Loaded by the CLI's interpreter at startup. It plays the background usage sender: in
# each of the first SENDS removals of `~/.canyonos`, one event file is sent, and so
# deleted, just before the CLI deletes it.
SENDER = """\
import os, sys

home = os.path.join(os.path.expanduser("~"), ".canyonos")
outbox = os.path.join(home, "usage", "outbox")
sends_left = int(os.environ["SENDS"])
event = None


def send(name, args):
    global sends_left, event
    if name == "shutil.rmtree" and os.fspath(args[0]) == home and sends_left:
        sends_left -= 1
        os.makedirs(outbox, exist_ok=True)
        event = f"e2e-{sends_left}.json"
        with open(os.path.join(outbox, event), "w") as file:
            file.write("{}")
    elif name == "os.remove" and event and os.path.basename(args[0]) == event:
        event_path, event = os.path.join(outbox, event), None
        os.remove(event_path)


sys.addaudithook(send)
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
def canyonos_home(cli_case: CliCase) -> Iterator[Path]:
    """The `~/.canyonos` of a machine whose CanyonOS stack runs with its deploy key."""
    api = ThreadingHTTPServer(("127.0.0.1", 0), _Api)
    threading.Thread(target=api.serve_forever, daemon=True).start()
    bin_dir = cli_case.root / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(FAKE_DOCKER % api.server_port)
    docker.chmod(0o755)
    cli_case.env["PATH"] = f"{bin_dir}{os.pathsep}{cli_case.env['PATH']}"
    home = cli_case.home / ".canyonos"
    stack = home / "stack"
    stack.mkdir(parents=True)
    (stack / "deploy_key").write_text(f"{DEPLOY_KEY}\n")
    key_hash = hashlib.sha256(DEPLOY_KEY.encode()).hexdigest()
    (stack / ".env").write_text(f"CANYONOS_DEPLOY_KEY_HASH={key_hash}\n")
    yield home
    api.shutdown()
    api.server_close()


def _clean_all(case: CliCase, sends: int) -> subprocess.CompletedProcess[str]:
    """Run `clean --all` while `sends` of its removals of `~/.canyonos` meet a sender."""
    startup = case.root / "startup"
    startup.mkdir()
    (startup / "sitecustomize.py").write_text(SENDER)
    return case.run_cli(
        ["clean", "--all", "--yes"],
        env={
            "PYTHONPATH": str(startup),
            "SENDS": str(sends),
            # Nothing listens there, so no real sender takes part.
            "CANYONOS_USAGE_URL": "http://127.0.0.1:9",
        },
        timeout=60,
    )


@pytest.mark.parametrize("sends", [1, 2])
def test_clean_all_removes_the_folder_when_an_event_is_sent_meanwhile(
    cli_case: CliCase, canyonos_home: Path, sends: int
):
    result = _clean_all(cli_case, sends)

    said = result.stdout + result.stderr
    assert not canyonos_home.exists(), said
    assert result.returncode == 0, said
    assert REMOVED in said


@pytest.mark.skipif(
    sys.version_info >= (3, 13),
    reason="shutil.rmtree itself skips files that vanish from Python 3.13 on",
)
def test_clean_all_fails_when_the_folder_never_goes(
    cli_case: CliCase, canyonos_home: Path
):
    result = _clean_all(cli_case, sends=1_000_000)

    said = " ".join((result.stdout + result.stderr).split())
    assert canyonos_home.exists(), said
    assert REMOVED not in said, said
    assert result.returncode == 1, said
    assert f"Removing {canyonos_home} failed" in said, said
