# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos stop --all` and `clean --all` unregister every workflow group deployed on
this machine from each router its record's workflows name, with the workflow group's
own API key, before anything stops. A router's URL is filled in from the workflow group's
`.env`, else its workflow's; one that can't be is a warning. Docker points at nothing, so
each run stops right after, where it would start the CanyonOS API."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from .harness import CliCase

WORKFLOW_GROUP_ID = "7e2a9c41-5b3d-4f6e-8a1c-2d4e6f8a0b1c"
NO_DOCKER = {"DOCKER_HOST": "unix:///nonexistent.sock"}
UNREGISTERED = (
    "/unregister",
    {"workflow_group_id": WORKFLOW_GROUP_ID, "api_key": "e2e-key"},
)


def _record_with_router(cli_case: CliCase, url: str = "${ROUTER_URL}"):
    """Write and return the record of a workflow group whose workflow, from the folder
    `echo`, names its router as `url`."""
    record = cli_case.home / ".canyonos" / "workflows" / "echo-7e2a9c41"
    (record / "echo-1a2b3c4d" / "config").mkdir(parents=True)
    (record / "workflow_group.yaml").write_text(
        f"workflow_group_id: {WORKFLOW_GROUP_ID}\n"
        f"workflows:\n  echo-1a2b3c4d:\n    path: {cli_case.cwd / 'echo'}\n"
    )
    (record / "echo-1a2b3c4d" / "config" / "workflow_config.yaml").write_text(
        f"router:\n  url: {url}\n"
    )
    (record / "api_key").write_text("e2e-key\n")
    (record / "state.json").write_text(
        json.dumps({"container_id": "gone", "workflow_group_id": WORKFLOW_GROUP_ID})
    )
    return record


@pytest.fixture
def router():
    """A router on this machine: its URL and the calls it gets, as (path, body)."""
    received = []

    class Router(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.path, body))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Router)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", received
    server.shutdown()


@pytest.mark.parametrize(
    "command", [["stop", "--all"], ["clean", "--all", "--yes"]], ids=["stop", "clean"]
)
def test_stop_all_unregisters_each_recorded_workflow_group(
    cli_case: CliCase, router, command: list[str]
):
    url, received = router
    _record_with_router(cli_case)
    (cli_case.cwd / "echo").mkdir()
    (cli_case.cwd / "echo" / ".env").write_text(f"ROUTER_URL={url}\n")

    result = cli_case.run_cli(command, env=NO_DOCKER, timeout=60)

    assert received == [UNREGISTERED], result.stdout + result.stderr


def test_the_workflow_groups_env_wins_over_the_workflows(cli_case: CliCase, router):
    url, received = router
    record = _record_with_router(cli_case)
    (record / ".env").write_text(f"ROUTER_URL={url}\n")
    (cli_case.cwd / "echo").mkdir()
    (cli_case.cwd / "echo" / ".env").write_text("ROUTER_URL=http://127.0.0.1:1\n")

    result = cli_case.run_cli(["stop", "--all"], env=NO_DOCKER, timeout=60)

    assert received == [UNREGISTERED], result.stdout + result.stderr


@pytest.mark.parametrize("url", ["${ROUTER_URL}", "http://127.0.0.1:${ROUTER_PORT}"])
def test_stop_goes_on_when_the_routers_url_cannot_be_filled_in(
    cli_case: CliCase, url: str
):
    """The workflow's folder is gone, and its `.env` with it."""
    _record_with_router(cli_case, url)

    result = cli_case.run_cli(["stop", "--all"], env=NO_DOCKER, timeout=60)

    warning = f"The router at {url} didn't answer /unregister"
    assert warning in " ".join(result.stderr.split()), result.stdout + result.stderr
    assert "Traceback" not in result.stderr, result.stderr
