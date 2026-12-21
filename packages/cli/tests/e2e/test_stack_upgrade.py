# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The local stack a CLI before 0.2.5 left, under its old names: the compose project
`canyonos-dashboard`, its database container `canyonos-dashboard-db` with the data in
an anonymous volume, and the folder `~/.canyonos/dashboard`. The first deploy moves it
to the new names and keeps what it holds: a row written to the old database is in the
new one's named volume, the deploy key and the Redis password encryption key are the
same, the old containers are gone and their data volume is kept until the stack is
removed, which removes both volumes. `canyonos stop --all` works on the old stack
too: it moves the old stack, as every command that starts the CanyonOS API does, and
the stack's stop alone stops a leftover old project. Each case has its own HOME, but the container names are the machine's, so every
case removes what it made whether or not it passed."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import subprocess
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

from canyonos.quickstart import _fetch

from .harness import (
    API_CONTAINER,
    CLEAN_TIMEOUT,
    DOCKER,
    STARTER,
    CliCase,
    deploy_starter,
    docker,
    needs_a_runtime,
    run_ok,
    runtime_environment,
)

OLD_PROJECT = "canyonos-dashboard"
OLD_DB = "canyonos-dashboard-db"
NEW_DB = "canyonos-db"
DB_VOLUME = "canyonos-db-data"
NEW_DATABASE_URL = "postgresql://canyonos:canyonos@canyonos-db:5432/canyonos"
OLD_DATABASE_URL = "postgresql://canyonos:canyonos@canyonos-dashboard-db:5432/canyonos"
ENCRYPTION_KEY = "CANYONOS_REDIS_PASSWORD_ENCRYPTION_KEY"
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


def _stack_call(case: CliCase, function: str) -> None:
    """Call `function` of `canyonos.stack`, as `canyonos clean --all` or `stop` does,
    without what else they do: removing the images every later case needs, or
    starting the CanyonOS API. Fails the case unless it returns True."""
    called = case.run(
        [
            case.python,
            "-c",
            f"import sys; from canyonos.stack import {function}; "
            f"sys.exit(0 if {function}() else 1)",
        ],
        timeout=CLEAN_TIMEOUT,
        env=runtime_environment(),
    )
    assert called.returncode == 0, called.stdout + called.stderr


@needs_a_runtime
def test_a_deploy_moves_the_old_stack_and_keeps_its_data_and_keys(
    cli_case: CliCase, old_stack: dict[str, str]
):
    folder = Path(_fetch(STARTER, into=cli_case.cwd))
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
        assert settings["DATABASE_URL"] == NEW_DATABASE_URL

        api_env = json.loads(
            docker("inspect", "--format", "{{json .Config.Env}}", API_CONTAINER)
        )
        assert f"REDIS_PASSWORD_ENCRYPTION_KEY={old_stack['encryption_key']}" in api_env
        key_hash = hashlib.sha256(old_stack["deploy_key"].encode()).hexdigest()
        assert f"CANYONOS_DEPLOY_KEY_HASH={key_hash}" in api_env
        assert _key_check(cli_case, old_stack["deploy_key"]) == 200

        # A workflow group deployed before the move reaches the api and db by their
        # old names, until v0.2.6.
        networks = json.loads(
            docker("inspect", "--format", "{{json .NetworkSettings.Networks}}", NEW_DB)
        )
        group_networks = [
            network
            for name, network in networks.items()
            if name != "canyonos-stack_default"
        ]
        assert group_networks, networks
        assert all(OLD_DB in (network["Aliases"] or []) for network in group_networks)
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
