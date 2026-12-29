# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Recorded calls for the E2E check: every CLI command, HTTP request and
Docker command a case makes goes through here, so a failure can show what went
in and what came out without the case doing anything extra."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json as _json
import os
import pty
import re
import secrets
import select
import shutil
import signal
import ssl
import struct
import subprocess
import tempfile
import termios
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import psycopg
import redis
import requests
import yaml
from canyonos_core.reconciler.replicas import PROCESSES_DIR

from . import fake_bedrock, fake_openrouter, replay

REPO_ROOT = Path(__file__).resolve().parents[2]
API_CONTAINER = "canyonos-api"
DASHBOARD_WEB = "canyonos-dashboard"
OUTPUT_LIMIT = 20_000
KILL_GRACE = 10
TERMINAL_SIZE = (40, 120)
ESCAPE_SEQUENCE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
API_KEY_ENV = "CANYONOS_API_KEY"
DATABASE_URL_ENV = "DATABASE_URL"
# How often the CanyonOS API publishes each workflow's spend, which cases wait for.
API_TICK_MS = 2000
# On venv: where the CLI keeps api.json and the workflow group folders.
VENV_DIR = Path.home() / ".canyonos" / "venv"


@dataclass
class Call:
    """One recorded command or request: what was sent, what came back (for a request,
    its headers too, by lowercase name), how it ended."""

    kind: str
    label: str
    input: str
    output: str
    code: int
    seconds: float
    stdout: str = ""
    headers: dict[str, str] = field(default_factory=dict)

    def json(self):
        """The output parsed as JSON: an HTTP body, or a command's stdout."""
        return _json.loads(self.stdout if self.kind != "http" else self.output)

    def as_dict(self) -> dict:
        """The call as a plain dict, ready for a JSON line, with a long output
        clipped to its head and tail."""
        return {
            **asdict(self),
            "output": _clip(self.output),
            "stdout": _clip(self.stdout),
        }


class CallFailed(AssertionError):
    """A checked call ended with a non-zero exit code or an HTTP error status."""

    def __init__(self, call: Call):
        super().__init__(f"{call.label} -> {call.code}\n{call.output[-2000:]}")
        self.call = call


def _new_api_key() -> str:
    return f"e2e-{secrets.token_urlsafe(32)}"


@dataclass
class Recorder:
    """The calls made so far in this session, in order, every workflow group folder
    `stage` made, each with the number of calls made before it, and the session's
    own API key, which every `canyonos` it runs gets as CANYONOS_API_KEY, so the
    workflow groups it deploys take that key unless a case gives one its own. `target`
    is the `--target` those workflow groups run on."""

    calls: list[Call] = field(default_factory=list)
    staged: list[tuple[int, Path]] = field(default_factory=list)
    api_key: str = field(default_factory=_new_api_key)
    target: str = "docker"

    def record(self, call: Call) -> Call:
        self.calls.append(call)
        return call

    def staged_since(self, start: int) -> list[Path]:
        """The workflow group folders staged once `start` calls had been made."""
        return [path for index, path in self.staged if index >= start]

    def dump(self, path: Path, start: int = 0) -> None:
        """Write the calls from index `start` on as JSON lines to `path`."""
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w") as handle:
            for call in self.calls[start:]:
                handle.write(_json.dumps(call.as_dict()) + "\n")


def _clip(text: str) -> str:
    if len(text) <= OUTPUT_LIMIT:
        return text
    half = OUTPUT_LIMIT // 2
    cut = len(text) - OUTPUT_LIMIT
    return f"{text[:half]}\n...[{cut} characters cut]...\n{text[-half:]}"


IMAGES = {
    "CANYONOS_CORE_IMAGE": [
        "-f",
        "packages/core/Dockerfile",
        "-t",
        "canyonos-core:dev",
        "packages/core",
    ],
    "CANYONOS_API_IMAGE": [
        "-f",
        "packages/api/Dockerfile",
        "-t",
        "canyonos-api:dev",
        ".",
    ],
    "CANYONOS_WEB_IMAGE": [
        "-f",
        "packages/web/Dockerfile",
        "--target",
        "canyonos",
        "--build-arg",
        "VITE_API_URL=/api",
        "-t",
        "canyonos-web:dev",
        ".",
    ],
}


def cli_env(
    api_key: str | None = None, database_url: str | None = None
) -> dict[str, str]:
    """The environment every `canyonos` command runs with: the images built from
    this checkout instead of the published ones, no usage API, so a run never
    records or sends usage events, a CanyonOS API that ticks every API_TICK_MS instead of each
    minute, `api_key` as CANYONOS_API_KEY, or no CANYONOS_API_KEY at
    all when it is None, and `database_url` as DATABASE_URL, the Postgres CanyonOS
    uses instead of its own, or none at all, whatever the caller's shell holds. An image CI already built and named in its
    CANYONOS_*_IMAGE variable is kept; any other is `local`, the `:dev` tag
    `build_images` makes.

    HOME stays the caller's: the CLI keeps its state, the stack's settings and
    the usage outbox under `~/.canyonos` with no other setting for it, and a
    different HOME would also hide Docker's own config and uv's cache. The API key is
    the exception: CANYONOS_API_KEY wins over the key a workflow group's record keeps
    and is never written to it."""
    environment = {
        **os.environ,
        "CANYONOS_ENV": "development",
        "CANYONOS_USAGE_URL": "off",
        "WORKFLOWS_TICK_INTERVAL_MS": str(API_TICK_MS),
        **{name: os.environ.get(name) or "local" for name in IMAGES},
    }
    environment.pop(API_KEY_ENV, None)
    if api_key is not None:
        environment[API_KEY_ENV] = api_key
    environment.pop(DATABASE_URL_ENV, None)
    if database_url is not None:
        environment[DATABASE_URL_ENV] = database_url
    return environment


