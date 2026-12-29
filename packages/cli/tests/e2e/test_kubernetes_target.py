# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The commands of a `target: kubernetes` workflow group reach the cluster's CanyonOS
API through the installed command and a stand-in `kubectl`, with no cluster or Docker.
It is the one deploy run here in full, so each workflow's upload is checked here."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlsplit

import pexpect
import pytest
import yaml

from .harness import CliCase, short_waits, workflow_config_dir

WORKFLOW_GROUP_ID = "5c1d2e3f-4a5b-4c6d-8e7f-9a0b1c2d3e4f"
NAMESPACE = "team-a"
KUBE_TOKEN = "e2e-kube-token"
# Holds characters a URL would otherwise read as its own.
API_KEY = "e2e key/with+chars&=#%"
UPGRADE = (
    "Upgrade the CanyonOS operator chart: this CLI needs the CanyonOS API it installs"
)
# What the API answers a deploy or sync: the upload is applied as a reload.
APPLIED = {
    "running": True,
    "phase": "up",
    "generation": 1,
    "applied_generation": 1,
    "last_apply": {"ok": True, "action": "reload", "error": None, "code": None},
    # The stand-in answers each GET with this, the uploaded workflows' too: none held.
    "workflows": [],
}
# What a command that waits for the deploy reads: an `up` status and its steps.
UP = {
    **APPLIED,
    "message": None,
    "steps": ["Build complete", "1 agent(s) ready"],
    "slowest_step": None,
    "idle_seconds": 1,
    "error": None,
    "error_code": None,
    "root_cause": None,
    "agents": None,
    "machine_errors": None,
    "errors": [],
    "endpoint": {
        "routes": [],
        "webhooks": [],
        "status_url": "http://10.0.0.7:8080/status",
    },
}
UPLOADED = {"generation": 1, "warnings": []}
MANIFEST = "agents:\n  - name: Echo\n    entrypoint: agents/echo.py\n"
CODE = "class Echo:\n    pass\n"
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
WORKFLOW_ENV = "ECHO_GREETING=hi\n"
FAKE_KUBECTL = """\
import json, os, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

here = os.environ["FAKE_KUBECTL_DIR"]
args = sys.argv[1:]
with open(os.path.join(here, "kubectl.jsonl"), "a") as log:
    log.write(json.dumps(args) + "\\n")
hangs = os.path.join(here, "hangs")
if os.path.exists(hangs) and " ".join(args).startswith(open(hangs).read()):
    time.sleep(600)
if args[:2] == ["config", "view"]:
    user_path = os.path.join(here, "user.json")
    if os.path.exists(user_path):
        user = json.load(open(user_path))
    else:
        user = {"token": "%(token)s"}
    print(json.dumps({"users": [{"user": user}]}))
elif args[:2] == ["config", "current-context"]:
    print("kind-e2e")
elif "port-forward" in args and os.path.exists(os.path.join(here, "no-api")):
    # A cluster without CanyonOS: the API's namespace isn't there.
    print('Error from server (NotFound): namespaces "canyonos" not found',
          file=sys.stderr)
    sys.exit(1)
elif "port-forward" in args and os.path.exists(os.path.join(here, "fails-once")):
    # An error that is gone when the forward is tried again.
    failure = os.path.join(here, "fails-once")
    print(open(failure).read(), file=sys.stderr)
    os.remove(failure)
    sys.exit(1)
elif "port-forward" in args:
    local, remote = args[-1].split(":")

    class Api(BaseHTTPRequestHandler):
        def answer(self):
            answers = json.load(open(os.path.join(here, "answers.json")))
            length = int(self.headers.get("Content-Length") or 0)
            upload = self.rfile.read(length) if length else b""
            json_body = self.headers.get("Content-Type") == "application/json"
            request = {
                "method": self.command,
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
            }
            if json_body and upload:
                request["body"] = json.loads(upload)
            with open(os.path.join(here, "requests.jsonl"), "a") as log:
                log.write(json.dumps(request) + "\\n")
            if self.command == "PUT" and "/workflows/" in self.path:
                name = self.path.rsplit("/", 1)[1]
                with open(os.path.join(here, name + ".tar.gz"), "wb") as kept:
                    kept.write(upload)
            # A list under "<method> <path>" is answered in order, its last answer
            # again once it runs out; any other request gets its method's answer.
            listed = answers.get(f"{self.command} {self.path.split('?')[0]}")
            if listed:
                count = os.path.join(here, "answered.json")
                answered = json.load(open(count)) if os.path.exists(count) else {}
                key = f"{self.command} {self.path.split('?')[0]}"
                answered[key] = answered.get(key, 0) + 1
                json.dump(answered, open(count, "w"))
                status, body = listed[min(answered[key], len(listed)) - 1]
            else:
                status, body = answers[self.command]
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_DELETE = answer

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", int(local)), Api)
    print(f"Forwarding from 127.0.0.1:{local} -> {remote}", flush=True)
    server.serve_forever()
elif args[:1] == ["get"] and args[1].startswith("svc/"):
    # The Services its chart installed, as [namespace, name] in services.json.
    name, namespace = args[1][4:], args[args.index("-n") + 1]
    if [namespace, name] not in json.load(open(os.path.join(here, "services.json"))):
        print(f'Error from server (NotFound): services "{name}" not found',
              file=sys.stderr)
        sys.exit(1)
    print(f"{name}   ClusterIP   10.0.0.9   <none>   8080/TCP")
else:
    print(f"error: the stand-in kubectl does not know {args}", file=sys.stderr)
    sys.exit(1)
""" % {"token": KUBE_TOKEN}


def _said(result: subprocess.CompletedProcess[str]) -> str:
    return " ".join((result.stdout + result.stderr).split())


# The Services the chart installs, as [namespace, name]: this release's, then 0.2.4's.
CHART_SERVICES = [["canyonos", "canyonos-api"], ["canyonos", "canyonos-dashboard"]]
OLDER_CHART_SERVICES = [
    ["canyonos-dashboard", "canyonos-dashboard-api"],
    ["canyonos-dashboard", "canyonos-dashboard-web"],
]


def _kubernetes_group(
    case: CliCase,
    answers: dict,
    user: dict | None = None,
    services: list[list[str]] = CHART_SERVICES,
) -> tuple[dict[str, str], Path]:
    """Write a `target: kubernetes` workflow group and stand-in `kubectl` and `docker`:
    the API answers `answers`, the kubeconfig signs in as `user` and the cluster holds
    `services`. Returns the env that puts them on PATH and the stand-in's records."""
    (case.cwd / "workflow_group.yaml").write_text(
        f"workflow_group_id: {WORKFLOW_GROUP_ID}\n"
        "target: kubernetes\n"
        f"kubernetes:\n  namespace: {NAMESPACE}\n  registry: localhost:5001\n"
    )
    bin_dir = case.root / "bin"
    bin_dir.mkdir()
    kubectl = bin_dir / "kubectl"
    kubectl.write_text(f"#!{sys.executable}\n{FAKE_KUBECTL}")
    docker = bin_dir / "docker"
    docker.write_text(
        '#!/bin/sh\necho "$*" >> "$FAKE_KUBECTL_DIR/docker.log"\nexit 1\n'
    )
    for tool in (kubectl, docker):
        tool.chmod(0o755)
    records = case.root / "kubectl"
    records.mkdir()
    (records / "answers.json").write_text(json.dumps(answers))
    (records / "services.json").write_text(json.dumps(services))
    if user is not None:
        (records / "user.json").write_text(json.dumps(user))
    environment = {
        "PATH": f"{bin_dir}{os.pathsep}{case.env['PATH']}",
        "FAKE_KUBECTL_DIR": str(records),
    }
    return environment, records


def _lines(path: Path) -> list:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _port_forwards(records: Path) -> list[list[str]]:
    return [
        args for args in _lines(records / "kubectl.jsonl") if "port-forward" in args
    ]


