# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos quickstart` in a terminal, on a machine whose `docker` always fails, and the
bundled Hello World it copies out of the package deployed for real with `target: venv`,
with the endpoint's API key checks. Each case's CanyonOS API runs from this checkout, in
the case's own home. What a deploy on Docker does is in `test_api_lifecycle.py`."""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

import pexpect
import pytest
import yaml
from canyonos_shared.agent_image import DEFAULT_IMAGE_PYTHON_VERSION
from uv import find_uv_bin

from canyonos.quickstart import _fetch

from .harness import (
    CLEAN_TIMEOUT,
    DEPLOY_TIMEOUT,
    DOCKER,
    STARTER,
    CliCase,
    _docker_is_usable,
    deploy_starter,
    run_ok,
)

REQUEST_TIMEOUT = 120
POLL_INTERVAL = 2
# How long a request may take to be refused while Redis does not answer.
NOT_READY_WITHIN = 10
API_KEY = "quickstart-e2e-key-7f3a"
NEXT_API_KEY = "quickstart-e2e-key-9c1d"
OPEN_WARNING = (
    "This workflow group has no API key: anyone who reaches the CanyonOS API can call "
    "its workflows and read or change them. Set one with --api-key <key>."
)
BUILD_REDIS = Path(__file__).parents[4] / "scripts" / "build-redis.sh"


def _add_program(case: CliCase, name: str, script: str) -> None:
    """Put the shell script `script` first on `case`'s PATH as the program `name`."""
    bin_dir = case.root / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / name).write_text(f"#!/bin/sh\n{script}\n")
    (bin_dir / name).chmod(0o755)
    if not case.env["PATH"].startswith(f"{bin_dir}{os.pathsep}"):
        case.env["PATH"] = f"{bin_dir}{os.pathsep}{case.env['PATH']}"


def _share_downloads(case: CliCase) -> None:
    """Have `case`'s home keep uv's packages and Pythons and the OpenTelemetry Collector
    where this machine does, or each case would download them all again."""
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    shared = {".canyonos/tools": cache / "canyonos-e2e-tools"}
    for link, kind in ((".cache/uv", "cache"), (".local/share/uv/python", "python")):
        found = subprocess.run(
            [find_uv_bin(), kind, "dir"], capture_output=True, text=True, check=True
        )
        shared[link] = Path(found.stdout.strip())
    for link, folder in shared.items():
        folder.mkdir(parents=True, exist_ok=True)
        (case.home / link).parent.mkdir(parents=True, exist_ok=True)
        (case.home / link).symlink_to(folder)


@pytest.fixture
def no_docker(cli_case: CliCase) -> Iterator[CliCase]:
    """A case on a machine whose `docker` always fails. After it, `canyonos stop --all`
    must stop the CanyonOS API it started and every workflow group on it."""
    _add_program(cli_case, "docker", "exit 1")
    _share_downloads(cli_case)
    yield cli_case
    if (cli_case.home / ".canyonos" / "venv" / "api.json").exists():
        run_ok(cli_case, ["stop", "--all"], timeout=CLEAN_TIMEOUT)