def build_images(recorder: "Recorder") -> None:
    """Build the `:dev` image for every CANYONOS_*_IMAGE that CI did not provide."""
    for name, args in IMAGES.items():
        if os.environ.get(name, "local") == "local":
            docker(recorder, ["build", "--progress=plain", *args], timeout=1800)


def run(
    recorder: Recorder,
    argv: list[str],
    *,
    cwd,
    env: dict[str, str] | None = None,
    stdin: str | None = None,
    timeout: int = 600,
    check: bool = True,
    kind: str = "cli",
) -> Call:
    """Run a command to completion with its output captured and recorded. With
    `check`, a non-zero exit raises CallFailed carrying the call. The command runs
    in its own process group, so a timeout stops it and everything it started,
    not only `uv`, and records exit code -1."""
    started = time.monotonic()
    process = subprocess.Popen(
        argv,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(stdin, timeout=timeout)
        output, code = stdout + stderr, process.returncode
    except subprocess.TimeoutExpired:
        stdout, stderr = _stop_group(process)
        output = f"{stdout}{stderr}\n[timed out after {timeout}s]"
        code = -1
    call = recorder.record(
        Call(
            kind=kind,
            label=" ".join(argv),
            input=stdin or "",
            output=output,
            code=code,
            seconds=round(time.monotonic() - started, 2),
            stdout=stdout,
        )
    )
    if check and code != 0:
        raise CallFailed(call)
    return call


def run_in_terminal(
    recorder: Recorder,
    argv: list[str],
    *,
    cwd,
    answers: list[tuple[str, str]],
    env: dict[str, str] | None = None,
    timeout: int = 600,
    check: bool = True,
) -> Call:
    """Run a command to completion in a terminal, as someone at the keyboard would:
    `answers` are (prompt, keys) pairs, and each time the command's output shows the
    next prompt, its keys are typed. The output is recorded without its escape
    sequences. A timeout stops the command's process group, as in `run`."""
    controller, terminal = pty.openpty()
    fcntl.ioctl(terminal, termios.TIOCSWINSZ, struct.pack("HHHH", *TERMINAL_SIZE, 0, 0))
    started = time.monotonic()
    process = subprocess.Popen(
        argv,
        cwd=str(cwd),
        env=env,
        stdin=terminal,
        stdout=terminal,
        stderr=terminal,
        start_new_session=True,
    )
    os.close(terminal)
    pending, written, unread = list(answers), [], 0
    output, code = "", None
    while code is None:
        if time.monotonic() - started > timeout:
            _stop_group(process)
            output += f"\n[timed out after {timeout}s]"
            code = -1
            break
        if not select.select([controller], [], [], 1)[0]:
            code = process.poll()
            continue
        try:
            chunk = os.read(controller, 4096).decode(errors="replace")
        except OSError:
            chunk = ""
        if not chunk:
            code = process.wait()
            break
        output += chunk
        shown = ESCAPE_SEQUENCE.sub("", output)
        while pending and pending[0][0] in shown[unread:]:
            prompt, keys = pending.pop(0)
            unread = shown.index(prompt, unread) + len(prompt)
            os.write(controller, keys.encode())
            written.append(keys)
    os.close(controller)
    unanswered = [prompt for prompt, _ in pending]
    call = recorder.record(
        Call(
            kind="cli",
            label=" ".join(argv),
            input=repr(written),
            output=ESCAPE_SEQUENCE.sub("", output)
            + (f"\n[never prompted: {unanswered}]" if unanswered else ""),
            code=code,
            seconds=round(time.monotonic() - started, 2),
        )
    )
    if check and (code != 0 or unanswered):
        raise CallFailed(call)
    return call


def _signal_group(process: subprocess.Popen, sig: signal.Signals) -> None:
    with contextlib.suppress(PermissionError, ProcessLookupError):
        os.killpg(process.pid, sig)


def _stop_group(process: subprocess.Popen) -> tuple[str, str]:
    """Stop the process group `run` started, SIGTERM then SIGKILL after KILL_GRACE
    seconds, and return what it wrote; empty when a process outside the group still
    holds its output open."""
    _signal_group(process, signal.SIGTERM)
    try:
        process.wait(timeout=KILL_GRACE)
    except subprocess.TimeoutExpired:
        pass
    _signal_group(process, signal.SIGKILL)
    try:
        stdout, stderr = process.communicate(timeout=KILL_GRACE)
    except subprocess.TimeoutExpired:
        process.kill()
        return "", "[output lost: a process outside the group kept it open]"
    return stdout or "", stderr or ""


def canyonos(
    recorder: Recorder,
    args: list[str],
    *,
    cwd,
    timeout: int = 600,
    check: bool = True,
    keyed: bool = True,
    database_url: str | None = None,
) -> Call:
    """Run the checkout's `canyonos` command in the folder `cwd`, with the session's
    API key unless `keyed` is False, and `database_url` as DATABASE_URL when set."""
    argv = ["uv", "run", "--project", str(REPO_ROOT), "--frozen", "canyonos", *args]
    env = cli_env(recorder.api_key if keyed else None, database_url)
    return run(recorder, argv, cwd=cwd, env=env, timeout=timeout, check=check)


def canyonos_in_terminal(
    recorder: Recorder,
    args: list[str],
    *,
    cwd,
    answers: list[tuple[str, str]],
    timeout: int = 600,
    check: bool = True,
) -> Call:
    """Run the checkout's `canyonos` command in a terminal from `cwd`, typing each of
    `answers` when its prompt shows (see `run_in_terminal`), with the session's API
    key."""
    argv = ["uv", "run", "--project", str(REPO_ROOT), "--frozen", "canyonos", *args]
    return run_in_terminal(
        recorder,
        argv,
        cwd=cwd,
        answers=answers,
        env=cli_env(recorder.api_key),
        timeout=timeout,
        check=check,
    )


def docker(
    recorder: Recorder,
    args: list[str],
    *,
    timeout: int = 600,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> Call:
    """Run a `docker` command from the repository root, with `env` added to its
    environment: the way to hand `docker exec -e NAME` a secret, off its command line."""
    return run(
        recorder,
        ["docker", *args],
        cwd=REPO_ROOT,
        env={**os.environ, **env} if env else None,
        timeout=timeout,
        check=check,
        kind="docker",
    )


def run_sql(recorder: Recorder, query: str) -> str | None:
    """Run `query` in the CanyonOS API's database, on venv through its PGlite socket,
    else through its private container network, and return the one value it answers;
    None while the database can't be reached."""
    if recorder.target == "venv":
        url = f"postgresql:///postgres?host={VENV_DIR / 'database'}"
        with psycopg.connect(url) as database:
            return database.execute(query).fetchone()[0]
    call = docker(
        recorder,
        ["exec", "canyonos-db", "psql", "-U", "canyonos", "-d", "canyonos"]
        + ["-tA", "-c", query],
        check=False,
    )
    return call.output if call.code == 0 else None


def spans_of(recorder: Recorder, request_id: str) -> list[dict]:
    """The request's `otel_spans` rows, none while the database can't be reached."""
    query = (
        "select coalesce(json_agg(s), '[]'::json)::text from otel_spans s"
        f" where trace_id = '{request_id}'"
    )
    return _json.loads(run_sql(recorder, query) or "[]")


def http(
    recorder: Recorder,
    method: str,
    url: str,
    *,
    json=None,
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 30,
    check: bool = True,
) -> Call:
    """Send one HTTP request, with a JSON body or the raw bytes `data`, and record its
    body and status. With `check`, a status of 400 or more raises CallFailed carrying
    the call."""
    started = time.monotonic()
    body = (
        f"<{len(data)} bytes>"
        if data is not None
        else ""
        if json is None
        else _json.dumps(json)
    )
    try:
        response = requests.request(
            method, url, json=json, data=data, headers=headers, timeout=timeout
        )
        output, code = response.text, response.status_code
        received = {name.lower(): value for name, value in response.headers.items()}
    except requests.RequestException as error:
        output, code = f"{type(error).__name__}: {error}", -1
        received = {}
    call = recorder.record(
        Call(
            kind="http",
            label=f"{method.upper()} {url}",
            input=body,
            output=output,
            code=code,
            seconds=round(time.monotonic() - started, 2),
            headers=received,
        )
    )
    if check and (code < 0 or code >= 400):
        raise CallFailed(call)
    return call


def poll(predicate, *, timeout: float, interval: float = 5, what: str):
    """Call `predicate` until it returns something truthy and return that; raise
    AssertionError naming `what` when `timeout` seconds pass first."""
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        time.sleep(interval)


class Api:
    """The CanyonOS API, sent `api_key` on every request; with no key, when the API
    needs none, nothing is sent."""

    def __init__(self, recorder: Recorder, base_url: str, api_key: str | None):
        self.recorder = recorder
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    @property
    def headers(self) -> dict[str, str]:
        """The header that sends the key, if there is one."""
        return bearer(self.api_key) if self.api_key is not None else {}

    def request(self, method: str, path: str, *, json=None, check: bool = True) -> Call:
        return http(
            self.recorder,
            method,
            f"{self.base_url}{path}",
            json=json,
            headers=self.headers,
            check=check,
        )

    def get(self, path: str, **kwargs) -> Call:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs) -> Call:
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs) -> Call:
        return self.request("PUT", path, **kwargs)

    def delete(self, path: str, **kwargs) -> Call:
        return self.request("DELETE", path, **kwargs)