@pytest.fixture
def close_forwards(cli_case: CliCase):
    """End the detached forward processes a case leaves, as `canyonos stop` does: each
    one stops its kubectl once its record is gone."""
    yield
    forwards = cli_case.home / ".canyonos" / "forwards"
    for record in forwards.glob("*.json"):
        record.unlink()
    deadline = time.monotonic() + 15
    while list(forwards.glob("*.pid")) and time.monotonic() < deadline:
        time.sleep(0.2)


def _assert_forwarded_to_the_api(
    records: Path, namespace: str = "canyonos", service: str = "svc/canyonos-api"
) -> None:
    forwards = _port_forwards(records)
    assert forwards, _lines(records / "kubectl.jsonl")
    args = forwards[0]
    assert args[:2] == ["--context", "kind-e2e"], args
    assert args[2:6] == ["port-forward", "-n", namespace, service], args
    local, remote = args[6].split(":")
    assert remote == "8080", args
    # 8080 first; the next free one when something here holds it.
    assert int(local) >= 8080, args


def test_status_reaches_the_cluster_api_through_the_api_forward(
    cli_case: CliCase, close_forwards
):
    environment, records = _kubernetes_group(
        cli_case,
        {
            "GET": [
                404,
                {
                    "error": "workflow_groups.unknown_workflow_group",
                    "message": f'Workflow group "{WORKFLOW_GROUP_ID}" was not found',
                },
            ]
        },
    )

    result = cli_case.run_cli(["status", "--json"], env=environment, timeout=60)

    # 3: no deploy of this workflow group runs.
    assert result.returncode == 3, _said(result)
    report = json.loads(result.stdout)
    assert report["target"] == "kubernetes" and not report["running"], report
    # Where it deploys: the cluster kubectl reaches, and the group's namespace.
    assert report["kubernetes"] == {"context": "kind-e2e", "namespace": NAMESPACE}, (
        report
    )
    assert report["errors"] == [], report
    _assert_forwarded_to_the_api(records)
    assert _lines(records / "requests.jsonl") == [
        {
            "method": "GET",
            "path": f"/v1/workflow-groups/{WORKFLOW_GROUP_ID}",
            "authorization": f"Bearer {KUBE_TOKEN}",
        }
    ]


UNKNOWN_GROUP = {
    "GET": [
        404,
        {
            "error": "workflow_groups.unknown_workflow_group",
            "message": f'Workflow group "{WORKFLOW_GROUP_ID}" was not found',
        },
    ]
}


def test_a_cluster_on_an_older_chart_is_reached_by_its_old_names(
    cli_case: CliCase, close_forwards
):
    """A cluster whose chart is up to 0.2.4 runs the API as canyonos-dashboard-api and
    the dashboard as canyonos-dashboard-web, in canyonos-dashboard: the CLI still
    forwards to them."""
    environment, records = _kubernetes_group(
        cli_case, UNKNOWN_GROUP, services=OLDER_CHART_SERVICES
    )

    result = cli_case.run_cli(["status", "--json"], env=environment, timeout=60)

    assert result.returncode == 3, _said(result)
    _assert_forwarded_to_the_api(
        records, "canyonos-dashboard", "svc/canyonos-dashboard-api"
    )
    opened = cli_case.run_cli(["serve"], env=environment, timeout=60)
    assert opened.returncode == 0, _said(opened)
    assert any(
        args[2:6]
        == ["port-forward", "-n", "canyonos-dashboard", "svc/canyonos-dashboard-web"]
        for args in _port_forwards(records)
    ), _lines(records / "kubectl.jsonl")


def test_a_token_file_signs_in_with_the_token_in_it(cli_case: CliCase, close_forwards):
    # A pod's ServiceAccount, as a platform deploying from inside the cluster signs in.
    token_file = cli_case.root / "serviceaccount-token"
    token_file.write_text("e2e-file-token\n")
    environment, records = _kubernetes_group(
        cli_case, UNKNOWN_GROUP, user={"tokenFile": str(token_file)}
    )

    result = cli_case.run_cli(["status", "--json"], env=environment, timeout=60)

    assert result.returncode == 3, _said(result)
    _assert_forwarded_to_the_api(records)
    assert [r["authorization"] for r in _lines(records / "requests.jsonl")] == [
        "Bearer e2e-file-token"
    ]


def test_status_fails_on_an_unhealthy_part_and_says_how_to_fix_it(
    cli_case: CliCase, close_forwards
):
    healthy = {"name": "Redis", "ok": True, "detail": "ready", "fix": None}
    short = {
        "name": "Workflow agents",
        "ok": False,
        "detail": "Echo: 0 of 1 replicas ready",
        "fix": "run `canyonos logs <agent>` to see why",
    }
    health = f"GET /v1/workflow-groups/{WORKFLOW_GROUP_ID}/health"
    environment, _ = _kubernetes_group(
        cli_case,
        {
            "GET": [200, {**APPLIED, "endpoint": None, "agents": []}],
            health: [
                [200, {"ok": False, "checks": [healthy, short]}],
                [200, {"ok": False, "checks": [healthy, short]}],
                [200, {"ok": True, "checks": [healthy]}],
            ],
        },
    )

    shown = cli_case.run_cli(["status"], env=environment, timeout=60)
    as_json = cli_case.run_cli(["status", "--json"], env=environment, timeout=60)
    recovered = cli_case.run_cli(["status", "--json"], env=environment, timeout=60)

    assert shown.returncode == 1, _said(shown)
    assert short["detail"] in _said(shown) and short["fix"] in _said(shown)
    assert as_json.returncode == 1, _said(as_json)
    report = json.loads(as_json.stdout)
    assert report["running"] and report["checks"] == [healthy, short], report
    assert report["errors"] == ["Workflow agents: Echo: 0 of 1 replicas ready"], report
    assert recovered.returncode == 0 and json.loads(recovered.stdout)["ok"], _said(
        recovered
    )


def test_serve_forwards_the_clusters_dashboard_and_status_reports_it(
    cli_case: CliCase, close_forwards
):
    """`canyonos serve` on Kubernetes forwards the cluster's dashboard here and prints
    its URL (no terminal, so no browser): then `status --json` reports that forward as the deploy's `dashboard_url`."""
    health = f"GET /v1/workflow-groups/{WORKFLOW_GROUP_ID}/health"
    environment, records = _kubernetes_group(
        cli_case,
        {"GET": [200, APPLIED], health: [[200, {"ok": True, "checks": []}]]},
    )

    opened = cli_case.run_cli(["serve"], env=environment, timeout=60)

    assert opened.returncode == 0, _said(opened)
    [url] = [w for w in opened.stdout.split() if w.startswith("http://127.0.0.1:")]
    assert any("svc/canyonos-dashboard" in a for a in _port_forwards(records)), _lines(
        records / "kubectl.jsonl"
    )
    status = cli_case.run_cli(["status", "--json"], env=environment, timeout=60)
    assert json.loads(status.stdout)["dashboard_url"] == url.split("/login")[0], (
        status.stdout
    )


def test_serve_prints_a_link_that_signs_in_with_the_api_key(
    cli_case: CliCase, close_forwards
):
    environment, _ = _kubernetes_group(cli_case, {"GET": [200, APPLIED]})
    keyed = {**environment, "CANYONOS_API_KEY": API_KEY}

    result = cli_case.run_cli(["serve"], env=keyed, timeout=60)
    as_json = cli_case.run_cli(["serve", "--json"], env=keyed, timeout=60)

    assert result.returncode == 0, _said(result)
    link = urlsplit(result.stdout.strip())
    assert link.path == "/login" and not link.query, result.stdout
    assert link.fragment == f"key={quote(API_KEY, safe='')}", result.stdout
    assert API_KEY not in result.stderr, result.stderr
    assert json.loads(as_json.stdout)["dashboard_url"] == result.stdout.strip()


def test_serve_without_an_api_key_prints_the_bare_dashboard_url(
    cli_case: CliCase, close_forwards
):
    environment, _ = _kubernetes_group(cli_case, {"GET": [200, APPLIED]})

    result = cli_case.run_cli(["serve"], env=environment, timeout=60)

    assert result.returncode == 0, _said(result)
    link = urlsplit(result.stdout.strip())
    assert link.path in ("", "/") and not link.fragment, result.stdout


