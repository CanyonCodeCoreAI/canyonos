# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos stop --all` and `clean --all` unregister every workflow group deployed on
this machine from each router its record's workflows name, with the workflow group's
own API key, before anything stops. Docker points at nothing, so each run stops right
after, where it would start the CanyonOS API."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from .harness import CliCase

WORKFLOW_GROUP_ID = "7e2a9c41-5b3d-4f6e-8a1c-2d4e6f8a0b1c"
NO_DOCKER = {"DOCKER_HOST": "unix:///nonexistent.sock"}


@pytest.mark.parametrize(
    "command", [["stop", "--all"], ["clean", "--all", "--yes"]], ids=["stop", "clean"]
)
def test_stop_all_unregisters_each_recorded_workflow_group(
    cli_case: CliCase, command: list[str]
):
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

    router = ThreadingHTTPServer(("127.0.0.1", 0), Router)
    threading.Thread(target=router.serve_forever, daemon=True).start()
    record = cli_case.home / ".canyonos" / "workflows" / "echo-7e2a9c41"
    (record / "echo-1a2b3c4d" / "config").mkdir(parents=True)
    (record / "workflow_group.yaml").write_text(
        f"workflow_group_id: {WORKFLOW_GROUP_ID}\n"
        f"workflows:\n  echo-1a2b3c4d:\n    path: {cli_case.cwd / 'echo'}\n"
    )
    (record / "echo-1a2b3c4d" / "config" / "workflow_config.yaml").write_text(
        f"router:\n  url: http://127.0.0.1:{router.server_port}\n"
    )
    (record / "api_key").write_text("e2e-key\n")
    (record / "state.json").write_text(
        json.dumps({"container_id": "gone", "workflow_group_id": WORKFLOW_GROUP_ID})
    )
    try:
        result = cli_case.run_cli(command, env=NO_DOCKER, timeout=60)
    finally:
        router.shutdown()

    assert received == [
        ("/unregister", {"workflow_group_id": WORKFLOW_GROUP_ID, "api_key": "e2e-key"})
    ], result.stdout + result.stderr