def traces(api: Api, workspace: Path, workflow_id: str) -> list[dict]:
    """The traces from the last hour of workflow `workflow_id` in the workflow group
    folder `workspace`, as the CanyonOS API lists them."""
    now = datetime.now(timezone.utc)
    window = urlencode(
        {
            "from": (now - timedelta(hours=1)).isoformat(),
            "to": (now + timedelta(minutes=5)).isoformat(),
        }
    )
    path = (
        f"/v1/workflow-groups/{workflow_group_id(workspace)}/workflows/{workflow_id}"
        f"/monitoring/traces?{window}"
    )
    return api.get(path).json()["traces"]


def api_url(recorder: Recorder) -> str:
    """Where the running CanyonOS API answers on this machine, from the host port its
    container publishes, or on venv the port the CLI saved for its process: 8080 is
    only the default, so it is read again on each call."""
    port = (
        _json.loads((VENV_DIR / "api.json").read_text())["port"]
        if recorder.target == "venv"
        else _published_port(recorder, API_CONTAINER, "8080/tcp")
    )
    return f"http://127.0.0.1:{port}"


def session_api_key(recorder: Recorder) -> str | None:
    """The session's API key when the CanyonOS API reports it needs one
    (`/v1/auth/status`); None when it needs none, since every route then answers
    without one."""
    status = http(recorder, "GET", f"{api_url(recorder)}/v1/auth/status").json()
    return recorder.api_key if status["api_key_required"] else None