def test_a_deploy_without_serve_shows_the_clusters_dashboard_forward(
    cli_case: CliCase, close_forwards
):
    """`deploy --serve false` starts no dashboard. On Kubernetes its summary shows the
    cluster's dashboard once `canyonos serve` forwarded it here, not a dashboard on
    this machine's Docker, which the stand-in `docker` has none of."""
    environment, records = _kubernetes_group(
        cli_case, {"GET": [200, UP], "PUT": [200, UPLOADED]}
    )
    opened = cli_case.run_cli(["serve"], env=environment, timeout=60)
    assert opened.returncode == 0, _said(opened)
    [url] = [w for w in opened.stdout.split() if w.startswith("http://127.0.0.1:")]
    _workflow(cli_case.cwd / "alpha")

    result = cli_case.run_cli(
        ["deploy", "alpha", "--yes", "--serve", "false"], env=environment, timeout=90
    )

    said = _said(result)
    assert result.returncode == 0, said
    assert f"Dashboard {url.split('/login')[0]}" in said, said
    docker_log = records / "docker.log"
    docker_calls = docker_log.read_text().splitlines() if docker_log.exists() else []
    assert not [call for call in docker_calls if "compose" in call.split()], (
        docker_calls
    )


def test_status_names_a_cluster_on_another_release_by_its_code(
    cli_case: CliCase, close_forwards
):
    """A cluster whose CanyonOS API runs another release than this CLI: `status --json`
    says how to fix it and names the failure `version_mismatch`, so the desktop app can
    offer the upgrade."""
    environment, _ = _kubernetes_group(
        cli_case, {"GET": [200, {**APPLIED, "version": "0.0.1"}]}
    )

    result = cli_case.run_cli(["status", "--json"], env=environment, timeout=60)

    assert result.returncode == 1, _said(result)
    report = json.loads(result.stdout)
    assert report["failure_code"] == "version_mismatch", report
    assert "Upgrade the CanyonOS operator chart" in report["errors"][0], report


def test_status_names_a_cluster_without_canyonos_by_its_code(
    cli_case: CliCase, close_forwards
):
    """A cluster CanyonOS isn't installed on (made, but `provision local` stopped before
    installing it): `status --json` says so at once and names the failure
    `canyonos_missing`, so the desktop app can set it up."""
    environment, records = _kubernetes_group(cli_case, {"GET": [200, APPLIED]})
    (records / "no-api").write_text("")

    result = cli_case.run_cli(["status", "--json"], env=environment, timeout=20)

    assert result.returncode == 1, _said(result)
    report = json.loads(result.stdout)
    assert report["failure_code"] == "canyonos_missing", report
    assert "CanyonOS isn't installed on the cluster kind-e2e" in report["errors"][0], (
        report
    )


@pytest.mark.parametrize(
    "error",
    [
        'Error from server (NotFound): pods "canyonos-api-5d8f" not found',
        "error: unable to forward port because pod is not running. "
        "Current status=Pending",
    ],
    ids=["pod-replaced", "pod-starting"],
)
def test_status_waits_for_a_cluster_whose_api_pod_is_not_there_yet(
    cli_case: CliCase, close_forwards, error: str
):
    environment, records = _kubernetes_group(cli_case, UNKNOWN_GROUP)
    (records / "fails-once").write_text(error)

    result = cli_case.run_cli(["status", "--json"], env=environment, timeout=60)

    # 3: the API answered that no deploy of this workflow group runs.
    assert result.returncode == 3, _said(result)
    assert len(_port_forwards(records)) == 2


def test_a_context_without_a_token_fails_and_says_so(cli_case: CliCase):
    environment, records = _kubernetes_group(
        cli_case,
        UNKNOWN_GROUP,
        user={"client-certificate-data": "Y2VydA==", "client-key-data": "a2V5"},
    )

    result = cli_case.run_cli(["status", "--json"], env=environment, timeout=60)

    assert result.returncode == 1, _said(result)
    assert "signs in without a token" in _said(result), _said(result)
    assert _port_forwards(records) == []


@pytest.mark.parametrize(
    ("command", "step"),
    [("status", "config current-context"), ("query", "get svc/canyonos-api")],
)
def test_a_kubectl_that_hangs_fails_the_command_and_is_named(
    cli_case: CliCase, close_forwards, command: str, step: str
):
    environment, records = _kubernetes_group(cli_case, UNKNOWN_GROUP)
    (records / "hangs").write_text(step)
    environment |= short_waits(cli_case, "kubectl")

    result = cli_case.run_cli([command, "--json"], env=environment, timeout=60)

    assert result.returncode == 1, _said(result)
    report = json.loads(result.stdout)
    assert report["ok"] is False and report["code"] == "unreachable", report
    assert f"kubectl {step} timed out after 120s" in _said(result), report


@pytest.mark.parametrize("command", ["status", "query"])
def test_a_kubectl_that_is_no_program_fails_the_command_and_is_named(
    cli_case: CliCase, command: str
):
    environment, _ = _kubernetes_group(cli_case, UNKNOWN_GROUP)
    bin_dir = cli_case.root / "bin"
    (bin_dir / "kubectl").write_text("no program\n")
    environment["PATH"] = str(bin_dir)

    result = cli_case.run_cli([command, "--json"], env=environment, timeout=60)

    assert result.returncode == 1, _said(result)
    report = json.loads(result.stdout)
    assert report["ok"] is False and report["code"] == "tool_missing", report
    assert (
        "kubectl is not installed, not on PATH or can't run on this machine "
        "(Exec format error)" in _said(result)
    ), report


# On PATH and executable, but not a program.
JUNK_LOGIN_PLUGIN = "junk-login-plugin"


def _login_plugin(command: str) -> dict:
    """A kubeconfig user that signs in with the login plugin `command`, as `kubectl
    config view` shows it."""
    return {
        "exec": {
            "apiVersion": "client.authentication.k8s.io/v1",
            "command": command,
            "args": None,
            "env": None,
        }
    }


@pytest.mark.parametrize(
    ("user", "no_api", "code", "error"),
    [
        (None, True, "canyonos_missing", "CanyonOS isn't installed on the cluster"),
        (
            {"client-certificate-data": "Y2VydA==", "client-key-data": "a2V5"},
            False,
            "failed",
            "signs in without a token",
        ),
        (
            _login_plugin("e2e-login-plugin"),
            False,
            "tool_missing",
            "kubectl's login plugin e2e-login-plugin is not installed",
        ),
        (_login_plugin("/"), False, "tool_missing", "(Permission denied)"),
        (
            _login_plugin(JUNK_LOGIN_PLUGIN),
            False,
            "tool_missing",
            f"kubectl's login plugin {JUNK_LOGIN_PLUGIN} is not installed, not on PATH "
            "or can't run on this machine (Exec format error)",
        ),
    ],
    ids=[
        "no-canyonos",
        "no-token",
        "no-login-plugin",
        "login-plugin-is-a-folder",
        "login-plugin-is-no-program",
    ],
)
def test_test_json_reports_why_it_could_not_reach_the_cluster(
    cli_case: CliCase,
    close_forwards,
    user: dict | None,
    no_api: bool,
    code: str,
    error: str,
):
    """`canyonos query --json` that fails before it queries anything still prints one
    JSON object, with the failure's code: its own for a cluster without CanyonOS,
    `failed` for a kubectl context it can't sign in with, and `tool_missing` for one
    whose login plugin isn't installed or can't run."""
    environment, records = _kubernetes_group(cli_case, UNKNOWN_GROUP, user=user)
    junk = cli_case.root / "bin" / JUNK_LOGIN_PLUGIN
    junk.write_text("no program\n")
    junk.chmod(0o755)
    if no_api:
        (records / "no-api").write_text("")

    result = cli_case.run_cli(["query", "--json"], env=environment, timeout=20)

    assert result.returncode == 1, _said(result)
    report = json.loads(result.stdout)
    assert report["ok"] is False and report["code"] == code, report
    assert error in report["error"], report


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (
            503,
            {
                "error": "docker.disabled",
                "message": "This API runs without Docker: DOCKER_SOCKET is empty, so "
                "it drives no workflow group here",
            },
        ),
        (404, {"error": "not_found", "message": "Resource not found"}),
    ],
    ids=["docker-disabled", "no-v1-routes"],
)
def test_an_older_chart_api_names_the_chart_upgrade(
    cli_case: CliCase, close_forwards, status: int, body: dict
):
    environment, records = _kubernetes_group(cli_case, {"GET": [status, body]})

    result = cli_case.run_cli(["status", "--json"], env=environment, timeout=60)

    assert result.returncode == 1, _said(result)
    (error,) = json.loads(result.stdout)["errors"]
    assert UPGRADE in error, error
    assert body["message"] in error, error
    _assert_forwarded_to_the_api(records)


