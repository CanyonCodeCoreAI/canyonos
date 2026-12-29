# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The commands of a `target: venv` workflow group start the CanyonOS API from this
checkout and reach it through the installed command, each case in its own HOME. Stand-in
`redis-server`, `bun` (serving the API on `$PORT`) and `docker` replace real ones."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from .harness import CliCase, workflow_group_record

WORKFLOW_GROUP_ID = "6d2e3f4a-5b6c-4d7e-8f9a-0b1c2d3e4f5a"
DATABASE_URL = "postgresql://canyonos:canyonos@127.0.0.1:5432/canyonos"
KEY = "e2e-venv-group-key"
TOOLS = ("redis-server", "bun")
MANIFEST = "agents:\n  - name: Echo\n    entrypoint: agents/echo.py\n"
CODE = "class Echo:\n    pass\n"
FAKE_BUN = """\
import json, os, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

here = %(records)r
with open(os.path.join(here, "bun.jsonl"), "a") as log:
    log.write(json.dumps(
        {"argv": sys.argv[1:], "cwd": os.getcwd(), "env": dict(os.environ)}
    ) + "\\n")
# What the API answers a deploy or sync: the upload is applied as a reload, and the
# deploy runs with one route.
APPLIED = {
    "running": True,
    "phase": "up",
    "generation": 1,
    "applied_generation": 1,
    "last_apply": {"ok": True, "action": "reload", "error": None, "code": None},
    "workflows": [],
    "endpoint": {
        "routes": [
            {
                "url": "http://127.0.0.1:8080/v1/workflow-groups/g/workflows/w",
                "arguments": ["query"],
            }
        ],
        "webhooks": [],
        "status_url": "http://127.0.0.1:8080/v1/workflow-groups/g/workflows/w",
    },
}


class Api(BaseHTTPRequestHandler):
    def answer(self):
        length = int(self.headers.get("Content-Length") or 0)
        upload = self.rfile.read(length) if length else b""
        request = {"method": self.command, "path": self.path}
        if self.headers.get("Content-Type") == "application/json" and upload:
            request["body"] = json.loads(upload)
        if self.path in ("/v1/readyz", "/v1/healthz"):
            body = {"ok": True}
        else:
            with open(os.path.join(here, "requests.jsonl"), "a") as log:
                log.write(json.dumps(request) + "\\n")
            if self.path.endswith("/registration"):
                body = {
                    "workflows": [
                        {"workflow_id": workflow_id, "name": name}
                        for workflow_id, name in request["body"]["workflows"].items()
                    ]
                }
            elif self.command == "PUT":
                body = {"generation": 1, "warnings": []}
            elif self.path.endswith("/health"):
                body = {"checks": []}
            elif self.path == "/v1/workflow-groups":
                body = {"workflow_groups": %(listed)s}
            elif self.command == "DELETE":
                body = {"generation": 0}
            else:
                body = APPLIED
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_PUT = do_DELETE = answer

    def log_message(self, *_args):
        pass


ThreadingHTTPServer(("127.0.0.1", int(os.environ["PORT"])), Api).serve_forever()
"""


def _said(result: subprocess.CompletedProcess[str]) -> str:
    return " ".join((result.stdout + result.stderr).split())


def _lines(path: Path) -> list:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _venv_group(
    case: CliCase, tools: tuple[str, ...] = TOOLS, database_url: bool = True
) -> tuple[dict[str, str], Path]:
    """Write a `target: venv` workflow group with the workflow `alpha` in the case's
    folder and the stand-ins for `tools` and `docker`; return the environment (PATH, and
    DATABASE_URL when `database_url`) and the folder the stand-in `bun` records into."""
    (case.cwd / "workflow_group.yaml").write_text(
        f"workflow_group_id: {WORKFLOW_GROUP_ID}\ntarget: venv\n"
    )
    folder = case.cwd / "alpha"
    (folder / "config").mkdir(parents=True)
    (folder / "config" / "workflow_config.yaml").write_text(MANIFEST)
    (folder / "agents").mkdir()
    (folder / "agents" / "echo.py").write_text(CODE)
    records = case.root / "bun"
    records.mkdir()
    stand_ins = {
        "redis-server": "#!/bin/sh\nexit 0\n",
        "bun": f"#!{sys.executable}\n"
        + FAKE_BUN
        % {
            "records": str(records),
            "listed": [{"workflow_group_id": WORKFLOW_GROUP_ID, "name": "alpha"}],
        },
        "docker": "#!/bin/sh\nexit 1\n",
    }
    bin_dir = case.root / "bin"
    bin_dir.mkdir()
    for name in (*tools, "docker"):
        (bin_dir / name).write_text(stand_ins[name])
        (bin_dir / name).chmod(0o755)
    # A tool left out must not be found on this machine's own PATH either.
    path = (
        f"{bin_dir}{os.pathsep}{case.env['PATH']}" if tools == TOOLS else str(bin_dir)
    )
    environment = {"PATH": path}
    if database_url:
        environment["DATABASE_URL"] = DATABASE_URL
    return environment, records