def case_slug(module: str, name: str) -> str:
    """The directory name a case's trace goes under, safe for any filesystem."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", f"{module}__{name}")


def collect_container_logs(
    recorder: Recorder, directory: Path, tail: int = 200
) -> None:
    """Write the last `tail` lines of every container whose name has `canyonos`,
    running or not, into `directory`, one file per container. On venv, copy every
    process's output.log and every workflow group's controller.log there instead."""
    directory.mkdir(parents=True, exist_ok=True)
    if recorder.target == "venv":
        for log in Path(PROCESSES_DIR).glob("*/output.log"):
            shutil.copy(log, directory / f"{log.parent.name}.log")
        for log in (VENV_DIR / "workspace").glob("*/.canyonos/controller.log"):
            shutil.copy(log, directory / f"controller-{log.parents[1].name}.log")
        return
    names = docker(
        recorder, ["ps", "-a", "--filter", "name=canyonos", "--format", "{{.Names}}"]
    ).output.split()
    for name in sorted(names):
        call = docker(recorder, ["logs", "--tail", str(tail), name], check=False)
        (directory / f"{name}.log").write_text(call.output)


def workflow_root(workspace: Path) -> Path:
    """The folder `canyonos` reads the workflow in the workflow folder `workspace`
    from: `.canyon` when there is one, else the workflow folder itself, the rule the
    CLI follows."""
    canyon = workspace / ".canyon"
    return canyon if canyon.is_dir() else workspace


def workflow_dir(workspace: Path) -> Path:
    """The workflow folder `stage` put in the workflow group folder `workspace`: the
    folder of the same name inside it, so the workflow and the CanyonOS API share it."""
    return workspace / workspace.name


def record(workspace: Path, *, missing_ok: bool = False) -> Path | None:
    """The record `canyonos deploy` keeps under `~/.canyonos/workflows/` for the
    workflow group of `workspace`: the one whose `workflow_group.yaml` lists a
    workflow folder that is `workspace`, inside it or holds it, as the CLI picks the
    workflow group a command run from `workspace` acts on. Fails unless there is one,
    or with `missing_ok` returns None when there is none, before the first deploy."""
    found = _records_of(workspace)
    assert len(found) <= 1, f"{workspace} belongs to several workflow groups: {found}"
    assert found or missing_ok, f"no workflow group record lists {workspace}"
    return found[0] if found else None


def _records_of(workspace: Path) -> list[Path]:
    here = workspace.resolve()
    found = []
    for config in sorted(
        (Path.home() / ".canyonos" / "workflows").glob("*/workflow_group.yaml")
    ):
        workflows = (yaml.safe_load(config.read_text()) or {}).get("workflows") or {}
        paths = [Path(entry["path"]).resolve() for entry in workflows.values()]
        if any(
            here == path or path in here.parents or here in path.parents
            for path in paths
        ):
            found.append(config.parent)
    return found


def group_settings(workspace: Path) -> dict:
    """The parsed `workflow_group.yaml` of the workflow group of `workspace`, from its
    record."""
    return yaml.safe_load((record(workspace) / "workflow_group.yaml").read_text())


def workflow_name(workspace: Path) -> str:
    """The name the workflow group gives the workflow folder `workspace`: its
    `workflows:` entry's, its folder's name and the start of its workflow_id, which
    the deploy writes in the record."""
    for name, entry in (group_settings(workspace).get("workflows") or {}).items():
        if Path(entry["path"]).resolve() == workspace.resolve():
            return name
    raise AssertionError(f"{record(workspace)} has no workflow for {workspace}")


def workflow_config_dir(workspace: Path) -> Path:
    """The `config/` the record of the workflow folder `workspace`'s workflow group
    keeps for its workflow, `<record>/<workflow>/config/`: copied from the folder on
    the workflow's first deploy, it is the config every deploy and `canyonos sync`
    upload from then on, so a case that changes a deployed workflow's config edits this
    one. Changes staged before the first deploy still go in the folder."""
    return record(workspace) / workflow_name(workspace) / "config"


def qualified(workspace: Path, name: str) -> str:
    """`name`, an agent or `<agent>.<method>` of the workflow in the workflow folder
    `workspace`, as the workflow group names it: `<workflow>.<name>`."""
    return f"{workflow_name(workspace)}.{name}"


def docker_name(agent: str) -> str:
    """An agent's name, `<workflow>.<agent>`, as its containers and image name it:
    lowercase, with the `.` written `--`."""
    return agent.lower().replace(".", "--")


# A proxy variable in every staged `.env`, which CanyonOS leaves out of what it hands the
# replicas. Were it to reach one, its clients would send every call around the LLM
# gateway, and the gateway case and the model calls' tokens would fail.
PROXY_PROBE = {"no_proxy": "*"}


def stage(recorder: Recorder, workflow, parent: Path, secrets: dict[str, str]) -> Path:
    """Copy `workflow` into `parent/<name>/<name>` and return `parent/<name>`, the
    workflow group folder to run `canyonos` from, whose `workflow_group.yaml` the
    first deploy copies into the workflow group's record and whose name the record is
    named after, as the CanyonOS API names the workflow group, and note it on `recorder`
    for the traces. In order: its source from
    this repo, without any `.car`, `.canyon` or `.env` at any depth, or cloned whole
    at its pinned commit, with the `workflow_group.yaml` of the workflow group folder a
    source from this repo sits in; then its committed port as `.canyon`; then its
    overlay files; then its `workflow_group.yaml`, if any, moved up into the workflow group
    folder; then the workflow's `env` and `secrets`, the fake Bedrock's address as
    `BEDROCK_UPSTREAM_URL`, the fake OpenRouter's and the replay stand-in's OpenAI as
    `LLM_UPSTREAM_OVERRIDES`, the replay stand-in's saved Yahoo Finance prices as
    `PRICE_HISTORY_URL`, and PROXY_PROBE, added to the workflow folder's `.env`. The
    workflow group folder's `workflow_group.yaml` gets the run's `target`; on venv also a
    one-second `poll_interval` and no fixed Redis port, and the fakes answer at
    127.0.0.1."""
    from .workflows import Git

    workspace = parent / workflow.name
    staged = workflow_dir(workspace)
    recorder.staged.append((len(recorder.calls), workspace))
    _forget_stale_record(workspace)
    if isinstance(workflow.source, Git):
        clone = parent / f"{workflow.name}-clone"
        git = ["git", "-c", "advice.detachedHead=false"]
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        url = workflow.source.clone_url
        argv = [*git, "clone", "--filter=blob:none", "--no-checkout", url, str(clone)]
        run(recorder, argv, cwd=parent, env=env)
        sparse = [*git, "sparse-checkout", "set", workflow.source.path]
        run(recorder, sparse, cwd=clone, env=env)
        run(recorder, [*git, "checkout", workflow.source.ref], cwd=clone, env=env)
        shutil.copytree(clone / workflow.source.path, staged, symlinks=True)
    else:
        shutil.copytree(workflow.source, staged, symlinks=True, ignore=_stale)
        if (workflow.source.parent / "workflow_group.yaml").is_file():
            shutil.copy(workflow.source.parent / "workflow_group.yaml", workspace)
    if workflow.port is not None:
        shutil.copytree(workflow.port, staged / ".canyon", dirs_exist_ok=True)
    for target, file in workflow.overlay.items():
        shutil.copy(file, staged / target)
    if (staged / "workflow_group.yaml").is_file():
        (staged / "workflow_group.yaml").rename(workspace / "workflow_group.yaml")
    fakes = {
        "BEDROCK_UPSTREAM_URL": fake_bedrock.url(),
        "LLM_UPSTREAM_OVERRIDES": f"openrouter.ai={fake_openrouter.url()},"
        f"api.openai.com={replay.url()}/openai",
        "PRICE_HISTORY_URL": f"{replay.url()}/yahoo-finance/history",
    }
    group_file = workspace / "workflow_group.yaml"
    settings = (
        yaml.safe_load(group_file.read_text()) if group_file.is_file() else {}
    ) or {}
    if recorder.target == "venv":
        # The deploy then picks a free port: 6379 may be taken on this machine.
        (settings.get("redis") or {}).pop("port", None)
        settings["poll_interval"] = 1
    group_file.write_text(yaml.safe_dump({**settings, "target": recorder.target}))
    if recorder.target == "venv":
        fakes = {
            name: value.replace("host.docker.internal", "127.0.0.1")
            for name, value in fakes.items()
        }
    _write_env(staged / ".env", {**workflow.env, **secrets, **fakes, **PROXY_PROBE})
    return workspace


def _forget_stale_record(workspace: Path) -> None:
    """Remove the record of a workflow group an earlier run deployed from the same
    folder and stopped: pytest numbers its temp folders from 0 again once they are all
    gone, and a deploy would reuse that record, and its settings, by the folder's
    path."""
    for stale in _records_of(workspace):
        if not (stale / "state.json").exists():
            shutil.rmtree(stale)


def _stale(directory, names):
    """Skip what a local checkout of an example may hold but the repo does not, in
    every folder: an old `.car` port, a previous deploy's `.canyon` and a
    developer's `.env`. The committed port is copied after this, so it stays."""
    return [name for name in names if name in (".car", ".canyon", ".env")]