def test_stop_deletes_the_workflow_group_and_closes_the_forward(cli_case: CliCase):
    environment, records = _kubernetes_group(
        cli_case, {"DELETE": [200, {"workflow_group_id": WORKFLOW_GROUP_ID}]}
    )

    result = cli_case.run_cli(["stop"], env=environment, timeout=60)

    assert result.returncode == 0, _said(result)
    assert "Stopped" in _said(result), _said(result)
    _assert_forwarded_to_the_api(records)
    assert _lines(records / "requests.jsonl") == [
        {
            "method": "DELETE",
            "path": f"/v1/workflow-groups/{WORKFLOW_GROUP_ID}",
            "authorization": f"Bearer {KUBE_TOKEN}",
        }
    ]
    forwards = cli_case.home / ".canyonos" / "forwards"
    assert not list(forwards.glob("api.*")), list(forwards.iterdir())


def _workflow(folder: Path) -> None:
    """Write a workflow into `folder`: one agent, which sets none of its resources,
    its code, a test query and a `.env`."""
    (folder / "config").mkdir(parents=True)
    (folder / "config" / "workflow_config.yaml").write_text(MANIFEST)
    (folder / "config" / "test_query.txt").write_text("from the folder\n")
    (folder / "agents").mkdir()
    (folder / "agents" / "echo.py").write_text(CODE)
    (folder / ".env").write_text(WORKFLOW_ENV)


def _upload_path(records: Path, config: Path) -> Path:
    """Where the stand-in keeps the archive last uploaded for the workflow whose record
    keeps `config`. Uploads go by workflow_id, which the workflow group's `workflows:`
    keeps by the workflow's name."""
    group = yaml.safe_load((config.parent.parent / "workflow_group.yaml").read_text())
    workflow_id = group["workflows"][config.parent.name]["workflow_id"]
    return records / f"{workflow_id}.tar.gz"


def _uploaded(records: Path, config: Path) -> dict[str, str]:
    """Each file of the archive last uploaded for the workflow whose record keeps
    `config`, by its path in the archive. The archive is removed, so the next read
    shows a later upload or fails."""
    path = _upload_path(records, config)
    with tarfile.open(path) as archive:
        files = {
            member.name: archive.extractfile(member).read().decode()
            for member in archive.getmembers()
            if member.isfile()
        }
    path.unlink()
    return files


def test_a_deploy_names_an_env_file_that_is_not_utf_8(
    cli_case: CliCase, close_forwards
):
    environment, records = _kubernetes_group(
        cli_case, {"GET": [200, APPLIED], "PUT": [200, UPLOADED]}
    )
    _workflow(cli_case.cwd / "alpha")
    (cli_case.cwd / ".env").write_bytes(b"NAME=caf\xe9\n")

    result = cli_case.run_cli(
        ["deploy", "alpha", "--yes", "--detach", "--json"],
        env=environment,
        timeout=60,
    )

    assert result.returncode == 1, _said(result)
    report = json.loads(result.stdout)
    assert report["code"] == "invalid_input", report
    assert ".env is not UTF-8 text" in _said(result), report
    requests = _lines(records / "requests.jsonl")
    assert not [r for r in requests if r["method"] == "PUT"], requests


def test_a_deploy_uploads_the_config_the_workflow_group_s_record_keeps(
    cli_case: CliCase, close_forwards
):
    """A workflow's first deploy copies its folder's `config/` into the group's record;
    later uploads send that copy and warn of folder-only edits until a deploy of the
    folder copies them, and work once `config/` is gone; adding a workflow keeps it."""
    environment, records = _kubernetes_group(
        cli_case, {"GET": [200, APPLIED], "PUT": [200, UPLOADED]}
    )
    alpha, beta = cli_case.cwd / "alpha", cli_case.cwd / "beta"
    for folder in (alpha, beta):
        _workflow(folder)

    def run(*args: str) -> str:
        result = cli_case.run_cli(list(args), env=environment, timeout=60)
        assert result.returncode == 0, _said(result)
        return _said(result)

    first = run("deploy", "alpha", "--yes", "--detach")

    config = workflow_config_dir(cli_case, alpha)
    assert f"{config.parent.name}'s config now lives in {config}" in first, first
    assert (alpha / "config" / "workflow_config.yaml").read_text() == MANIFEST
    [echo] = yaml.safe_load((config / "workflow_config.yaml").read_text())["agents"]
    assert "replicas" not in echo and echo["resources"]["memory"] == 512, echo
    assert _uploaded(records, config) == {
        "agents/echo.py": CODE,
        "config/workflow_config.yaml": (config / "workflow_config.yaml").read_text(),
        "config/test_query.txt": "from the folder\n",
        ".env": WORKFLOW_ENV,
    }

    untouched = run("sync", "alpha")
    assert "changed since" not in " ".join(untouched.split()), untouched

    (config / "test_query.txt").write_text("from the record\n")
    (alpha / "config" / "test_query.txt").write_text("edited in the folder\n")
    (alpha / "config" / "llms.yaml").write_text("models: {}\n")
    synced = run("sync", "alpha")

    assert (
        f"{alpha / 'config'} changed since {config.parent.name} was first deployed, "
        f"so it is not deployed: {config} is"
    ) in " ".join(synced.split()), synced
    uploaded = _uploaded(records, config)
    assert uploaded["config/test_query.txt"] == "from the record\n", uploaded
    assert "config/llms.yaml" not in uploaded, uploaded
    assert not (config / "llms.yaml").exists()

    run("deploy", "alpha", "--yes", "--detach")

    uploaded = _uploaded(records, config)
    assert uploaded["config/test_query.txt"] == "edited in the folder\n", uploaded
    assert uploaded["config/llms.yaml"] == "models: {}\n", uploaded

    shutil.rmtree(alpha / "config")
    run("deploy", "alpha", "--yes", "--detach")

    uploaded = _uploaded(records, config)
    assert uploaded["config/test_query.txt"] == "edited in the folder\n", uploaded
    assert uploaded["agents/echo.py"] == CODE, uploaded

    record = config.parent.parent
    run("deploy", "--workflow-group", record.name, "beta", "--yes", "--detach")

    assert config.is_dir(), list(record.iterdir())
    kept = workflow_config_dir(cli_case, beta)
    assert kept.parent.parent == record, kept
    assert (
        _uploaded(records, kept)["config/workflow_config.yaml"]
        == (kept / "workflow_config.yaml").read_text()
    )


