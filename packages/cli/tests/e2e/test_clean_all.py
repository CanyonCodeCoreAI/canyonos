# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos clean --all` through the installed command, with usage reporting reachable: it
leaves no `~/.canyonos` behind, and never reports itself, shows the usage notice or
changes the usage choice. When files disappear while it or `canyonos clean` deletes their
folder, it deletes the rest or fails. A stand-in `docker` reports a running CanyonOS API,
played by this test, that holds no workflow group."""

from __future__ import annotations

import hashlib
import json
import os
import sys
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

# As sitecustomize.py, it deletes each `sent-*` file right before the CLI does, as the
# background sender may with a usage event it has sent.
SENDER = """\
import os, sys


deleted = set()


def delete_first(event, args):
    if event != "os.remove":
        return
    path, dir_fd = args
    name = os.path.basename(path)
    if name.startswith("sent-") and name not in deleted:
        deleted.add(name)
        os.remove(path, dir_fd=None if dir_fd == -1 else dir_fd)


sys.addaudithook(delete_first)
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


def _with_sent_files(case: CliCase, folder: Path, count: int) -> dict[str, str]:
    """Put `count` files in `folder` that disappear as the CLI goes to delete them, and
    return the environment that makes them."""
    folder.mkdir(parents=True, exist_ok=True)
    for number in range(count):
        (folder / f"sent-{number}.json").write_text("{}")
    startup = case.root / "startup"
    startup.mkdir()
    (startup / "sitecustomize.py").write_text(SENDER)
    return {**USAGE_URL, "PYTHONPATH": str(startup)}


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


def test_clean_all_deletes_the_rest_when_a_sent_event_disappears(
    cli_case: CliCase, running_stack
):
    canyonos_home = cli_case.home / ".canyonos"
    env = _with_sent_files(cli_case, canyonos_home / "usage" / "outbox", 1)

    result = cli_case.run_cli(["clean", "--all", "--yes"], env=env, timeout=60)

    said = result.stdout + result.stderr
    assert result.returncode == 0, said
    assert "CanyonOS is removed from this machine" in said
    assert not canyonos_home.exists()


@pytest.mark.skipif(
    sys.version_info >= (3, 13), reason="rmtree passes over missing files from 3.13"
)
def test_clean_all_fails_when_events_keep_disappearing(
    cli_case: CliCase, running_stack
):
    canyonos_home = cli_case.home / ".canyonos"
    env = _with_sent_files(cli_case, canyonos_home / "usage" / "outbox", 50)

    result = cli_case.run_cli(["clean", "--all", "--yes"], env=env, timeout=60)

    said = " ".join((result.stdout + result.stderr).split())
    assert result.returncode == 1, said
    assert f"Removing {canyonos_home} failed" in said
    assert "CanyonOS is removed from this machine" not in said
    assert canyonos_home.exists()


def test_clean_deletes_the_rest_of_a_record_when_a_file_disappears(
    cli_case: CliCase, running_stack
):
    name = "echo-3f6b1c2d"
    record = cli_case.home / ".canyonos" / "workflows" / name
    env = _with_sent_files(cli_case, record, 1)
    (record / ".env").write_text("CANYONOS_API_KEY=e2e-api-key\n")
    (record / "workflow_group.yaml").write_text(
        "workflow_group_id: 3f6b1c2d-8e4a-4b7c-9d5e-1a2b3c4d5e6f\n"
        "target: docker\n"
        f"workflows:\n  echo-1a2b3c4d:\n    path: {cli_case.cwd}\n"
        "    workflow_id: 1a2b3c4d-0000-4000-8000-000000000001\n"
    )

    result = cli_case.run_cli(["clean", name, "--yes"], env=env, timeout=60)

    said = result.stdout + result.stderr
    assert result.returncode == 0, said
    assert "Clean complete." in said
    assert not record.exists()
