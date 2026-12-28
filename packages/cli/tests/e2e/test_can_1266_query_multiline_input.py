# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The results box of `canyonos query` for a query of several lines, through the
installed command on a `target: venv` workflow group. A stand-in `bun` serves the
CanyonOS API on `$PORT` and answers every query."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from canyonos.tools import OTELCOL, write_program

from .harness import CliCase

WORKFLOW_GROUP_ID = "0c5b7a1e-2f43-4b6d-9a58-7e1d3c2b4a60"
MANIFEST = "agents:\n  - name: Echo\n    entrypoint: agents/echo.py\n"
API = """\
import json, os, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TEST_QUERIES = json.loads(%(test_queries)r)
SENT = %(sent)r
BASE = "http://127.0.0.1:" + os.environ["PORT"]
STATUS = {
    "running": True,
    "phase": "up",
    "generation": 1,
    "applied_generation": 1,
    "last_apply": {"ok": True, "action": "reload", "error": None, "code": None},
    "workflows": [],
    "endpoint": {
        "routes": [
            {
                "url": BASE + "/" + name,
                "workflow": name,
                "agent": "Echo",
                "method": "run",
                "arguments": ["query"],
            }
            for name in TEST_QUERIES
        ],
        "webhooks": [],
        "status_url": BASE + "/status",
    },
}


class Api(BaseHTTPRequestHandler):
    def answer(self):
        length = int(self.headers.get("Content-Length") or 0)
        upload = self.rfile.read(length) if length else b""
        if self.path in ("/v1/readyz", "/v1/healthz"):
            body = {"ok": True}
        elif self.command == "POST":
            with open(SENT, "a") as log:
                log.write(json.dumps(json.loads(upload)) + "\\n")
            body = {"request_id": "r1"}
        elif self.path.startswith("/status/"):
            body = {"status": "done", "result": "answered"}
        elif self.path.endswith("/registration"):
            body = {
                "workflows": [
                    {"workflow_id": workflow_id, "name": name}
                    for workflow_id, name in json.loads(upload)["workflows"].items()
                ]
            }
        elif self.command == "PUT":
            body = {"generation": 1, "warnings": []}
        elif self.path.endswith("/health"):
            body = {"checks": []}
        elif self.path == "/v1/workflow-groups":
            body = {"workflow_groups": []}
        elif self.path.endswith("/workflows"):
            body = {
                "workflows": [
                    {"workflow_id": name, "name": name, "test_query": query}
                    for name, query in TEST_QUERIES.items()
                ]
            }
        else:
            body = STATUS
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_PUT = do_POST = do_DELETE = answer

    def log_message(self, *_args):
        pass


ThreadingHTTPServer(("127.0.0.1", int(os.environ["PORT"])), Api).serve_forever()
"""


@pytest.fixture
def stop_api(cli_case: CliCase) -> Iterator[None]:
    """End the stand-in API the case's deploy leaves running."""
    yield
    with contextlib.suppress(OSError, ValueError):
        api = json.loads(
            (cli_case.home / ".canyonos" / "venv" / "api.json").read_text()
        )
        os.kill(api["pid"], signal.SIGTERM)


def _deploy(
    case: CliCase, test_queries: dict[str, str | None]
) -> tuple[dict[str, str], Path]:
    """Deploy a workflow group with the workflows and test queries of `test_queries`;
    return the environment to query it with and the file its API records queries in."""
    (case.cwd / "workflow_group.yaml").write_text(
        f"workflow_group_id: {WORKFLOW_GROUP_ID}\ntarget: venv\n"
    )
    for name in test_queries:
        folder = case.cwd / name
        (folder / "config").mkdir(parents=True)
        (folder / "config" / "workflow_config.yaml").write_text(MANIFEST)
        (folder / "agents").mkdir()
        (folder / "agents" / "echo.py").write_text("class Echo:\n    pass\n")
    sent = case.root / "sent.jsonl"
    api = API % {"test_queries": json.dumps(test_queries), "sent": str(sent)}
    bin_dir = case.root / "bin"
    bin_dir.mkdir()
    for program, text in {
        "redis-server": "#!/bin/sh\nexit 0\n",
        "docker": "#!/bin/sh\nexit 1\n",
        "bun": f"#!{sys.executable}\n{api}",
    }.items():
        (bin_dir / program).write_text(text)
        (bin_dir / program).chmod(0o755)
    collector = f"{OTELCOL.name}-{OTELCOL.version}/{OTELCOL.name}"
    write_program(case.home / ".canyonos" / "tools" / collector, b"#!/bin/sh\n")
    environment = {
        "PATH": f"{bin_dir}{os.pathsep}{case.env['PATH']}",
        "DATABASE_URL": "postgresql://canyonos:canyonos@127.0.0.1:5432/canyonos",
    }
    deployed = case.run_cli(
        ["deploy", *test_queries, "--yes", "--detach"], env=environment, timeout=90
    )
    assert deployed.returncode == 0, deployed.stdout + deployed.stderr
    return environment, sent


def _answered_box(case: CliCase, environment: dict[str, str], *args: str) -> list[str]:
    """The lines inside the box `canyonos query` ends with."""
    result = case.run_cli(["query", *args], env=environment, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Query answered" in result.stdout, result.stdout
    box = result.stdout[result.stdout.index("Query answered") :]
    return [
        line.strip()[1:-1].rstrip()
        for line in box.splitlines()
        if line.strip().startswith("│")
    ]


def _assert_under_the_value(box: list[str], query: str) -> None:
    """Each line of `query` starts in the column its first line does after `Input`,
    on the line below the one before it."""
    shown = "\n".join(box)
    first, *rest = query.split("\n")
    [start] = [
        index
        for index, line in enumerate(box)
        if line.split()[:1] == ["Input"] and line.endswith(first)
    ]
    column = len(box[start]) - len(first)
    for offset, line in enumerate(rest, start=1):
        assert box[start + offset] == (" " * column + line).rstrip(), shown


def test_each_line_of_a_typed_query_starts_under_the_first(
    cli_case: CliCase, stop_api: None
):
    query = "Add retry\n+def retry():\n+    return 1\n\n    indented"
    environment, sent = _deploy(cli_case, {"alpha": None})

    box = _answered_box(cli_case, environment, query)

    _assert_under_the_value(box, query)
    assert [json.loads(line) for line in sent.read_text().splitlines()] == [
        {"query": query}
    ]


def test_each_workflows_own_multi_line_query_starts_under_its_first_line(
    cli_case: CliCase, stop_api: None
):
    queries = {
        "alpha": "Add retry\n+def retry(): ...",
        "beta": "Drop cache\n-cache = {}\n-lock = None",
    }
    environment, _ = _deploy(cli_case, queries)

    box = _answered_box(cli_case, environment)

    for query in queries.values():
        _assert_under_the_value(box, query)