def _write_env(path: Path, values: dict[str, str]) -> None:
    """Keep the `.env` lines the staged workflow already has (a cloned source's or
    an overlay's; a repo source's was skipped), drop any line for a key set here,
    then append the values."""
    kept = []
    if path.is_file():
        for line in path.read_text().splitlines():
            key = line.split("=", 1)[0].lstrip("#").strip()
            if key not in values:
                kept.append(line)
    lines = [*kept, "", *(f"{key}={value}" for key, value in values.items()), ""]
    path.write_text("\n".join(lines))


def query_for(workflow, workspace: Path):
    """The query the workflow is checked with: workflow.yaml's `query`, else the
    port's `config/test_query.txt`."""
    if workflow.query is not None:
        return workflow.query
    return (workflow_root(workspace) / "config" / "test_query.txt").read_text().strip()


def as_argument(endpoint: Endpoint, query) -> str:
    """The query as `canyonos query` takes it on the command line. The CLI sends the
    text as every argument, so a query that is not a string goes as the JSON request
    body, `{"<first argument>": query}`, which the workflow reads back from the
    text."""
    if isinstance(query, str):
        return query
    return _json.dumps({endpoint.argument: query})


def manifest(workspace: Path) -> dict:
    """The workflow's parsed `config/workflow_config.yaml`."""
    path = workflow_root(workspace) / "config" / "workflow_config.yaml"
    return yaml.safe_load(path.read_text())