@pytest.fixture
def stop_api(cli_case: CliCase):
    """End the stand-in API a case leaves running, detached from the case's commands."""
    yield
    with contextlib.suppress(OSError, ValueError):
        api = json.loads(
            (cli_case.home / ".canyonos" / "venv" / "api.json").read_text()
        )
        os.kill(api["pid"], signal.SIGTERM)


def _deploy(case: CliCase, environment: dict[str, str], *args: str) -> str:
    result = case.run_cli(
        ["deploy", "alpha", "--yes", "--detach", *args], env=environment, timeout=90
    )
    assert result.returncode == 0, _said(result)
    return _said(result)


def _controller_env_path(case: CliCase) -> Path:
    return (
        case.home
        / ".canyonos"
        / "venv"
        / "workspace"
        / WORKFLOW_GROUP_ID
        / ".canyonos"
        / "controller-env.json"
    )


def _registrations(records: Path) -> list[dict]:
    return [
        request["body"]
        for request in _lines(records / "requests.jsonl")
        if request["path"].endswith("/registration")
    ]


def test_a_deploy_starts_the_api_from_this_checkout(cli_case: CliCase, stop_api):
    environment, records = _venv_group(cli_case)

    _deploy(cli_case, environment)

    # Started once: every command of the deploy after the first finds it running.
    [started] = _lines(records / "bun.jsonl")
    assert started["argv"] == ["run", "src/server.ts"], started
    assert Path(started["cwd"]).parts[-2:] == ("packages", "api"), started
    assert started["env"]["CANYONOS_TARGET"] == "venv", started
    assert started["env"]["CANYONOS_REDIS_HOST"] == "127.0.0.1", started
    # The uv that comes with the CLI, first on the PATH the Global Controller gets too.
    bin_dir = cli_case.home / ".canyonos" / "venv" / "bin"
    assert started["env"]["PATH"].startswith(f"{bin_dir}{os.pathsep}"), started
    version = subprocess.run([bin_dir / "uv", "--version"], capture_output=True)
    assert version.stdout.startswith(b"uv "), version


def test_a_deploy_hands_the_controller_its_env(cli_case: CliCase, stop_api):
    environment, records = _venv_group(cli_case)

    said = _deploy(cli_case, environment, "--api-key", KEY)

    env_file = _controller_env_path(cli_case)
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    controller_env = json.loads(env_file.read_text())
    assert (
        controller_env["CANYONOS_API_KEY_HASH"]
        == hashlib.sha256(KEY.encode()).hexdigest()
    )
    assert controller_env["CANYONOS_TLS_CA_CERT"], controller_env.keys()
    assert controller_env["DATABASE_URL"] == DATABASE_URL
    record = workflow_group_record(cli_case, cli_case.cwd / "alpha")
    [registration] = _registrations(records)
    assert registration["redis_host"] == f"canyonos-{record.name}-redis-localhost"
    [workflow] = yaml.safe_load((record / "workflow_group.yaml").read_text())[
        "workflows"
    ]
    assert f"Registered {workflow} with the CanyonOS API" in said, said


def test_a_redeploy_keeps_the_controller_env(cli_case: CliCase, stop_api):
    """A redeploy with the same key, Redis port and database keeps the Global
    Controller's env as it is, Redis password included, and leaves its Global
    Controller running."""
    environment, records = _venv_group(cli_case)
    _deploy(cli_case, environment, "--api-key", KEY)
    env_file = _controller_env_path(cli_case)
    first = env_file.read_bytes()
    (records / "requests.jsonl").unlink()

    _deploy(cli_case, environment)

    assert env_file.read_bytes() == first
    [registration] = _registrations(records)
    assert registration["redis_port"] == int(json.loads(first)["CANYONOS_REDIS_PORT"])
    requests = _lines(records / "requests.jsonl")
    assert not [r for r in requests if r["method"] == "DELETE"], requests