@pytest.fixture(scope="session")
def redis_server(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The `redis-server` a deploy without Docker runs: this machine's, else the one a
    release ships, built here in Docker. Skips the case when it can have neither."""
    installed = shutil.which("redis-server")
    if installed:
        return Path(installed)
    if sys.platform != "linux" or not _docker_is_usable(DOCKER):
        pytest.skip("needs redis-server, or Docker on Linux to build it")
    folder = tmp_path_factory.mktemp("redis")
    machine = platform.machine().replace("aarch64", "arm64")
    subprocess.run(
        [BUILD_REDIS, f"linux-{machine}", folder],
        env={**os.environ, **DOCKER},
        check=True,
    )
    with tarfile.open(folder / f"canyonos-redis-linux-{machine}.tar.gz") as archive:
        archive.extract("redis-server", folder, filter="data")
    return folder / "redis-server"


@pytest.fixture
def can_deploy(no_docker: CliCase, redis_server: Path) -> CliCase:
    """A `no_docker` case that has what a deploy without Docker runs from a checkout."""
    if shutil.which("bun") is None:
        pytest.skip("needs bun, which runs the CanyonOS API from a checkout")
    (no_docker.root / "bin" / "redis-server").symlink_to(redis_server)
    return no_docker


@pytest.fixture
def starter(can_deploy: CliCase) -> tuple[CliCase, Path]:
    """A case and the bundled workflow group folder in it, as the quickstart copies it."""
    return can_deploy, Path(_fetch(STARTER, into=str(can_deploy.cwd)))


def _bearer(api_key: str | None) -> dict[str, str]:
    return {} if api_key is None else {"Authorization": f"Bearer {api_key}"}


def _post(endpoint: str, query: str, api_key: str | None) -> tuple[int, dict]:
    """POST `query` to the endpoint, with `api_key` when there is one, and return the
    status and the JSON body it answered with, refusals included."""
    submitted = urllib.request.Request(
        endpoint,
        data=json.dumps({"query": query}).encode(),
        headers={"Content-Type": "application/json", **_bearer(api_key)},
    )
    try:
        with urllib.request.urlopen(submitted, timeout=30) as reply:
            return reply.status, json.loads(reply.read())
    except urllib.error.HTTPError as refused:
        return refused.code, json.loads(refused.read())


def _answer(endpoint: str, query: str, api_key: str | None) -> dict:
    """Send `query` through the deployed workflow with `api_key` and return what it
    answered."""
    code, body = _post(endpoint, query, api_key)
    assert code == 202, body
    request_id = body["request_id"]

    status = urllib.parse.urlsplit(endpoint)._replace(path=f"/status/{request_id}")
    status = urllib.request.Request(status.geturl(), headers=_bearer(api_key))
    deadline = time.time() + REQUEST_TIMEOUT
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(status, timeout=30) as reply:
                data = json.loads(reply.read())
        except (OSError, ValueError):
            data = {}
        if data.get("status") in ("done", "error"):
            return data
        time.sleep(POLL_INTERVAL)
    return {"status": "timeout"}


def _store_machine_key(case: CliCase, api_key: str) -> Path:
    """Write `api_key` where an older CLI kept one key for the whole machine."""
    stored = case.home / ".canyonos" / "api_key"
    stored.parent.mkdir(parents=True, exist_ok=True)
    stored.write_text(f"{api_key}\n")
    stored.chmod(0o600)
    return stored


def _assert_refused(answer: tuple[int, dict], status: int, code: str) -> None:
    assert answer[0] == status, answer
    assert answer[1].get("error_name") == code, answer


def test_the_bundled_workflow_deploys_and_answers(starter):
    """What a first run reaches: the copy out of the package deploys with an API key,
    the endpoint it publishes answers that key with the agent's greeting, and
    nothing without it or with another, `canyonos query` sends the stored key and
    answers with the greeting too, the key is never shown, and no coding agent is
    launched."""
    case, folder = starter
    launched = case.root / "agent-was-launched"
    for name in ("claude", "codex"):
        _add_program(case, name, f"touch '{launched}'")

    endpoint, output = deploy_starter(case, folder, "--api-key", API_KEY)
    assert API_KEY not in output, output

    answered = _answer(endpoint, "CanyonOS", API_KEY)
    assert answered.get("status") == "done", answered
    assert "greeting" in answered.get("result", {}), answered
    _assert_refused(_post(endpoint, "CanyonOS", None), 401, "auth.missing_key")
    _assert_refused(_post(endpoint, "CanyonOS", NEXT_API_KEY), 401, "auth.invalid_key")

    test = case.run_cli(["query", "--json"], timeout=REQUEST_TIMEOUT, cwd=folder)
    assert not launched.exists()
    assert test.returncode == 0, test.stdout + test.stderr
    assert "greeting" in json.loads(test.stdout)["results"][0]["result"]
    assert API_KEY not in test.stdout + test.stderr


def test_a_new_api_key_refuses_the_old_one(starter):
    case, folder = starter
    endpoint, _ = deploy_starter(case, folder, "--api-key", API_KEY)
    assert _post(endpoint, "CanyonOS", API_KEY)[0] == 202

    endpoint, output = deploy_starter(case, folder, "--api-key", NEXT_API_KEY)

    assert "Only this workflow group changes" in " ".join(output.split()), output
    _assert_refused(_post(endpoint, "CanyonOS", API_KEY), 401, "auth.invalid_key")
    answered = _answer(endpoint, "CanyonOS", NEXT_API_KEY)
    assert answered.get("status") == "done", answered


def test_no_api_key_opens_the_deploy_until_a_key_is_set_again(starter):
    case, folder = starter
    deploy_starter(case, folder, "--api-key", API_KEY)

    endpoint, output = deploy_starter(case, folder, "--no-api-key")
    assert "Removed this workflow group's API key." in output, output
    assert OPEN_WARNING in " ".join(output.split()), output
    answered = _answer(endpoint, "CanyonOS", None)
    assert answered.get("status") == "done", answered

    deploy_starter(case, folder, "--api-key", API_KEY)
    endpoint, output = deploy_starter(case, folder)
    assert OPEN_WARNING not in " ".join(output.split()), output
    _assert_refused(_post(endpoint, "CanyonOS", None), 401, "auth.missing_key")
    assert _post(endpoint, "CanyonOS", API_KEY)[0] == 202


def test_a_paused_redis_is_a_quick_502_not_a_hang(starter):
    case, folder = starter
    endpoint, _ = deploy_starter(case, folder, "--api-key", API_KEY)
    [pid_file] = (case.home / ".canyonos" / "processes").glob("*-redis-localhost/pid")
    redis = int(pid_file.read_text())

    os.kill(redis, signal.SIGSTOP)
    try:
        started = time.monotonic()
        refused = _post(endpoint, "CanyonOS", API_KEY)
        took = time.monotonic() - started
    finally:
        os.kill(redis, signal.SIGCONT)

    _assert_refused(refused, 502, "registry.controller_unreachable")
    assert took < NOT_READY_WITHIN, took
    assert _post(endpoint, "CanyonOS", API_KEY)[0] == 202


PROMPT = "canyonos-quickstart \\$"
STARTER_MENU = "Select a workflow to get started"
# What the prompts say they run, cut before the 80-column terminal wraps them.
DEPLOY_STEP = "deploy the workflow"
CLEAN_STEP = "stop the workflow"
DEPLOY_SPINNER = "Deploying agents"
CTRL_C = "\x03"
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _quickstart(
    case: CliCase,
    typed: Mapping[str, str] | None = None,
    while_deploying: Callable[[pexpect.spawn], object] | None = None,
) -> tuple[str, int | None]:
    """Run `canyonos quickstart` in a terminal, where it picks Hello World, and press
    enter at every prompt but those whose text holds a key of `typed`: send its value
    there. Calls `while_deploying` with the terminal once the deploy's spinner shows.
    Returns what it showed, without colors, and its exit status."""
    child = case.spawn_cli(["quickstart"], timeout=DEPLOY_TIMEOUT).child
    awaited = [PROMPT, STARTER_MENU, pexpect.EOF]
    if while_deploying:
        awaited.append(DEPLOY_SPINNER)
    shown = []
    while True:
        index = child.expect(awaited)
        text = " ".join(ANSI.sub("", child.before).split())
        shown.append(text)
        if index == 2:
            break
        if index == 3:
            awaited.pop()
            while_deploying(child)
            continue
        answers = (typed or {}).items()
        child.send(next((keys for step, keys in answers if step in text), "\r"))
    child.close()
    return "\n".join(shown), child.exitstatus


def _listed(case: CliCase) -> dict:
    """The one workflow group `canyonos list --json` lists."""
    output = case.run_cli(["list", "--json"], timeout=60).stdout
    [group] = json.loads(output)["workflow_groups"]
    return group


def test_quickstart_reaches_a_first_answer_without_docker(can_deploy: CliCase):
    shown, status = _quickstart(can_deploy)

    assert status == 0, shown
    assert "Hello, CanyonOS! I'm the HelloAgent!" in shown, shown
    assert "CanyonOS quickstart completed." in shown, shown
    assert "dashboard" not in shown.lower(), shown
    copied = can_deploy.cwd / STARTER / "workflow_group.yaml"
    assert yaml.safe_load(copied.read_text())["target"] == "venv"
    group = _listed(can_deploy)
    assert group["target"] == "venv", group
    assert group["running"] is False, group


@pytest.mark.parametrize(
    ("typed", "exit_code", "said"),
    [
        pytest.param("skip\r", 0, "left running", id="skipped"),
        pytest.param(CTRL_C, 1, "the workflow is still running", id="interrupted"),
    ],
)
def test_what_quickstart_leaves_running_is_cleaned_from_the_folder_it_ran_in(
    can_deploy: CliCase, typed: str, exit_code: int, said: str
):
    shown, status = _quickstart(can_deploy, {CLEAN_STEP: typed})

    assert status == exit_code, shown
    assert said in shown, shown
    assert _listed(can_deploy)["running"] is True

    run_ok(can_deploy, ["clean"], timeout=CLEAN_TIMEOUT)

    assert _listed(can_deploy)["running"] is False


def test_quickstart_interrupted_while_deploying_does_not_say_it_deployed(
    can_deploy: CliCase,
):
    shown, status = _quickstart(
        can_deploy, while_deploying=lambda child: child.send(CTRL_C)
    )

    assert status == 1, shown
    assert "The deploy is still running." in shown, shown
    assert "`canyonos status` shows when it is up" in shown, shown
    assert "Workflow deployed successfully." not in shown, shown
    assert "Workflow Group Health" not in shown, shown
    assert _listed(can_deploy)["running"] is True


def test_quickstart_interrupted_as_the_deploy_fails_says_why_it_failed(
    starter: tuple[CliCase, Path],
):
    case, folder = starter
    agent = folder / STARTER / "agents" / "hello_agent.py"
    agent.write_text(f"{agent.read_text()}\nraise RuntimeError('broken agent')\n")

    def interrupt_once_failed(child: pexpect.spawn) -> None:
        """Hold quickstart still until its deploy failed, so Ctrl-C comes before it
        reads that."""
        child.kill(signal.SIGSTOP)
        deadline = time.monotonic() + DEPLOY_TIMEOUT
        while _listed(case)["running"]:
            assert time.monotonic() < deadline, "the broken deploy did not fail"
            time.sleep(POLL_INTERVAL)
        child.send(CTRL_C)
        child.kill(signal.SIGCONT)

    shown, status = _quickstart(case, while_deploying=interrupt_once_failed)

    assert status == 1, shown
    assert "Deploy failed." in shown, shown
    assert "broken agent" in shown, shown
    assert "The deploy is still running." not in shown, shown


def test_quickstart_stopped_before_the_deploy_starts_and_stores_nothing(
    no_docker: CliCase,
):
    shown, status = _quickstart(no_docker, {DEPLOY_STEP: CTRL_C})

    assert status == 1, shown
    assert "Stopped." in shown, shown
    assert "still running" not in shown, shown
    assert "canyonos keys" not in shown, shown
    canyonos_home = no_docker.home / ".canyonos"
    assert not (canyonos_home / "venv").exists()
    assert not (canyonos_home / "api_key").exists()
    assert not list(canyonos_home.glob("workflows/*/api_key"))
    assert not (canyonos_home / "auth").exists()


def test_quickstart_pins_the_workflow_to_the_default_python(no_docker: CliCase):
    """The workflow it copies keeps the Python it was copied on, so it does not
    change Python when CanyonOS moves its default."""
    shown, _status = _quickstart(no_docker, {DEPLOY_STEP: CTRL_C})

    assert DEPLOY_STEP in shown, shown
    python_version = no_docker.cwd / STARTER / STARTER / ".python-version"
    assert python_version.read_text(encoding="utf-8") == (
        f"{DEFAULT_IMAGE_PYTHON_VERSION}\n"
    )


def test_quickstart_leaves_an_older_machine_key_until_a_deploy(no_docker: CliCase):
    stored = _store_machine_key(no_docker, API_KEY)

    shown, _status = _quickstart(no_docker, {DEPLOY_STEP: CTRL_C})

    assert DEPLOY_STEP in shown, shown
    assert API_KEY not in shown, shown
    assert stored.read_text() == f"{API_KEY}\n"