def bearer(api_key: str) -> dict[str, str]:
    """The header that sends `api_key`."""
    return {"Authorization": f"Bearer {api_key}"}


def hash_api_key(api_key: str) -> str:
    """The SHA-256 of `api_key` in lowercase hex, the only form of the key a
    verifier holds."""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Endpoint:
    """A deployed workflow's first route, called through the CanyonOS API: the API's
    base URL, the workflow group the workflow is in, the route's path
    (`<workflow_id>`), the agent that route calls (`<workflow>.<agent>`), the name of
    that method's first argument (the one a query goes in), the API key it is called
    with (None for a deploy without one) and the names of all its arguments."""

    url: str
    workflow_group_id: str
    route: str
    agent: str
    argument: str
    api_key: str | None
    arguments: tuple[str, ...] = ()

    @property
    def headers(self) -> dict[str, str]:
        """The header every request for the workflow sends its key in, if any."""
        return bearer(self.api_key) if self.api_key is not None else {}

    @property
    def workflow_url(self) -> str:
        """Where the workflow's own routes are, under its workflow group."""
        return (
            f"{self.url}/v1/workflow-groups/{self.workflow_group_id}"
            f"/workflows/{self.route}"
        )

    def answers_url(self, request_id: str) -> str:
        """Where an answer to a question of request `request_id` is posted."""
        return f"{self.workflow_url}/requests/{request_id}/answers"

    @property
    def questions_url(self) -> str:
        """Where the questions the workflow's requests wait on are listed."""
        return f"{self.workflow_url}/questions"


def cli_python(
    recorder: Recorder, workspace: Path, script: str, *, keyed: bool = True
) -> Call:
    """Run `script` with the checkout's CLI modules from the record of the workflow
    group of `workspace` (from `workspace` before its first deploy), the way a CLI
    command run from `workspace` sees the workflow group, with the session's API key
    unless `keyed` is False, when the record's key holds. Python runs isolated (`-I`),
    so a workflow file such as `json.py` never shadows a module the script imports."""
    argv = [
        "uv",
        "run",
        "--project",
        str(REPO_ROOT),
        "--frozen",
        "python",
        "-I",
        "-c",
        script,
    ]
    cwd = record(workspace, missing_ok=True) or workspace
    env = cli_env(recorder.api_key if keyed else None)
    return run(recorder, argv, cwd=cwd, env=env)


def cli_value(
    recorder: Recorder,
    workspace: Path,
    expression: str,
    imports: str,
    *,
    keyed: bool = True,
):
    """Evaluate `expression` with `cli_python`, with the session's API key unless
    `keyed` is False, and return it parsed from JSON."""
    script = f"import json; {imports}; print(json.dumps({expression}))"
    output = cli_python(recorder, workspace, script, keyed=keyed).stdout
    return _json.loads(output.strip().splitlines()[-1])


def docker_group(recorder: Recorder, workspace: Path) -> str:
    """The Docker group of the workflow group in `workspace`, `canyonos-<folder>-`
    and the start of its workflow_group_id, which every container name starts with."""
    return cli_value(
        recorder,
        workspace,
        "docker_group()",
        "from canyonos.workflow_group import docker_group",
    )


def stop_workflow_group(
    recorder: Recorder, workspace: Path, *, timeout: int = 600, clean: bool = False
) -> Call | None:
    """`canyonos stop <name>` for the workflow group of `workspace`, or with `clean`
    `canyonos clean <name>`, which also removes its agents' images and its record;
    named so the command never has to ask which workflow group when others run too.
    None when there is nothing to do: no record, or for a stop on Docker, no deploy
    state in it."""
    found = record(workspace, missing_ok=True)
    if found is None or (
        not clean and recorder.target != "venv" and not (found / "state.json").is_file()
    ):
        return None
    command = "clean" if clean else "stop"
    return canyonos(
        recorder, [command, found.name], cwd=workspace, timeout=timeout, check=False
    )


def deployed_workflow_id(api: Api, workspace: Path) -> str:
    """The CanyonOS API id of the workflow in the workflow group folder `workspace`: the
    `workflow_id` `canyonos deploy` saved for it in its record's `workflow_group.yaml`,
    which the API registers it under. Fail unless the API lists it by its
    name."""
    name = workflow_name(workflow_dir(workspace))
    workflow_id = group_settings(workspace)["workflows"][name]["workflow_id"]
    workflows = api.get("/v1/workflows").json()
    names = {workflow["id"]: workflow["name"] for workflow in workflows}
    assert names.get(workflow_id) == name, (
        f"the CanyonOS API does not list {workflow_id} as {name}: {workflows}"
    )
    return workflow_id