def test_a_deploy_from_this_checkout_needs_bun(cli_case: CliCase, stop_api):
    environment, records = _venv_group(cli_case, tools=("redis-server",))

    result = cli_case.run_cli(
        ["deploy", "alpha", "--yes", "--detach"], env=environment, timeout=60
    )

    assert result.returncode != 0, _said(result)
    assert "with bun, which this machine lacks." in _said(result), _said(result)
    assert not _controller_env_path(cli_case).exists()
    assert not (records / "bun.jsonl").exists()


def test_a_deploy_fails_at_once_when_the_api_exits(cli_case: CliCase):
    environment, _ = _venv_group(cli_case)
    (cli_case.root / "bin" / "bun").write_text(
        "#!/bin/sh\necho 'Cannot find module elysia'\nexit 1\n"
    )

    result = cli_case.run_cli(
        ["deploy", "alpha", "--yes", "--detach"], env=environment, timeout=90
    )
    ended = time.time()

    assert result.returncode != 0, _said(result)
    log = cli_case.home / ".canyonos" / "venv" / "api.log"
    assert "This machine's CanyonOS API did not start: see" in _said(result)
    assert log.read_text() == "Cannot find module elysia\n"
    # The CLI gives an API that keeps running 30 seconds to answer.
    assert ended - log.stat().st_mtime < 15, _said(result)


def test_a_deploy_without_database_url_keeps_the_records_in_pglite(
    cli_case: CliCase, stop_api
):
    environment, records = _venv_group(cli_case, database_url=False)

    _deploy(cli_case, environment)

    [started] = _lines(records / "bun.jsonl")
    folder = cli_case.home / ".canyonos" / "venv" / "database"
    assert started["env"]["DATABASE_URL"] == str(folder), started
    controller_env = json.loads(_controller_env_path(cli_case).read_text())
    assert controller_env["DATABASE_URL"] == f"postgresql:///postgres?host={folder}"


def test_stop_deletes_the_workflow_group_through_the_api(cli_case: CliCase, stop_api):
    environment, records = _venv_group(cli_case)
    _deploy(cli_case, environment)
    (records / "requests.jsonl").unlink()

    result = cli_case.run_cli(["stop"], env=environment, timeout=60)

    assert result.returncode == 0, _said(result)
    assert "Stopped" in _said(result), _said(result)
    assert _lines(records / "requests.jsonl") == [
        {"method": "DELETE", "path": f"/v1/workflow-groups/{WORKFLOW_GROUP_ID}"}
    ]
    assert len(_lines(records / "bun.jsonl")) == 1


def _listed(case: CliCase, environment: dict[str, str]) -> tuple[str, dict]:
    """The line `canyonos list` shows for the case's workflow group, and its entry in
    `list --json --no-status`."""
    name = workflow_group_record(case, case.cwd / "alpha").name
    listed = case.run_cli(["list"], env=environment, timeout=60)
    assert listed.returncode == 0, _said(listed)
    [line] = [line for line in listed.stdout.splitlines() if name in line]
    unchecked = case.run_cli(
        ["list", "--json", "--no-status"], env=environment, timeout=60
    )
    assert unchecked.returncode == 0, _said(unchecked)
    [entry] = json.loads(unchecked.stdout)["workflow_groups"]
    return line, entry


def test_list_shows_a_deploy_without_an_api_key_running_and_unauthenticated(
    cli_case: CliCase, stop_api
):
    environment, _ = _venv_group(cli_case)
    _deploy(cli_case, environment, "--no-api-key")

    line, entry = _listed(cli_case, environment)

    assert line.rsplit("  ", 1)[-1] == "running (unauthenticated)", line
    assert entry["target"] == "venv", entry
    assert entry["deployed"] is True, entry
    assert entry["running"] == "unchecked", entry
    assert entry["unauthenticated"] is True, entry


