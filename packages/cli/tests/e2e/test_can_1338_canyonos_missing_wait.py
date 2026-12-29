# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos status` and `canyonos query` fail at once on a cluster that answers that
CanyonOS isn't there, and still wait for one whose API is starting. `kubectl` is a
stand-in, and the CLI's own waits are left as they are."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from .harness import CliCase

GROUP_ID = "7a1c2d3e-4f5a-4b6c-8d7e-9f0a1b2c3d4e"
NO_NAMESPACE = 'Error from server (NotFound): namespaces "canyonos" not found'
NO_SERVICE = 'Error from server (NotFound): services "canyonos-api" not found'
# Well under the 30 seconds the CLI gives a port-forward to come up.
AT_ONCE_SECONDS = 20
# How long the starting API's pod is pending: longer than AT_ONCE_SECONDS.
STARTING_SECONDS = 22
# `missing` holds kubectl's error on a cluster without CanyonOS. Without it, the API's
# pod is pending for STARTING_SECONDS after the first port-forward, then answers.
KUBECTL = f"""\
import json, os, sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer

here = os.path.dirname(os.path.abspath(__file__))
args = sys.argv[1:]
missing = os.path.join(here, "missing")
started = os.path.join(here, "started")


def fail(error):
    print(error, file=sys.stderr)
    sys.exit(1)


class Api(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({{
            "error": "workflow_groups.unknown_workflow_group",
            "message": "Workflow group was not found",
        }}).encode()
        self.send_response(404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


if args[:2] == ["config", "view"]:
    print(json.dumps({{"users": [{{"user": {{"token": "e2e-kube-token"}}}}]}}))
elif args[:2] == ["config", "current-context"]:
    print("kind-e2e")
elif os.path.exists(missing):
    fail(open(missing).read())
elif args[0] == "get":
    print("canyonos-api   ClusterIP   10.0.0.9   <none>   8080/TCP")
elif "port-forward" in args:
    if not os.path.exists(started):
        open(started, "w").close()
    if time.time() - os.path.getmtime(started) < {STARTING_SECONDS}:
        fail("error: unable to forward port because pod is not running. "
             "Current status=Pending")
    local, remote = args[-1].split(":")
    server = HTTPServer(("127.0.0.1", int(local)), Api)
    print(f"Forwarding from 127.0.0.1:{{local}} -> {{remote}}", flush=True)
    server.serve_forever()
else:
    fail(f"error: the stand-in kubectl does not know {{args}}")
"""


def _said(result: subprocess.CompletedProcess[str]) -> str:
    return " ".join((result.stdout + result.stderr).split())


def _close_forwards(case: CliCase) -> None:
    """End the detached forward processes, as `canyonos stop` does: each one stops its
    kubectl once its record is gone."""
    forwards = case.home / ".canyonos" / "forwards"
    for record in forwards.glob("*.json"):
        record.unlink()
    deadline = time.monotonic() + 15
    while list(forwards.glob("*.pid")) and time.monotonic() < deadline:
        time.sleep(0.2)


@pytest.fixture
def cluster(cli_case: CliCase) -> Iterator[Path]:
    """The folder of the stand-in `kubectl`, with a `target: kubernetes` workflow group
    in the case's folder."""
    (cli_case.cwd / "workflow_group.yaml").write_text(
        f"workflow_group_id: {GROUP_ID}\n"
        "target: kubernetes\n"
        "kubernetes:\n  namespace: team-a\n  registry: localhost:5001\n"
    )
    bin_dir = cli_case.root / "bin"
    bin_dir.mkdir()
    kubectl = bin_dir / "kubectl"
    kubectl.write_text(f"#!{sys.executable}\n{KUBECTL}")
    kubectl.chmod(0o755)
    yield bin_dir
    _close_forwards(cli_case)


def _run(
    case: CliCase, cluster: Path, command: str
) -> tuple[subprocess.CompletedProcess[str], float]:
    """Run `command --json`; returns its result and how many seconds it took."""
    started = time.monotonic()
    result = case.run_cli(
        [command, "--json"],
        env={"PATH": f"{cluster}{os.pathsep}{case.env['PATH']}"},
        timeout=90,
    )
    return result, time.monotonic() - started


def _assert_missing_at_once(
    result: subprocess.CompletedProcess[str], seconds: float, kubectl_error: str
) -> None:
    assert result.returncode == 1, _said(result)
    report = json.loads(result.stdout)
    assert "canyonos_missing" in (report.get("failure_code"), report.get("code")), (
        report
    )
    said = report.get("error") or report["errors"][0]
    assert "CanyonOS isn't installed on the cluster kind-e2e" in said, report
    assert kubectl_error in said, report
    assert seconds < AT_ONCE_SECONDS, f"took {seconds:.1f}s: {said}"


@pytest.mark.parametrize("command", ["status", "query"])
@pytest.mark.parametrize(
    "kubectl_error", [NO_NAMESPACE, NO_SERVICE], ids=["no-namespace", "no-service"]
)
def test_a_cluster_without_canyonos_fails_the_command_at_once(
    cli_case: CliCase, cluster: Path, command: str, kubectl_error: str
):
    (cluster / "missing").write_text(kubectl_error)

    result, seconds = _run(cli_case, cluster, command)

    _assert_missing_at_once(result, seconds, kubectl_error)


def test_only_a_missing_canyonos_ends_the_wait_for_the_api(
    cli_case: CliCase, cluster: Path
):
    """An API whose pod is still starting is waited for and reached; once CanyonOS is
    gone from that cluster, the same command fails at once."""
    result, seconds = _run(cli_case, cluster, "status")

    # 3: the API answered, and no deploy of this workflow group runs.
    assert result.returncode == 3, _said(result)
    assert json.loads(result.stdout)["errors"] == [], _said(result)
    assert seconds >= STARTING_SECONDS, seconds

    _close_forwards(cli_case)
    (cluster / "missing").write_text(NO_NAMESPACE)
    result, seconds = _run(cli_case, cluster, "status")

    _assert_missing_at_once(result, seconds, NO_NAMESPACE)