def test_a_deploy_hands_the_cluster_the_hash_of_the_workflow_group_s_key(
    cli_case: CliCase, close_forwards
):
    """`--api-key` keeps the key in the workflow group's record and the deploy hands the
    cluster's API only its SHA-256, signed in with the Kubernetes login, never the key;
    a redeploy keeps it, and `--no-api-key` hands an empty hash and removes it."""
    environment, records = _kubernetes_group(
        cli_case, {"GET": [200, APPLIED], "PUT": [200, UPLOADED]}
    )
    _workflow(cli_case.cwd / "alpha")
    key = "e2e-kubernetes-group-key"

    def deployed_hashes(*args: str) -> list:
        (records / "requests.jsonl").unlink(missing_ok=True)
        result = cli_case.run_cli(
            ["deploy", "alpha", "--yes", "--detach", *args], env=environment, timeout=60
        )
        said = _said(result)
        assert result.returncode == 0, said
        assert key not in result.stdout + result.stderr, said
        requests = _lines(records / "requests.jsonl")
        assert {request["authorization"] for request in requests} == {
            f"Bearer {KUBE_TOKEN}"
        }, requests
        return [
            request["body"]["api_key_hash"]
            for request in requests
            if request["method"] == "PUT" and "api_key_hash" in request.get("body", {})
        ]

    assert deployed_hashes("--api-key", key) == [
        hashlib.sha256(key.encode()).hexdigest()
    ]
    record = workflow_config_dir(cli_case, cli_case.cwd / "alpha").parent.parent
    assert (record / "api_key").read_text().strip() == key
    assert deployed_hashes() == [hashlib.sha256(key.encode()).hexdigest()]
    assert deployed_hashes("--no-api-key") == [""]
    assert not (record / "api_key").exists()


def test_a_deploy_leaves_local_files_out_of_the_upload(
    cli_case: CliCase, close_forwards
):
    """A deploy uploads neither git history, a virtualenv, installed packages nor
    bytecode, at any depth, nor any `.env*` file but the workflow's own `.env`, and the
    `.env.example` beside it, in the folder or in the config its record keeps, whatever
    the case of their names; the workflow's code, its `.env` and the record's config
    still arrive."""
    environment, records = _kubernetes_group(
        cli_case, {"GET": [200, APPLIED], "PUT": [200, UPLOADED]}
    )
    alpha = cli_case.cwd / "alpha"
    _workflow(alpha)
    local_files = {
        ".git/HEAD": "ref: refs/heads/main\n",
        ".venv/pyvenv.cfg": "home = /usr/bin\n",
        "node_modules/left-pad/index.js": "module.exports = 1;\n",
        "agents/__pycache__/echo.cpython-312.pyc": "bytecode\n",
        "sub/lib/__pycache__/util.cpython-312.pyc": "bytecode\n",
        ".env.local": "API_KEY=from-env-local\n",
        "sub/.env": "API_KEY=from-sub-env\n",
        ".ENV.prod": "API_KEY=from-env-prod\n",
        "sub/__PyCache__/mod.cpython-312.pyc": "bytecode\n",
        # Copied into the record by the first deploy, as the folder's config/ is.
        "config/__pycache__/hook.cpython-312.pyc": "bytecode\n",
        "config/.env.local": "API_KEY=from-config-env\n",
    }
    for relative, text in local_files.items():
        (alpha / relative).parent.mkdir(parents=True, exist_ok=True)
        (alpha / relative).write_text(text)
    (alpha / "sub" / "lib" / "util.py").write_text(CODE)
    (alpha / ".env.example").write_text("ECHO_GREETING=\n")

    result = cli_case.run_cli(
        ["deploy", "alpha", "--yes", "--detach"], env=environment, timeout=60
    )

    assert result.returncode == 0, _said(result)
    config = workflow_config_dir(cli_case, alpha)
    assert (config / "__pycache__").is_dir(), list(config.iterdir())
    with tarfile.open(_upload_path(records, config)) as archive:
        paths = archive.getnames()
    left_out = (".git", ".venv", "node_modules", "__pycache__")
    assert not [
        path
        for path in paths
        if any(part.casefold() in left_out for part in path.split("/"))
        or (
            path.rsplit("/", 1)[-1].casefold().startswith(".env")
            and path not in (".env", ".env.example")
        )
    ], paths
    uploaded = _uploaded(records, config)
    assert uploaded == {
        "agents/echo.py": CODE,
        "sub/lib/util.py": CODE,
        "config/workflow_config.yaml": (config / "workflow_config.yaml").read_text(),
        "config/test_query.txt": "from the folder\n",
        ".env": WORKFLOW_ENV,
        ".env.example": "ECHO_GREETING=\n",
    }, uploaded


def test_a_deploy_that_is_up_waits_for_its_endpoint(cli_case: CliCase, close_forwards):
    """The CanyonOS API reads a deploy's endpoint from its Redis only once the deploy is
    up, and that first read can fail. A deploy whose first `up` status has no endpoint
    and names why polls on until one has it, and prints that endpoint, not a warning
    that it could not be read: its URLs, which name the API's in-cluster Service, on
    this machine's one forward to the API, as no workflow group has a Service of its
    own to forward."""
    status_path = f"/v1/workflow-groups/{WORKFLOW_GROUP_ID}"
    unread = {
        **UP,
        "endpoint": None,
        "errors": [
            "Could not read the deploy's state in Redis: The running controller "
            "could not be reached"
        ],
    }
    in_cluster = "http://canyonos-api.canyonos.svc:8080"
    endpoint = {
        "routes": [
            {
                "workflow": "alpha",
                "workflow_id": "alpha",
                "agent": "Echo",
                "method": "POST",
                "arguments": ["query"],
                "url": f"{in_cluster}/alpha",
            }
        ],
        "webhooks": [],
        "status_url": f"{in_cluster}/status",
    }
    environment, records = _kubernetes_group(
        cli_case,
        {
            "GET": [200, unread],
            "PUT": [200, UPLOADED],
            f"GET {status_path}": [
                [200, unread],
                [200, unread],
                [200, unread],
                [200, {**unread, "endpoint": endpoint, "errors": []}],
            ],
        },
    )
    _workflow(cli_case.cwd / "alpha")

    result = cli_case.run_cli(
        ["deploy", "alpha", "--yes", "--serve", "false"], env=environment, timeout=90
    )

    said = _said(result)
    assert result.returncode == 0, said
    assert "Could not read the running workflow group's endpoint" not in said, said
    requests = _lines(records / "requests.jsonl")
    reads = [
        request
        for request in requests
        if request["method"] == "GET" and request["path"].split("?")[0] == status_path
    ]
    assert len(reads) >= 4, reads
    forwarded = [args[-2:] for args in _port_forwards(records)]
    assert forwarded and all(
        service == "svc/canyonos-api" and ports.endswith(":8080")
        for service, ports in forwarded
    ), forwarded
    api = json.loads(
        (cli_case.home / ".canyonos" / "forwards" / "api.json").read_text()
    )
    local = f"http://127.0.0.1:{api['port']}"
    assert f"{local}/alpha -H" in said, said
    assert f"{local}/status/<request_id>" in said, said
    assert in_cluster not in said, said


def _applied(action: str, steps: list[str]) -> dict:
    """The status that answers a sync: its upload applied by `action`, the deploy still
    starting with `steps` finished."""
    last_apply = {"ok": True, "action": action, "error": None, "code": None}
    return {**UP, "phase": "starting", "steps": steps, "last_apply": last_apply}


def _steps_shown(result: subprocess.CompletedProcess[str]) -> list[str]:
    """The finished steps the command showed, in order, each as often as it did."""
    return re.findall(r"Redis ready|Build complete|\d agent\(s\) ready", _said(result))


