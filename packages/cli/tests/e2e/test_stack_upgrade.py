# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The local stack a CLI before 0.2.5 left under its old names: the first deploy or
`canyonos stop --all` moves it to the new names and keeps its data and keys. Its database
took one fixed password, which the first start replaces with the machine's own, and
the CLI names the running workflow groups that still have the old one. Container names
are the machine's, so each case removes what it made, passed or not."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import subprocess
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from .harness import (
    API_CONTAINER,
    CLEAN_TIMEOUT,
    DOCKER,
    CliCase,
    deploy_starter,
    docker,
    docker_starter,
    needs_a_runtime,
    run_ok,
    runtime_environment,
)

OLD_PROJECT = "canyonos-dashboard"
OLD_DB = "canyonos-dashboard-db"
NEW_DB = "canyonos-db"
DB_VOLUME = "canyonos-db-data"
OLD_PASSWORD = "canyonos"
OLD_DATABASE_URL = "postgresql://canyonos:canyonos@canyonos-dashboard-db:5432/canyonos"
ENCRYPTION_KEY = "CANYONOS_REDIS_PASSWORD_ENCRYPTION_KEY"
DB_PASSWORD = "CANYONOS_DB_PASSWORD"
STACK_NETWORK = "canyonos-stack_default"
# The database service of the compose file a CLI before 0.2.5 shipped, as it was.
OLD_COMPOSE = """
services:
  db:
    image: postgres:16-alpine
    container_name: canyonos-dashboard-db
    profiles: [db]
    restart: unless-stopped
    environment:
      POSTGRES_USER: canyonos
      POSTGRES_PASSWORD: canyonos
      POSTGRES_DB: canyonos
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U canyonos"]
      interval: 2s
      timeout: 3s
      retries: 20
      start_period: 30s
      start_interval: 500ms
"""


def _psql(container: str, sql: str) -> str:
    return docker(
        "exec", container, "psql", "-U", "canyonos", "-d", "canyonos", "-tAc", sql
    )


def _logs_in(network: str, password: str) -> bool:
    """Whether a container on the Docker network `network` logs in to the database with
    `password`, as a workflow group's containers could."""
    tried = subprocess.run(
        ["docker", "run", "--rm", "--network", network]
        + ["-e", f"PGPASSWORD={password}", "postgres:16-alpine"]
        + ["psql", "-h", NEW_DB, "-U", "canyonos", "-tAc", "SELECT 1"],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, **DOCKER},
    )
    refused = "password authentication failed" in tried.stderr
    assert refused or tried.returncode == 0, tried.stdout + tried.stderr
    return not refused


def _container_env(container: str) -> dict[str, str]:
    lines = json.loads(docker("inspect", "--format", "{{json .Config.Env}}", container))
    return dict(line.partition("=")[::2] for line in lines)


def _containers(project: str, *flags: str) -> list[str]:
    listed = docker(
        "ps",
        *flags,
        "--filter",
        f"label=com.docker.compose.project={project}",
        "--format",
        "{{.Names}}",
    )
    return listed.split()


def _volume_exists(volume: str) -> bool:
    return (
        subprocess.run(
            ["docker", "volume", "inspect", volume],
            capture_output=True,
            env={**os.environ, **DOCKER},
        ).returncode
        == 0
    )


def _remove_everything_named() -> None:
    """Remove the old and the new stack's containers and volumes, which carry the
    machine's fixed names."""
    for project in (OLD_PROJECT, "canyonos-stack"):
        subprocess.run(
            ["docker", "compose", "-p", project, "down", "--volumes"],
            capture_output=True,
            env={**os.environ, **DOCKER},
        )
    subprocess.run(
        ["docker", "volume", "rm", DB_VOLUME],
        capture_output=True,
        env={**os.environ, **DOCKER},
    )


@pytest.fixture
def left_behind() -> Iterator[str]:
    """The name of a workflow group an older CLI deployed, whose running Global
    Controller, stood in for by an idle container, has the database's old URL."""
    name = f"left-behind-{secrets.token_hex(4)}"
    container = f"canyonos-{name}-global-controller"
    docker(
        *["run", "-d", "--name", container],
        *["--label", "canyonos.role=global-controller"],
        *["-e", f"CANYONOS_DOCKER_PROJECT={name}"],
        *["-e", f"DATABASE_URL={OLD_DATABASE_URL}"],
        *["postgres:16-alpine", "sleep", "3600"],
    )
    try:
        yield name
    finally:
        docker("rm", "--force", "--volumes", container)