def venv_controller_env(workspace: Path) -> dict[str, str]:
    """On venv, the env the CLI hands the Global Controller of `workspace`'s group."""
    group = VENV_DIR / "workspace" / workflow_group_id(workspace)
    return _json.loads((group / ".canyonos" / "controller-env.json").read_text())


def redis_port(recorder: Recorder, workspace: Path) -> int:
    """The host port of the deployed workflow group's Redis, as the CLI recorded it."""
    if recorder.target == "venv":
        return int(venv_controller_env(workspace)["CANYONOS_REDIS_PORT"])
    return cli_value(
        recorder,
        workspace,
        "load_state()['redis_port']",
        "from canyonos.init import load_state",
    )


def controller_headers(recorder: Recorder, workspace: Path) -> dict[str, str]:
    """The headers the CLI sends the CanyonOS API's `/v1/workflow-groups` routes,
    which run the workflow group's Global Controller: this machine's deploy key."""
    return cli_value(
        recorder,
        workspace,
        "docker_api_headers()",
        "from canyonos.api import docker_api_headers",
    )


def redis_client_files(recorder: Recorder, workspace: Path) -> dict[str, str] | None:
    """A client certificate the workflow group's CA signs, written to a private temp folder:
    `{ca, cert, key}` file paths, or None when its Redis takes plaintext."""
    pems = cli_value(
        recorder,
        workspace,
        "client_certificate('e2e')",
        "from canyonos.internal_ca import client_certificate",
    )
    if pems is None:
        return None
    folder = Path(tempfile.mkdtemp(prefix="canyonos-e2e-tls-"))
    files = {}
    for name, pem in pems.items():
        path = folder / f"{name}.pem"
        path.write_text(pem)
        path.chmod(0o600)
        files[name] = str(path)
    return files


def redis_tls_context(recorder: Recorder, workspace: Path) -> ssl.SSLContext | None:
    """The TLS context a host process reaches the workflow group's Redis with, presenting the
    client certificate its CA signs; None when its Redis takes plaintext."""
    files = redis_client_files(recorder, workspace)
    if files is None:
        return None
    context = ssl.create_default_context(cafile=files["ca"])
    context.load_cert_chain(files["cert"], files["key"])
    return context


def redis_password(
    recorder: Recorder, workspace: Path, user: str = "controller"
) -> str:
    """The current password of Redis user `user` of the deployed workflow group, from its
    login volume (canyonos/redis_login.py), or on venv, whose Redis has no users, the one
    the CLI hands its Global Controller."""
    if recorder.target == "venv":
        return venv_controller_env(workspace)["CANYONOS_REDIS_PASSWORD"]
    volume = f"{docker_group(recorder, workspace)}-redis-login"
    return docker(
        recorder,
        [
            "run",
            "--rm",
            "-v",
            f"{volume}:/s:ro",
            "--entrypoint",
            "cat",
            "redis:7.4-alpine",
            f"/s/{user}",
        ],
    ).output.strip()


def workflow_group_redis(
    recorder: Recorder, workspace: Path, user: str = "controller"
) -> redis.Redis:
    """The deployed workflow group's Redis, on the host port the CLI recorded for it, signed in
    as `user` (by default the Global Controller's, which may read and write every key),
    over TLS with a client certificate its CA signs when its Redis takes only that."""
    files = redis_client_files(recorder, workspace)
    tls = (
        {
            "ssl": True,
            "ssl_ca_certs": files["ca"],
            "ssl_certfile": files["cert"],
            "ssl_keyfile": files["key"],
        }
        if files
        else {}
    )
    return redis.Redis(
        host="127.0.0.1",
        port=redis_port(recorder, workspace),
        username=None if recorder.target == "venv" else user,
        password=redis_password(recorder, workspace, user),
        decode_responses=True,
        client_name="e2e-test",
        **tls,
    )


# Asks a replica for a method it doesn't have: only a caller it let in hears
# UNIMPLEMENTED, so nothing runs whatever the answer.
GRPC_TLS_CHECK = """
import sys, grpc
sys.path.insert(0, "/app")
try:
    from canyonos_core.controller.utils import internal_tls
    from canyonos_core.controller.utils.grpc_options import open_channel
except ImportError:
    # An agent's replica has the runtime's modules flat in /app.
    import canyonos_internal_tls as internal_tls
    from grpc_options import open_channel
address = sys.argv[1]
def code(channel):
    try:
        channel.unary_unary("/canyonos.e2e.Nothing/Nothing")(b"", timeout=20)
        return "OK"
    except grpc.RpcError as error:
        return error.code().name
ca = internal_tls.credentials()[0]
no_certificate = grpc.ssl_channel_credentials(root_certificates=ca)
print(code(open_channel(address)), code(grpc.insecure_channel(address)),
      code(grpc.secure_channel(address, no_certificate)))
"""


def grpc_answers(recorder: Recorder, container: str, address: str) -> list[str]:
    """What the gRPC server at `address` answers, called from inside `container`: with
    that container's own certificate, in plaintext, and over TLS without a client
    certificate, each as its status code's name."""
    call = docker(
        recorder,
        ["exec", container, "python", "-c", GRPC_TLS_CHECK, address],
        timeout=120,
    )
    return call.stdout.split()[-3:]


def workflow_group_id(workspace: Path) -> str:
    """The `workflow_group_id` `canyonos deploy` saved in the record of the workflow
    group of `workspace`, which the CanyonOS API keys the workflow group by."""
    return group_settings(workspace)["workflow_group_id"]


