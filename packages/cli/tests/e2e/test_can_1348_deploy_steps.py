# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The steps `canyonos deploy` shows for a `target: venv` workflow group, against a
stand-in CanyonOS API whose deploy finishes steps before it answers the sync."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from .harness import CliCase

WORKFLOW_GROUP_ID = "7e3f4a5b-6c7d-4e8f-9a0b-1c2d3e4f5a6b"
FAKE_API = """\
import json, os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

GROUP = "/v1/workflow-groups/%(workflow_group_id)s"
URL = "http://127.0.0.1:8080" + GROUP + "/workflows/w"
STOPPED = {"running": False, "phase": None, "steps": []}
status = None
pending = []
generation = 0
action = None


def report():
    return {
        "version": None,
        "message": None,
        "slowest_step": None,
        "idle_seconds": 0,
        "error": None,
        "error_code": None,
        "root_cause": None,
        "generation": generation,
        "applied_generation": generation,
        "last_apply": {"ok": True, "action": action, "error": None, "code": None},
        "endpoint": {
            "routes": [{"url": URL, "arguments": ["query"]}],
            "webhooks": [],
            "status_url": URL,
        }
        if status["phase"] == "up"
        else None,
        "errors": [],
        **status,
    }


class Api(BaseHTTPRequestHandler):
    def answer(self):
        global status, generation, action
        length = int(self.headers.get("Content-Length") or 0)
        upload = self.rfile.read(length)
        code, body = 200, {"ok": True}
        if self.path == GROUP + "/registration":
            status = status or STOPPED
            names = json.loads(upload)["workflows"]
            body = {
                "workflows": [{"workflow_id": i, "name": n} for i, n in names.items()]
            }
        elif self.command == "PUT":
            if self.path == GROUP:
                action = "restart" if status["running"] else "start"
                with open(%(statuses)r) as statuses:
                    pending[:] = json.load(statuses)
            generation += 1
            body = {"generation": generation, "warnings": []}
        elif self.path == GROUP + "/workflows":
            body = {"workflows": []}
        elif self.path == GROUP and self.command == "DELETE":
            if status:
                status = {**status, "running": False}
            body = {"generation": generation}
        elif self.path == GROUP and status is None:
            code, body = 404, {"error": "workflow_groups.unknown_workflow_group"}
        elif self.path == GROUP:
            if pending:
                status = pending.pop(0)
            body = report()
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_PUT = do_DELETE = answer

    def log_message(self, *_args):
        pass


ThreadingHTTPServer(("127.0.0.1", int(os.environ["PORT"])), Api).serve_forever()
"""


def _starting(*steps: str) -> dict:
    return {"running": True, "phase": "starting", "steps": steps}


def _up(*steps: str) -> dict:
    return {"running": True, "phase": "up", "steps": steps}


class VenvGroup:
    """A `target: venv` workflow group with one workflow, `alpha`, in the case's folder,
    deployed through the stand-in API."""

    def __init__(self, case: CliCase):
        self.case = case
        self.statuses = case.root / "statuses.json"
        (case.cwd / "workflow_group.yaml").write_text(
            f"workflow_group_id: {WORKFLOW_GROUP_ID}\ntarget: venv\n"
        )
        folder = case.cwd / "alpha"
        (folder / "config").mkdir(parents=True)
        (folder / "config" / "workflow_config.yaml").write_text(
            "agents:\n  - name: Echo\n    entrypoint: agents/echo.py\n"
        )
        (folder / "agents").mkdir()
        (folder / "agents" / "echo.py").write_text("class Echo:\n    pass\n")
        bin_dir = case.root / "bin"
        bin_dir.mkdir()
        fake_api = FAKE_API % {
            "workflow_group_id": WORKFLOW_GROUP_ID,
            "statuses": str(self.statuses),
        }
        for name, program in {
            "bun": f"#!{sys.executable}\n{fake_api}",
            "redis-server": "#!/bin/sh\nexit 0\n",
            "docker": "#!/bin/sh\nexit 1\n",
        }.items():
            (bin_dir / name).write_text(program)
            (bin_dir / name).chmod(0o755)
        self.env = {
            "PATH": f"{bin_dir}{os.pathsep}{case.env['PATH']}",
            "DATABASE_URL": "postgresql://canyonos:canyonos@127.0.0.1:5432/canyonos",
        }

    def run(self, *args: str) -> str:
        result = self.case.run_cli(list(args), env=self.env, timeout=90)
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout + result.stderr

    def deploy(self, *statuses: dict) -> tuple[list[str], str]:
        """Deploy `alpha`, the API answering `statuses` in turn once it is uploaded, the
        first of them to the sync. Return the steps it showed, in order, and the whole
        output."""
        self.statuses.write_text(json.dumps(statuses))
        output = self.run("deploy", "alpha", "--yes")
        assert "Deploy is live" in output, output
        steps = {step for status in statuses for step in status["steps"]}
        lines = [line.strip().removeprefix("✓ ") for line in output.splitlines()]
        return [line for line in lines if line in steps], output


@pytest.fixture
def venv_group(cli_case: CliCase) -> Iterator[VenvGroup]:
    yield VenvGroup(cli_case)
    api_json: Path = cli_case.home / ".canyonos" / "venv" / "api.json"
    with contextlib.suppress(OSError, ValueError):
        os.kill(json.loads(api_json.read_text(encoding="utf-8"))["pid"], signal.SIGTERM)


def test_a_first_deploy_shows_the_steps_finished_before_the_sync_answers(
    venv_group: VenvGroup,
):
    shown, output = venv_group.deploy(
        _starting("Redis ready"),
        _starting("Redis ready", "Build complete"),
        _up("Redis ready", "Build complete", "Workflow ready"),
    )

    assert shown == ["Redis ready", "Build complete", "Workflow ready"], output


def test_a_redeploy_of_a_running_group_shows_only_the_steps_finished_since(
    venv_group: VenvGroup,
):
    venv_group.deploy(_up("Redis ready", "Workflow ready"))

    shown, output = venv_group.deploy(
        _up("Redis ready", "Workflow ready", "Build complete")
    )

    assert shown == ["Build complete"], output


def test_a_deploy_after_a_stop_shows_every_step_again(venv_group: VenvGroup):
    venv_group.deploy(_up("Redis ready", "Build complete", "Workflow ready"))
    venv_group.run("stop")

    shown, output = venv_group.deploy(
        _starting("Redis ready", "Build complete"),
        _up("Redis ready", "Build complete", "Workflow ready"),
    )

    assert shown == ["Redis ready", "Build complete", "Workflow ready"], output