@pytest.mark.parametrize(
    ("before", "answered", "up", "shown"),
    [
        pytest.param(
            UNKNOWN_GROUP["GET"],
            _applied("start", ["Redis ready"]),
            ["Redis ready", "1 agent(s) ready"],
            ["Redis ready", "1 agent(s) ready"],
            id="first-deploy",
        ),
        pytest.param(
            [200, {**UP, "phase": "failed", "steps": ["Redis ready"]}],
            _applied("start", ["Redis ready"]),
            ["Redis ready", "1 agent(s) ready"],
            ["Redis ready", "1 agent(s) ready"],
            id="deploy-while-a-failed-one-stops",
        ),
        pytest.param(
            [200, {**UP, "running": False, "version": "0.0.1"}],
            _applied("start", ["Redis ready"]),
            ["Redis ready", "1 agent(s) ready"],
            ["Redis ready", "1 agent(s) ready"],
            id="deploy-after-another-releases",
        ),
        pytest.param(
            [200, {**UP, "steps": ["Redis ready", "1 agent(s) ready"]}],
            _applied("restart", ["Redis ready", "1 agent(s) ready", "Build complete"]),
            ["Redis ready", "1 agent(s) ready", "Build complete", "2 agent(s) ready"],
            ["Build complete", "2 agent(s) ready"],
            id="redeploy-that-keeps-its-steps",
        ),
        pytest.param(
            [200, UP],
            _applied("restart", ["Build complete"]),
            ["Build complete", "2 agent(s) ready"],
            ["Build complete", "2 agent(s) ready"],
            id="redeploy-that-starts-its-steps-over",
        ),
    ],
)
def test_a_deploy_shows_each_step_finished_since_it_started(
    cli_case: CliCase,
    close_forwards,
    before: list,
    answered: dict,
    up: list[str],
    shown: list[str],
):
    """A step that finishes before the sync answers is shown too; one that an earlier
    deploy already showed is not shown again."""
    environment, _ = _kubernetes_group(
        cli_case,
        {
            "GET": [200, UP],
            "PUT": [200, UPLOADED],
            f"GET /v1/workflow-groups/{WORKFLOW_GROUP_ID}": [
                before,
                [200, answered],
                [200, {**UP, "steps": up}],
            ],
        },
    )
    _workflow(cli_case.cwd / "alpha")

    result = cli_case.run_cli(
        ["deploy", "alpha", "--yes", "--serve", "false"], env=environment, timeout=90
    )

    assert result.returncode == 0, _said(result)
    assert _steps_shown(result) == shown, _said(result)


def test_a_sync_shows_each_step_finished_since_it_started(
    cli_case: CliCase, close_forwards
):
    """`canyonos sync` of a workflow group whose deploy ended starts it again, and shows
    the steps that finish before the upload is applied too."""
    status = f"GET /v1/workflow-groups/{WORKFLOW_GROUP_ID}"
    ended = {**UP, "running": False, "phase": "failed", "steps": ["Redis ready"]}
    answers = {
        "GET": [200, UP],
        "PUT": [200, UPLOADED],
        status: [[200, UP]],
    }
    environment, records = _kubernetes_group(cli_case, answers)
    _workflow(cli_case.cwd / "alpha")
    deployed = cli_case.run_cli(
        ["deploy", "alpha", "--yes", "--detach"], env=environment, timeout=60
    )
    assert deployed.returncode == 0, _said(deployed)
    answers[status] = [
        [200, ended],
        [200, ended],
        [200, _applied("start", ["Redis ready"])],
        [200, {**UP, "steps": ["Redis ready", "1 agent(s) ready"]}],
    ]
    (records / "answers.json").write_text(json.dumps(answers))
    (records / "answered.json").unlink()

    result = cli_case.run_cli(["sync", "alpha"], env=environment, timeout=60)

    assert result.returncode == 0, _said(result)
    assert _steps_shown(result) == ["Redis ready", "1 agent(s) ready"], _said(result)


def test_test_polls_through_a_503_and_stops_at_an_http_error(
    cli_case: CliCase, close_forwards
):
    """`canyonos query` reads its request's status again after a 503, as while the API's
    database is not ready, and stops at once at an HTTP error other than 502, 503 or
    504, such as a 401, naming it. Each read sends the workflow group's key."""
    in_cluster = "http://canyonos-api.canyonos.svc:8080"
    endpoint = {
        "routes": [
            {
                "workflow": "alpha",
                "workflow_id": "alpha",
                "agent": "Echo",
                "method": "POST",
                "arguments": ["query"],
                "url": f"{in_cluster}/alpha",
            }
        ],
        "webhooks": [],
        "status_url": f"{in_cluster}/status",
    }
    environment, records = _kubernetes_group(
        cli_case,
        {
            "GET": [200, {**APPLIED, "endpoint": endpoint}],
            f"GET /v1/workflow-groups/{WORKFLOW_GROUP_ID}/workflows": [
                [200, {"workflows": [{"name": "alpha", "test_query": "hi"}]}]
            ],
            "POST /alpha": [[202, {"request_id": "r-1"}]],
            "GET /status/r-1": [
                [
                    503,
                    {
                        "error": "The CanyonOS API's database is not ready yet; "
                        "try again shortly.",
                        "error_name": "database.unavailable",
                    },
                ],
                [401, {"error": "Invalid API key", "error_name": "auth.invalid_key"}],
            ],
        },
    )

    result = cli_case.run_cli(
        ["query", "--json", "--timeout", "30"],
        env={**environment, "CANYONOS_API_KEY": "e2e-key"},
        timeout=90,
    )

    assert result.returncode == 1, _said(result)
    error = json.loads(result.stdout)["error"]
    assert error.startswith("Could not read the request's status at http://127.0.0.1:")
    assert error.endswith("/status/r-1: Invalid API key"), error
    reads = [
        request["authorization"]
        for request in _lines(records / "requests.jsonl")
        if request["path"] == "/status/r-1"
    ]
    assert reads == ["Bearer e2e-key"] * 2, reads


@pytest.mark.parametrize("command", [["query"], ["config", "rotate-redis-password"]])
def test_an_unexpected_api_error_is_shown_with_the_command_that_reports_it(
    cli_case: CliCase, close_forwards, command: list[str]
):
    """The `canyonos feedback` command the CanyonOS API's 500 ends with is shown whole
    on a line of its own, and is the `feedback_command` of `--json`."""
    in_cluster = "http://canyonos-api.canyonos.svc:8080"
    route = {
        "workflow": "alpha",
        "agent": "Echo",
        "method": "run",
        "arguments": ["query"],
        "url": f"{in_cluster}/alpha",
    }
    endpoint = {
        "routes": [route],
        "webhooks": [],
        "status_url": f"{in_cluster}/status",
    }
    report_it = "canyonos feedback 'CanyonOS API error on POST /x, request ID r-500'"
    unexpected = {
        "error": "internal_error",
        "message": f"The CanyonOS API hit an unexpected error. Try again:\n\n{report_it}",
        "request_id": "r-500",
    }
    environment, _ = _kubernetes_group(
        cli_case,
        {
            "GET": [200, {**APPLIED, "endpoint": endpoint}],
            f"GET /v1/workflow-groups/{WORKFLOW_GROUP_ID}/workflows": [
                [200, {"workflows": []}]
            ],
            "POST": [500, unexpected],
        },
    )

    text = cli_case.run_cli(command, env=environment, timeout=60)
    as_json = cli_case.run_cli([*command, "--json"], env=environment, timeout=60)

    assert text.returncode == as_json.returncode == 1, _said(text)
    assert "The CanyonOS API hit an unexpected error" in _said(text), _said(text)
    assert report_it in (text.stdout + text.stderr).splitlines(), _said(text)
    report = json.loads(as_json.stdout)
    assert report["ok"] is False and report["feedback_command"] == report_it, report


def test_config_rotate_redis_password_asks_the_api_and_waits(
    cli_case: CliCase, close_forwards
):
    rotated = {"requested": "r-1", "state": "rotated", "message": None}
    environment, records = _kubernetes_group(
        cli_case,
        {
            "GET": [200, {**APPLIED, "redis_password_rotation": rotated}],
            "POST": [200, {**rotated, "state": "rotating"}],
        },
    )

    result = cli_case.run_cli(
        ["config", "rotate-redis-password", "--json"], env=environment, timeout=60
    )

    assert result.returncode == 0, _said(result)
    assert json.loads(result.stdout)["ok"], _said(result)
    assert [
        request["path"]
        for request in _lines(records / "requests.jsonl")
        if request["method"] == "POST"
    ] == [f"/v1/workflow-groups/{WORKFLOW_GROUP_ID}/redis-password/rotate"]