@pytest.fixture
def old_stack(cli_case: CliCase) -> Iterator[dict[str, str]]:
    """The stack a CLI before 0.2.5 left for `cli_case`: its folder with a deploy key and
    a Redis password encryption key, and its database running with a marker row.
    Yields the deploy key, the encryption key, the marker and the database's volume."""
    _remove_everything_named()
    old_dir = cli_case.home / ".canyonos" / "dashboard"
    old_dir.mkdir(parents=True)
    deploy_key = secrets.token_hex(32)
    encryption_key = secrets.token_urlsafe(32)
    (old_dir / "deploy_key").write_text(deploy_key + "\n")
    (old_dir / "deploy_key").chmod(0o600)
    (old_dir / ".env").write_text(
        f"{ENCRYPTION_KEY}={encryption_key}\nDATABASE_URL={OLD_DATABASE_URL}\n"
    )
    compose_file = cli_case.root / "old.compose.yml"
    compose_file.write_text(OLD_COMPOSE)
    started = subprocess.run(
        ["docker", "compose", "-p", OLD_PROJECT, "-f", str(compose_file)]
        + ["--profile", "db", "up", "-d", "--wait", "db"],
        capture_output=True,
        text=True,
        timeout=180,
        env={**os.environ, **DOCKER},
    )
    assert started.returncode == 0, started.stdout + started.stderr
    marker = secrets.token_hex(8)
    _psql(OLD_DB, "CREATE TABLE upgrade_marker (note text)")
    _psql(OLD_DB, f"INSERT INTO upgrade_marker VALUES ('{marker}')")
    volume = docker(
        "inspect",
        "--format",
        '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}'
        "{{.Name}}{{end}}{{end}}",
        OLD_DB,
    )
    try:
        yield {
            "deploy_key": deploy_key,
            "encryption_key": encryption_key,
            "marker": marker,
            "volume": volume,
        }
    finally:
        _remove_everything_named()
        subprocess.run(
            ["docker", "volume", "rm", volume],
            capture_output=True,
            env={**os.environ, **DOCKER},
        )


def _env_file(case: CliCase) -> dict[str, str]:
    lines = (case.home / ".canyonos" / "stack" / ".env").read_text().splitlines()
    return dict(line.partition("=")[::2] for line in lines if "=" in line)