def test_list_shows_a_deploy_with_an_api_key_running(cli_case: CliCase, stop_api):
    environment, _ = _venv_group(cli_case)
    _deploy(cli_case, environment, "--api-key", KEY)

    line, entry = _listed(cli_case, environment)

    assert line.rsplit("  ", 1)[-1] == "running", line
    assert entry["deployed"] is True, entry
    assert entry["unauthenticated"] is False, entry


def test_list_shows_a_workflow_group_never_deployed_as_not_deployed(
    cli_case: CliCase, stop_api
):
    """A deploy that fails before it writes the Global Controller's env leaves a record
    of a workflow group that isn't deployed."""
    environment, _ = _venv_group(cli_case, tools=("redis-server",))
    result = cli_case.run_cli(
        ["deploy", "alpha", "--yes", "--detach"], env=environment, timeout=60
    )
    assert result.returncode != 0, _said(result)

    line, entry = _listed(cli_case, environment)

    assert line.endswith(" not deployed"), line
    assert entry["deployed"] is False and entry["running"] is None, entry


def test_status_of_a_deploy_without_an_api_key_says_it_has_none(
    cli_case: CliCase, stop_api
):
    environment, _ = _venv_group(cli_case)
    _deploy(cli_case, environment, "--no-api-key")

    result = cli_case.run_cli(["status"], env=environment, timeout=60)

    assert result.returncode == 0, _said(result)
    assert "None: anyone who reaches the API can call them" in _said(result)
    assert "Bearer" not in _said(result), _said(result)


def test_stop_all_stops_the_api_and_what_a_dead_controller_left(
    cli_case: CliCase, stop_api
):
    """`stop --all` never calls Docker, whose stand-in fails, on a machine that only ran
    venv, and spares a program that has since got a recorded pid."""
    environment, records = _venv_group(cli_case)
    _deploy(cli_case, environment)
    canyonos_home = cli_case.home / ".canyonos"
    api = json.loads((canyonos_home / "venv" / "api.json").read_text())
    (records / "requests.jsonl").unlink()
    leftover, other_program = (
        subprocess.Popen(["sleep", "120"], start_new_session=True) for _ in range(2)
    )
    for name, process in (("left", leftover), ("reused", other_program)):
        folder = canyonos_home / "processes" / name
        folder.mkdir(parents=True)
        (folder / "pid").write_text(str(process.pid))
    os.utime(canyonos_home / "processes" / "reused" / "pid", (0, 0))

    try:
        result = cli_case.run_cli(["stop", "--all"], env=environment, timeout=90)

        assert result.returncode == 0, _said(result)
        assert leftover.wait(timeout=5) == -signal.SIGKILL
        assert other_program.poll() is None
    finally:
        for process in (leftover, other_program):
            process.kill()
            process.wait()
    assert [r for r in _lines(records / "requests.jsonl") if r["method"] != "GET"] == [
        {"method": "DELETE", "path": f"/v1/workflow-groups/{WORKFLOW_GROUP_ID}"}
    ]
    with pytest.raises(ProcessLookupError):
        os.kill(api["pid"], 0)
    assert not list((canyonos_home / "processes").iterdir())

    again = cli_case.run_cli(["stop", "--all"], env=environment, timeout=60)

    assert again.returncode == 0, _said(again)
    assert len(_lines(records / "bun.jsonl")) == 1


def test_stop_all_dry_run_names_the_groups_and_stops_nothing(
    cli_case: CliCase, stop_api
):
    environment, records = _venv_group(cli_case)
    _deploy(cli_case, environment)
    api = json.loads((cli_case.home / ".canyonos" / "venv" / "api.json").read_text())
    (records / "requests.jsonl").unlink()
    workflow_groups = cli_case.home / ".canyonos" / "workflows"
    groups = [folder.name for folder in workflow_groups.iterdir()]
    # What a deploy still making its record, or one that crashed, leaves there.
    staging = workflow_groups / ".new-abc123"
    staging.mkdir()
    (staging / "workflow_group.yaml").write_text("target: venv\n")

    result = cli_case.run_cli(
        ["stop", "--all", "--dry-run", "--json"], env=environment, timeout=60
    )

    assert result.returncode == 0, _said(result)
    answer = json.loads(result.stdout)
    assert answer["workflow_groups"] == groups
    assert groups[0] in answer["would_remove"][0]
    os.kill(api["pid"], 0)
    assert not (records / "requests.jsonl").exists()