def test_query_sends_a_body_as_it_is_to_one_route(cli_case: CliCase, close_forwards):
    """A prompt goes to every route, a JSON body to one: the one `--route` names, which
    it has to when there are several."""
    in_cluster = "http://canyonos-api.canyonos.svc:8080"
    endpoint = {
        "routes": [
            {
                "workflow": name,
                "agent": "Trip",
                "method": "plan",
                "arguments": ["city", "days"],
                "url": f"{in_cluster}/{name}",
            }
            for name in ("alpha", "beta")
        ],
        "webhooks": [],
        "status_url": f"{in_cluster}/status",
    }
    environment, records = _kubernetes_group(
        cli_case,
        {
            "GET": [200, {**APPLIED, "endpoint": endpoint}],
            f"GET /v1/workflow-groups/{WORKFLOW_GROUP_ID}/workflows": [
                [200, {"workflows": []}]
            ],
            "POST /beta": [[202, {"request_id": "r-1"}]],
            "GET /status/r-1": [[200, {"status": "done", "result": "sunny"}]],
        },
    )
    body = {"city": "Paris", "days": 3}
    command = ["query", "--body", json.dumps(body), "--json"]

    unnamed = cli_case.run_cli(command, env=environment, timeout=60)
    unknown = cli_case.run_cli(
        [*command, "--route", "gamma/Trip/plan"], env=environment, timeout=60
    )
    sent = cli_case.run_cli(
        [*command, "--route", "beta/Trip/plan"], env=environment, timeout=60
    )

    assert json.loads(unnamed.stdout)["code"] == "ambiguous", _said(unnamed)
    assert "alpha/Trip/plan, beta/Trip/plan" in _said(unnamed), _said(unnamed)
    assert json.loads(unknown.stdout)["code"] == "not_found", _said(unknown)
    assert sent.returncode == 0, _said(sent)
    [answered] = json.loads(sent.stdout)["results"]
    assert answered["result"] == "sunny" and answered["url"].endswith("/beta"), answered
    posted = [
        request
        for request in _lines(records / "requests.jsonl")
        if request["method"] == "POST"
    ]
    assert [(r["path"], r["body"]) for r in posted] == [("/beta", body)], posted


def test_query_s_box_starts_every_line_of_a_value_in_the_same_column(
    cli_case: CliCase, close_forwards
):
    """In a terminal, a query's and an answer's later lines, and the rest of a line too
    long for the box, start under the value's first line, not under its label."""
    in_cluster = "http://canyonos-api.canyonos.svc:8080"
    endpoint = {
        "routes": [{"arguments": ["query"], "url": f"{in_cluster}/alpha"}],
        "webhooks": [],
        "status_url": f"{in_cluster}/status",
    }
    answer = {"status": "done", "result": {"adds_code": True}}
    environment, _ = _kubernetes_group(
        cli_case,
        {
            "GET": [200, {**APPLIED, "endpoint": endpoint}],
            "POST /alpha": [[202, {"request_id": "r-1"}]],
            "GET /status/r-1": [[200, answer]],
        },
    )

    child = cli_case.spawn_cli(
        ["query", f"Add retry\n+{'x' * 70}"], env=environment, timeout=60
    ).child
    child.expect(pexpect.EOF)

    shown = ANSI.sub("", child.before)
    box = [line.strip("│")[4:].rstrip() for line in shown.splitlines()]
    assert "Input      Add retry" in box and "Output     {" in box, shown
    sent, answered = box.index("Input      Add retry"), box.index("Output     {")
    assert box[sent + 1 : sent + 3] == [
        f"           +{'x' * 58}",
        f"           {'x' * 12}",
    ], shown
    assert box[answered + 1 : answered + 3] == [
        '             "adds_code": true',
        "           }",
    ], shown


def test_stop_in_a_workflow_folder_reaches_its_workflow_group_s_cluster(
    cli_case: CliCase,
):
    """Run from the workflow folder of a recorded `target: kubernetes` workflow group,
    `stop` reads the record's target and stops it on the cluster, not on Docker."""
    environment, records = _kubernetes_group(
        cli_case, {"DELETE": [200, {"workflow_group_id": WORKFLOW_GROUP_ID}]}
    )
    seed = cli_case.cwd / "workflow_group.yaml"
    folder = cli_case.cwd / "echo"
    folder.mkdir()
    record = (
        cli_case.home / ".canyonos" / "workflows" / f"group-{WORKFLOW_GROUP_ID[:8]}"
    )
    record.mkdir(parents=True)
    workflows = f"workflows:\n  echo-1a2b3c4d:\n    path: {folder}\n"
    (record / "workflow_group.yaml").write_text(seed.read_text() + workflows)
    seed.unlink()

    result = cli_case.run_cli(["stop"], env=environment, cwd=folder, timeout=60)

    assert result.returncode == 0, _said(result)
    assert [request["method"] for request in _lines(records / "requests.jsonl")] == [
        "DELETE"
    ], _said(result)


def _router(records: Path) -> tuple[ThreadingHTTPServer, list]:
    """Capture each router POST and the cluster API requests that preceded it."""
    received = []

    class Router(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            sent = _lines(records / "requests.jsonl")
            received.append((self.path, body, sent))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Router)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, received


def test_deploy_registers_the_workflow_group_with_its_router_once_listed(
    cli_case: CliCase, close_forwards
):
    """A detached Kubernetes deploy registers only after the API lists the group."""
    environment, records = _kubernetes_group(
        cli_case,
        {
            "GET": [200, APPLIED],
            "PUT": [200, UPLOADED],
            "GET /v1/workflows": [
                [200, []],
                [200, [{"workflow_group_id": WORKFLOW_GROUP_ID}]],
            ],
        },
    )
    router, received = _router(records)
    workflow = cli_case.cwd / "echo"
    _workflow(workflow)
    with (workflow / "config" / "workflow_config.yaml").open("a") as config:
        config.write(f"router:\n  url: http://127.0.0.1:{router.server_port}\n")
    try:
        result = cli_case.run_cli(
            ["deploy", "echo", "--yes", "--detach", "--api-key", "e2e-key"],
            env=environment,
            timeout=120,
        )
    finally:
        router.shutdown()

    [(path, body, sent)] = received
    assert (path, body) == (
        "/register",
        {
            "workflow_group_id": WORKFLOW_GROUP_ID,
            "api_key": "e2e-key",
            "api_url": "http://canyonos-api.canyonos.svc:8080",
        },
    ), _said(result)
    assert any(request["method"] == "PUT" for request in sent), sent
    assert [
        request["authorization"]
        for request in sent
        if (request["method"], request["path"]) == ("GET", "/v1/workflows")
    ] == ["Bearer e2e-key"] * 2


def test_stop_unregisters_the_workflow_group_from_its_router_first(cli_case: CliCase):
    """`canyonos stop` unregisters the workflow group from each router its record's
    workflows name, with the workflow group's key, and has the router's answer, before
    it asks the cluster to delete it."""
    environment, records = _kubernetes_group(
        cli_case, {"DELETE": [200, {"workflow_group_id": WORKFLOW_GROUP_ID}]}
    )
    router, received = _router(records)
    seed = cli_case.cwd / "workflow_group.yaml"
    folder = cli_case.cwd / "echo"
    folder.mkdir()
    record = (
        cli_case.home / ".canyonos" / "workflows" / f"group-{WORKFLOW_GROUP_ID[:8]}"
    )
    (record / "echo-1a2b3c4d" / "config").mkdir(parents=True)
    workflows = f"workflows:\n  echo-1a2b3c4d:\n    path: {folder}\n"
    (record / "workflow_group.yaml").write_text(seed.read_text() + workflows)
    (record / "echo-1a2b3c4d" / "config" / "workflow_config.yaml").write_text(
        f"router:\n  url: http://127.0.0.1:{router.server_port}\n"
    )
    (record / "api_key").write_text("e2e-key\n")
    seed.unlink()
    try:
        result = cli_case.run_cli(["stop"], env=environment, cwd=folder, timeout=60)
    finally:
        router.shutdown()

    assert result.returncode == 0, _said(result)
    assert received == [
        (
            "/unregister",
            {"workflow_group_id": WORKFLOW_GROUP_ID, "api_key": "e2e-key"},
            [],
        )
    ], _said(result)
    assert [request["method"] for request in _lines(records / "requests.jsonl")] == [
        "DELETE"
    ]