def _key_check(case: CliCase, key: str) -> int:
    ports = json.loads((case.home / ".canyonos" / "stack" / "ports.json").read_text())
    request = urllib.request.Request(
        f"http://127.0.0.1:{ports['api']}/v1/auth/check",
        headers={"Authorization": f"Bearer {key}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as reply:
            return reply.status
    except urllib.error.HTTPError as refused:
        return refused.code


def _stack_python(case: CliCase, statements: str) -> None:
    """Run `statements`, which import from `canyonos.stack` and set `ok`; fails the case
    unless that is true."""
    called = case.run(
        [case.python, "-c", f"import sys; {statements}; sys.exit(0 if ok else 1)"],
        timeout=CLEAN_TIMEOUT,
        env=runtime_environment(),
    )
    assert called.returncode == 0, called.stdout + called.stderr


def _stack_call(case: CliCase, function: str) -> None:
    """Call `function` of `canyonos.stack`, as `canyonos clean --all` or `stop` does,
    without what else they do: removing the images every later case needs, or
    starting the CanyonOS API. Fails the case unless it returns True."""
    _stack_python(case, f"from canyonos.stack import {function}; ok = {function}()")


def _start_api(case: CliCase) -> dict[str, str]:
    """Start the CanyonOS API and its database, as a deploy does first, and return the
    stack's `.env`. Fails unless the API runs with the URL kept there."""
    _stack_python(
        case,
        "from canyonos.stack import API_SERVICES, run_stack; "
        "result = run_stack(None, None, services=API_SERVICES, https=False); "
        "print(result); ok = result.ok",
    )
    settings = _env_file(case)
    assert _container_env(API_CONTAINER)["DATABASE_URL"] == settings["DATABASE_URL"]
    return settings


def _record_group(case: CliCase, name: str, container: str) -> Path:
    """Record workflow group `name` in `case`'s `~/.canyonos` as a deploy leaves it, its
    Global Controller in `container`, and return the folder of its one workflow."""
    folder = case.cwd / name
    folder.mkdir()
    record = case.home / ".canyonos" / "workflows" / name
    record.mkdir(parents=True)
    group_id = str(uuid.uuid4())
    workflow = {"path": str(folder), "workflow_id": str(uuid.uuid4())}
    config = {
        "target": "docker",
        "workflow_group_id": group_id,
        "workflows": {name: workflow},
    }
    (record / "workflow_group.yaml").write_text(json.dumps(config))
    (record / "state.json").write_text(
        json.dumps({"container_id": container, "workflow_group_id": group_id})
    )
    return folder


def _assert_warns_of(left_behind: str, output: str) -> None:
    """`output` says once that `left_behind`, and no other workflow group, lost its
    telemetry and will refuse calls."""
    [warning] = [line for line in output.splitlines() if "don't reach it" in line]
    assert warning.endswith(f": {left_behind}"), output
    assert "refuse new calls" in warning, output


def _assert_own_password(settings: dict[str, str], network: str) -> None:
    """The stack's `.env` keeps a password that isn't the old one and is in the
    database's URL, and from `network` the database takes it alone."""
    password = settings[DB_PASSWORD]
    assert len(password) >= 32, "the password is too short to be a random one"
    assert settings["DATABASE_URL"] == (
        f"postgresql://canyonos:{password}@{NEW_DB}:5432/canyonos"
    )
    assert _logs_in(network, password)
    assert not _logs_in(network, OLD_PASSWORD)


@needs_a_runtime
def test_a_deploy_moves_the_old_stack_and_keeps_its_data_and_keys(
    cli_case: CliCase, old_stack: dict[str, str], left_behind: str
):
    folder = docker_starter(cli_case)
    try:
        _, output = deploy_starter(cli_case, folder)
        assert f"Moved the CanyonOS database from {OLD_DB} to {DB_VOLUME}" in output

        assert _psql(NEW_DB, "SELECT note FROM upgrade_marker") == old_stack["marker"]
        assert not _containers(OLD_PROJECT, "-a"), "the old containers were left"
        assert _volume_exists(old_stack["volume"]), "the old data volume was removed"

        state = cli_case.home / ".canyonos" / "stack"
        assert (state / "deploy_key").read_text().strip() == old_stack["deploy_key"]
        old_dir = cli_case.home / ".canyonos" / "dashboard"
        assert old_dir.is_symlink() and old_dir.resolve() == state.resolve()
        settings = _env_file(cli_case)
        assert settings[ENCRYPTION_KEY] == old_stack["encryption_key"]

        api_env = _container_env(API_CONTAINER)
        assert api_env["REDIS_PASSWORD_ENCRYPTION_KEY"] == old_stack["encryption_key"]
        key_hash = hashlib.sha256(old_stack["deploy_key"].encode()).hexdigest()
        assert api_env["CANYONOS_DEPLOY_KEY_HASH"] == key_hash
        assert _key_check(cli_case, old_stack["deploy_key"]) == 200

        # A workflow group deployed earlier reaches the api and db by their old names.
        networks = json.loads(
            docker("inspect", "--format", "{{json .NetworkSettings.Networks}}", NEW_DB)
        )
        del networks[STACK_NETWORK]
        assert networks, "the database joined no workflow group's network"
        assert all(OLD_DB in (joined["Aliases"] or []) for joined in networks.values())

        [group_network] = networks
        _assert_own_password(settings, group_network)
        controller = _container_env(f"{group_network}-global-controller")
        assert controller["DATABASE_URL"] == settings["DATABASE_URL"]
        _assert_warns_of(left_behind, output)
    finally:
        removed = cli_case.run_cli(
            ["clean", "--yes"],
            timeout=CLEAN_TIMEOUT,
            env=runtime_environment(),
            cwd=folder,
        )
        assert removed.returncode == 0, removed.stdout + removed.stderr

    _stack_call(cli_case, "teardown_stack")
    assert not _volume_exists(DB_VOLUME), "removing the stack kept its database"
    assert not _volume_exists(old_stack["volume"]), "it kept the old database's data"


@needs_a_runtime
def test_stop_acts_on_the_old_stack(cli_case: CliCase, old_stack: dict[str, str]):
    _stack_call(cli_case, "stop_stack")
    assert not _containers(OLD_PROJECT), "stopping the stack left the old one running"
    assert _containers(OLD_PROJECT, "-a") == [OLD_DB], "stopping removed the old stack"

    output = run_ok(
        cli_case, ["stop", "--all"], timeout=CLEAN_TIMEOUT, env=runtime_environment()
    )
    assert f"Moved the CanyonOS database from {OLD_DB} to {DB_VOLUME}" in output
    assert not _containers(OLD_PROJECT, "-a"), "the old containers were left"
    assert NEW_DB in _containers("canyonos-stack", "-a")
    assert not _containers("canyonos-stack"), "stop --all left the stack running"


@needs_a_runtime
def test_commands_that_start_the_api_name_the_groups_left_behind(
    cli_case: CliCase, old_stack: dict[str, str], left_behind: str
):
    """`status`, `sync` and `stop` each start or renew the CanyonOS API, so the first one
    after the upgrade changes the password. The API knows neither recorded workflow
    group, so only `stop` succeeds."""
    folder = _record_group(
        cli_case, left_behind, f"canyonos-{left_behind}-global-controller"
    )
    other = f"stopped-{secrets.token_hex(4)}"
    _record_group(cli_case, other, "no-such-container")
    options = {"timeout": CLEAN_TIMEOUT, "env": runtime_environment()}

    status = cli_case.run_cli(["status", left_behind], **options)
    _assert_warns_of(left_behind, status.stdout + status.stderr)
    _assert_own_password(_env_file(cli_case), STACK_NETWORK)

    sync = cli_case.run_cli(["sync", str(folder)], cwd=folder, **options)
    _assert_warns_of(left_behind, sync.stdout + sync.stderr)

    _assert_warns_of(left_behind, run_ok(cli_case, ["stop", other], **options))


@needs_a_runtime
def test_the_database_gets_a_password_of_its_own(cli_case: CliCase):
    """The first start makes the database's password and later ones keep it. A database
    whose password isn't the one in the stack's `.env`, because an older CLI set the
    fixed one or because `~/.canyonos` was removed, takes that one and keeps its data."""
    _remove_everything_named()
    try:
        first = _start_api(cli_case)
        _assert_own_password(first, STACK_NETWORK)
        api = docker("inspect", "--format", "{{.Id}}", API_CONTAINER)
        assert _start_api(cli_case)[DB_PASSWORD] == first[DB_PASSWORD]
        assert docker("inspect", "--format", "{{.Id}}", API_CONTAINER) == api

        _psql(NEW_DB, "CREATE TABLE kept_marker (note text)")
        _psql(NEW_DB, f"ALTER USER canyonos PASSWORD '{OLD_PASSWORD}'")
        env_file = cli_case.home / ".canyonos" / "stack" / ".env"
        env_file.write_text(
            f"{ENCRYPTION_KEY}={first[ENCRYPTION_KEY]}\nDATABASE_URL="
            f"postgresql://canyonos:{OLD_PASSWORD}@{NEW_DB}:5432/canyonos\n"
        )
        upgraded = _start_api(cli_case)
        _assert_own_password(upgraded, STACK_NETWORK)
        assert upgraded[ENCRYPTION_KEY] == first[ENCRYPTION_KEY]

        env_file.unlink()
        remade = _start_api(cli_case)
        _assert_own_password(remade, STACK_NETWORK)
        assert not _logs_in(STACK_NETWORK, upgraded[DB_PASSWORD])
        assert _psql(NEW_DB, "SELECT count(*) FROM kept_marker") == "0"
    finally:
        _remove_everything_named()