def deployed_endpoint(
    recorder: Recorder,
    workspace: Path,
    *,
    keyed: bool = True,
    status_key: str | None = None,
) -> Endpoint:
    """The first route of the running workflow group in the folder `workspace`, as the
    CanyonOS API's status of it gives it, asked with `status_key`, by default the key
    the CLI sends, and called through the API on this machine with the session's API
    key unless `keyed` is False. Fail when the deploy has no routes yet."""
    group_id = workflow_group_id(workspace)
    path = f"/v1/workflow-groups/{group_id}"
    headers = (
        bearer(status_key)
        if status_key is not None
        else controller_headers(recorder, workspace)
    )
    status = http(recorder, "GET", f"{api_url(recorder)}{path}", headers=headers).json()
    endpoint = status.get("endpoint")
    assert endpoint is not None, f"the running deploy has no endpoint yet: {status}"
    route = endpoint["routes"][0]
    return Endpoint(
        url=api_url(recorder),
        workflow_group_id=group_id,
        route=route["workflow_id"],
        agent=f"{route['workflow']}.{route['agent']}",
        argument=route["arguments"][0],
        api_key=recorder.api_key if keyed else None,
        arguments=tuple(route["arguments"]),
    )


def submit(recorder: Recorder, endpoint: Endpoint, query) -> str:
    """POST `query` to the workflow as its first argument and return its request
    id; fail unless the API answers 202, its answer for a queued request."""
    url = f"{endpoint.url}/{endpoint.route}"
    call = http(
        recorder,
        "POST",
        url,
        json={endpoint.argument: query},
        headers=endpoint.headers,
    )
    assert call.code == 202, call.output
    return call.json()["request_id"]


def answer(
    recorder: Recorder,
    endpoint: Endpoint,
    request_id: str,
    body: dict,
    *,
    question: str | None = None,
    check: bool = True,
) -> Call:
    """POST `body` to the request's answers, answering its oldest waiting question,
    or the one whose id is `question`."""
    url = endpoint.answers_url(request_id)
    if question is not None:
        url = f"{url}?question={question}"
    return http(recorder, "POST", url, json=body, headers=endpoint.headers, check=check)


def finished(recorder: Recorder, endpoint: Endpoint, request_id: str, *, timeout):
    """Poll `/status/<request_id>` until it is done or failed and return the status
    body. An unanswered request or a 5xx is retried, since the API may be
    busy; a 4xx fails the call at once. Raise AssertionError with the last answer
    when `timeout` seconds pass first."""
    url = f"{endpoint.url}/status/{request_id}"
    answers: list[Call] = []

    def settled():
        call = http(recorder, "GET", url, headers=endpoint.headers, check=False)
        answers.append(call)
        if call.code < 0 or call.code >= 500:
            return None
        if call.code >= 400:
            raise CallFailed(call)
        status = call.json()
        return status if status["status"] in ("done", "error") else None

    try:
        return poll(settled, timeout=timeout, interval=2, what=f"request {request_id}")
    except AssertionError as error:
        if isinstance(error, CallFailed) or not answers:
            raise
        last = answers[-1]
        raise AssertionError(
            f"{error}; last answer {last.code}: {last.output[-500:]}"
        ) from None


def result_of(recorder: Recorder, endpoint: Endpoint, query, *, timeout):
    """Send `query`, wait for it, and return its request id and result; a workflow
    error fails the call."""
    request_id = submit(recorder, endpoint, query)
    status = finished(recorder, endpoint, request_id, timeout=timeout)
    if status["status"] == "error":
        raise AssertionError(f"workflow error: {status.get('error')}")
    return request_id, status["result"]


def greets(recorder: Recorder, workspace: Path, name: str) -> None:
    """Send `name` to the workflow deployed from `workspace` and fail unless
    helloworld's HelloAgent greets it."""
    endpoint = deployed_endpoint(recorder, workspace)
    _, result = result_of(recorder, endpoint, name, timeout=60)
    assert result == {"greeting": f"Hello, {name}! I'm the HelloAgent!"}, result


def workflow_group_containers(
    recorder: Recorder, group: str, *, every=False
) -> dict[str, str]:
    """The containers in the Docker group `group` by name, each with its state;
    stopped ones too when `every` is set."""
    label = f"label=com.docker.compose.project={group}"
    args = ["ps", *(["-a"] if every else []), "--filter", label]
    listing = docker(recorder, [*args, "--format", "{{.Names}}\t{{.State}}"]).output
    return dict(line.split("\t") for line in listing.splitlines() if "\t" in line)


def stack_containers(recorder: Recorder, *, every=False) -> list[str]:
    """The running containers of the shared stack, the `canyonos-stack`
    compose project, sorted; stopped ones too when `every` is set."""
    label = "label=com.docker.compose.project=canyonos-stack"
    args = ["ps", *(["-a"] if every else []), "--filter", label]
    return sorted(docker(recorder, [*args, "--format", "{{.Names}}"]).output.split())


def _published_port(recorder: Recorder, container: str, container_port: str) -> int:
    """The host port the running `container` publishes `container_port` on."""
    published = docker(recorder, ["port", container, container_port]).output
    return int(published.split()[0].rsplit(":", 1)[1])


def dashboard_port(recorder: Recorder) -> int:
    """The host port the running dashboard's web container is published on."""
    return _published_port(recorder, DASHBOARD_WEB, "8080/tcp")