OTHER_WORKFLOW_GROUP_ID = "6d2e3f4a-5b6c-4d7e-8f9a-0b1c2d3e4f5a"


def _record(case: CliCase, name: str, config: str) -> None:
    """Write the record of workflow group `name`, its `workflow_group.yaml` reading
    `config`, and leave the case's folder without one, so only names reach it."""
    record = case.home / ".canyonos" / "workflows" / name
    record.mkdir(parents=True)
    (record / "workflow_group.yaml").write_text(config)
    (case.cwd / "workflow_group.yaml").unlink(missing_ok=True)


def _cluster_record(case: CliCase, name: str, workflow_group_id: str) -> None:
    _record(
        case,
        name,
        f"workflow_group_id: {workflow_group_id}\n"
        "target: kubernetes\n"
        f"kubernetes:\n  namespace: {NAMESPACE}\n  registry: localhost:5001\n",
    )


def _deleted(records: Path) -> list[str]:
    return [
        request["path"]
        for request in _lines(records / "requests.jsonl")
        if request["method"] == "DELETE"
    ]


def test_stop_by_name_lists_every_cluster_workflow_group_it_stopped(
    cli_case: CliCase,
):
    environment, records = _kubernetes_group(
        cli_case, {"DELETE": [200, {"workflow_group_id": WORKFLOW_GROUP_ID}]}
    )
    _cluster_record(cli_case, f"alpha-{WORKFLOW_GROUP_ID[:8]}", WORKFLOW_GROUP_ID)
    _cluster_record(
        cli_case, f"beta-{OTHER_WORKFLOW_GROUP_ID[:8]}", OTHER_WORKFLOW_GROUP_ID
    )

    result = cli_case.run_cli(
        ["stop", "alpha", "beta", "--json"], env=environment, timeout=60
    )

    assert result.returncode == 0, _said(result)
    assert json.loads(result.stdout)["workflow_groups"] == [
        f"alpha-{WORKFLOW_GROUP_ID[:8]}",
        f"beta-{OTHER_WORKFLOW_GROUP_ID[:8]}",
    ], result.stdout
    assert len(_deleted(records)) == 2, _deleted(records)


def test_stop_by_name_stops_the_others_when_one_names_no_known_target(
    cli_case: CliCase,
):
    """A record whose `target:` CanyonOS doesn't know is stopped on this machine: here
    it isn't deployed, which is reported, and the cluster workflow group named after it
    is still stopped."""
    environment, records = _kubernetes_group(
        cli_case, {"DELETE": [200, {"workflow_group_id": WORKFLOW_GROUP_ID}]}
    )
    _record(
        cli_case,
        f"odd-{OTHER_WORKFLOW_GROUP_ID[:8]}",
        f"workflow_group_id: {OTHER_WORKFLOW_GROUP_ID}\ntarget: elsewhere\n",
    )
    _cluster_record(cli_case, f"alpha-{WORKFLOW_GROUP_ID[:8]}", WORKFLOW_GROUP_ID)

    result = cli_case.run_cli(
        ["stop", "odd", "alpha", "--json"], env=environment, timeout=60
    )

    assert result.returncode == 1, _said(result)
    report = json.loads(result.stdout)
    assert report["errors"] == [
        f"odd-{OTHER_WORKFLOW_GROUP_ID[:8]} is not deployed, so there is nothing to "
        "stop."
    ], report
    assert _deleted(records) == [f"/v1/workflow-groups/{WORKFLOW_GROUP_ID}"]


def test_stop_by_name_goes_on_when_a_cluster_stop_fails(cli_case: CliCase):
    failing = f"/v1/workflow-groups/{OTHER_WORKFLOW_GROUP_ID}"
    environment, records = _kubernetes_group(
        cli_case,
        {
            "DELETE": [200, {"workflow_group_id": WORKFLOW_GROUP_ID}],
            f"DELETE {failing}": [
                [500, {"error": "internal", "message": "the operator is down"}]
            ],
        },
    )
    _cluster_record(
        cli_case, f"beta-{OTHER_WORKFLOW_GROUP_ID[:8]}", OTHER_WORKFLOW_GROUP_ID
    )
    _cluster_record(cli_case, f"alpha-{WORKFLOW_GROUP_ID[:8]}", WORKFLOW_GROUP_ID)

    result = cli_case.run_cli(
        ["stop", "beta", "alpha", "--json"], env=environment, timeout=60
    )

    assert result.returncode == 1, _said(result)
    report = json.loads(result.stdout)
    assert "the operator is down" in " ".join(report["errors"]), report
    assert _deleted(records) == [failing, f"/v1/workflow-groups/{WORKFLOW_GROUP_ID}"]


def test_each_workflow_s_agents_get_the_group_s_env_under_their_own(tmp_path: Path):
    """The Secret a workflow's agents read holds the group's `.env` too, with the
    workflow's own `.env` winning where both set a key."""
    from canyonos_core.kubernetes.commands import kubernetes_plan

    (tmp_path / "workflow_group.yaml").write_text(
        f"workflow_group_id: {WORKFLOW_GROUP_ID}\n"
        "target: kubernetes\n"
        f"kubernetes:\n  namespace: {NAMESPACE}\n  registry: localhost:5001\n"
    )
    (tmp_path / ".env").write_text("SHARED=group\nGREETING=from-group\n")
    example = Path(__file__).parents[4] / "examples" / "helloworld" / "helloworld"
    shutil.copytree(example, tmp_path / "hello")
    (tmp_path / "hello" / ".env").write_text("GREETING=hi\n")

    secrets = kubernetes_plan(str(tmp_path), "team")["secrets"]

    assert secrets["team-hello-env"] == {"SHARED": "group", "GREETING": "hi"}
    assert secrets["team-env"] == {"SHARED": "group", "GREETING": "from-group"}


WEBHOOK_MANIFEST = """\
agents:
  - name: Echo
    entrypoint: agents/echo.py
    functions:
      - name: on_github
        arguments:
          - name: event
            type: dict
        returns:
          type: dict
endpoint:
  routes:
    - agent: Echo
      method: on_github
  webhooks:
    github: Echo.on_github
"""


@pytest.mark.parametrize("env_secret", [True, False])
def test_an_upload_with_a_webhook_needs_its_secret_only_without_an_env_secret(
    tmp_path: Path, env_secret: bool
):
    """With the keys in `kubernetes.env_secret`, the upload check can't read the
    webhook's secret and leaves it to the in-cluster build, which can."""
    from canyonos_core.workspace_jobs import CommandError, put_workflow

    secret_line = "  env_secret: team-keys\n" if env_secret else ""
    (tmp_path / "workflow_group.yaml").write_text(
        "target: kubernetes\n"
        f"kubernetes:\n  namespace: {NAMESPACE}\n  registry: localhost:5001\n"
        + secret_line
    )
    workflow = tmp_path / "upload"
    (workflow / "agents").mkdir(parents=True)
    (workflow / "agents" / "echo.py").write_text(
        "class Echo:\n    def on_github(self, event: dict) -> dict:\n        return event\n"
    )
    (workflow / "config").mkdir()
    (workflow / "config" / "workflow_config.yaml").write_text(WEBHOOK_MANIFEST)
    archive = tmp_path / "hook.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for file in workflow.rglob("*.*"):
            tar.add(file, arcname=str(file.relative_to(workflow)))

    if env_secret:
        put_workflow(str(tmp_path), "hook", str(archive))
        assert (tmp_path / "hook" / "agents" / "echo.py").is_file()
    else:
        with pytest.raises(CommandError) as refused:
            put_workflow(str(tmp_path), "hook", str(archive))
        assert "GITHUB_WEBHOOK_SECRET" in " ".join(refused.value.fields["findings"])
