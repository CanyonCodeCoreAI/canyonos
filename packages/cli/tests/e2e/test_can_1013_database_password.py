# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The password of the CanyonOS stack's own Postgres: random on each machine, kept
across restarts, and an install made with the old fixed one keeps its data. Container
names are the machine's, so each case removes what it made, passed or not."""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

from canyonos import workflow_group

from .harness import (
    API_CONTAINER,
    CLEAN_TIMEOUT,
    DOCKER,
    CliCase,
    docker,
    needs_a_runtime,
    run_ok,
    runtime_environment,
)

STACK_PROJECT = "canyonos-stack"
STACK_NETWORK = "canyonos-stack_default"
DB_CONTAINER = "canyonos-db"
DB_VOLUME = "canyonos-db-data"
POSTGRES_IMAGE = "postgres:16-alpine"
FIXED_PASSWORD = "canyonos"
FIXED_DATABASE_URL = "postgresql://canyonos:canyonos@canyonos-db:5432/canyonos"
# The database service of the compose file a CLI with the fixed password shipped.
FIXED_PASSWORD_COMPOSE = """
services:
  db:
    image: postgres:16-alpine
    container_name: canyonos-db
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
    volumes:
      - db-data:/var/lib/postgresql/data

volumes:
  db-data:
    name: canyonos-db-data
"""


def _docker_result(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        timeout=180,
        env={**os.environ, **DOCKER},
    )


def _remove_stack() -> None:
    _docker_result("compose", "-p", STACK_PROJECT, "down", "--volumes")
    _docker_result("volume", "rm", DB_VOLUME)


@pytest.fixture
def no_stack() -> Iterator[None]:
    """A machine with no CanyonOS stack and no database data, before and after."""
    _remove_stack()
    try:
        yield
    finally:
        _remove_stack()


def _database_url() -> str:
    """The database URL the CanyonOS API's container was made with."""
    variables = json.loads(
        docker("inspect", "--format", "{{json .Config.Env}}", API_CONTAINER)
    )
    [url] = [
        line.removeprefix("DATABASE_URL=")
        for line in variables
        if line.startswith("DATABASE_URL=")
    ]
    return url


def _password(database_url: str) -> str:
    return unquote(urlsplit(database_url).password or "")


def _with_fixed_password(database_url: str) -> str:
    parts = urlsplit(database_url)
    address = parts.netloc.rpartition("@")[2]
    return parts._replace(netloc=f"canyonos:{FIXED_PASSWORD}@{address}").geturl()


def _log_in(
    network: str, database_url: str, sql: str = "SELECT 1"
) -> subprocess.CompletedProcess[str]:
    """Run `sql` from another container on `network`: Postgres asks no password of a
    connection from inside its own container."""
    return _docker_result(
        *("run", "--rm", "--network", network, "-e", "PGCONNECT_TIMEOUT=10"),
        *(POSTGRES_IMAGE, "psql", database_url, "-tAc", sql),
    )


def _query(database_url: str, sql: str) -> str:
    done = _log_in(STACK_NETWORK, database_url, sql)
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout.strip()


def _start_database() -> None:
    docker("start", DB_CONTAINER)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        ready = _docker_result("exec", DB_CONTAINER, "pg_isready", "-h", "127.0.0.1")
        if ready.returncode == 0:
            return
        time.sleep(0.5)
    raise AssertionError(f"{DB_CONTAINER} took no connections within 60s")


def _start_then_stop_stack(case: CliCase, home: Path) -> str:
    """Run `canyonos stop --all` for the user whose HOME is `home`: it starts the
    CanyonOS API and its database, waits until the API reads it, and stops both.
    Returns the database URL the API had."""
    run_ok(
        case,
        ["stop", "--all"],
        timeout=CLEAN_TIMEOUT,
        env={**runtime_environment(), "HOME": str(home)},
    )
    return _database_url()


def _assert_generated(database_url: str) -> None:
    password = _password(database_url)
    assert password != FIXED_PASSWORD, "the database has the fixed password"
    assert len(password) >= 16, "the database's password is short enough to guess"


def _assert_fixed_password_refused(database_url: str) -> None:
    refused = _log_in(STACK_NETWORK, _with_fixed_password(database_url))
    assert refused.returncode != 0, "the fixed password logs in to the database"
    assert "password authentication failed" in refused.stderr, refused.stderr


@pytest.fixture
def group_network(no_stack: None) -> Iterator[str]:
    """The network of a workflow group already on this machine, labelled as `canyonos
    deploy` labels one, which a starting stack joins."""
    name = f"canyonos-can-1013-{secrets.token_hex(4)}"
    docker("network", "create", *workflow_group.network_label_args(), name)
    try:
        yield name
    finally:
        _remove_stack()
        docker("network", "rm", name)


@needs_a_runtime
def test_a_workflow_groups_containers_cannot_log_in_with_the_fixed_password(
    cli_case: CliCase, group_network: str
):
    started = cli_case.run(
        [
            cli_case.python,
            "-c",
            "import json; from canyonos.serve import ensure_api; "
            "from canyonos.targets import target; ensure_api(False); "
            "print(json.dumps(target().health_checks()))",
        ],
        timeout=CLEAN_TIMEOUT,
        env=runtime_environment(),
    )
    assert started.returncode == 0, started.stdout + started.stderr

    database_url = _database_url()
    networks = json.loads(
        docker(
            "inspect", "--format", "{{json .NetworkSettings.Networks}}", API_CONTAINER
        )
    )
    assert group_network in networks, networks
    entered = _log_in(group_network, _with_fixed_password(database_url))
    assert entered.returncode != 0, (
        "a container of a workflow group logs in to the database with the fixed password"
    )
    _assert_fixed_password_refused(database_url)
    _assert_generated(database_url)
    assert _query(database_url, "SELECT 1") == "1"

    shown = started.stdout + started.stderr
    assert _password(database_url) not in shown, "starting the stack showed it"
    [postgres] = [
        check
        for check in json.loads(started.stdout.splitlines()[-1])
        if check["name"] == "Postgres"
    ]
    assert postgres["ok"], postgres
    assert DB_CONTAINER in postgres["detail"], postgres


@needs_a_runtime
def test_each_machine_makes_its_own_password_and_keeps_it(
    no_stack: None, cli_case: CliCase
):
    first_home, second_home = cli_case.home, cli_case.root / "second-home"
    second_home.mkdir()

    first_url = _start_then_stop_stack(cli_case, first_home)
    _assert_generated(first_url)
    _start_database()
    _query(first_url, "CREATE TABLE restart_marker (note text)")
    docker("stop", DB_CONTAINER)

    assert _start_then_stop_stack(cli_case, first_home) == first_url
    _start_database()
    assert _query(first_url, "SELECT count(*) FROM restart_marker") == "0"
    _assert_fixed_password_refused(first_url)

    _remove_stack()
    second_url = _start_then_stop_stack(cli_case, second_home)
    _assert_generated(second_url)
    assert _password(second_url) != _password(first_url)


@needs_a_runtime
@pytest.mark.parametrize("database", ["running", "stopped"])
def test_an_install_with_the_fixed_password_keeps_working_and_a_new_one_never_has_it(
    no_stack: None, cli_case: CliCase, database: str
):
    state = cli_case.home / ".canyonos" / "stack"
    state.mkdir(parents=True)
    (state / "deploy_key").write_text(secrets.token_hex(32) + "\n")
    (state / "deploy_key").chmod(0o600)
    (state / ".env").write_text(
        f"CANYONOS_REDIS_PASSWORD_ENCRYPTION_KEY={secrets.token_urlsafe(32)}\n"
        f"CANYONOS_HTTPS=0\nDATABASE_URL={FIXED_DATABASE_URL}\n"
    )
    (state / ".env").chmod(0o600)
    compose_file = cli_case.root / "fixed-password.compose.yml"
    compose_file.write_text(FIXED_PASSWORD_COMPOSE)
    started = _docker_result(
        *("compose", "-p", STACK_PROJECT, "-f", str(compose_file)),
        *("--profile", "db", "up", "-d", "--wait", "db"),
    )
    assert started.returncode == 0, started.stdout + started.stderr
    marker = secrets.token_hex(8)
    _query(FIXED_DATABASE_URL, "CREATE TABLE upgrade_marker (note text)")
    _query(FIXED_DATABASE_URL, f"INSERT INTO upgrade_marker VALUES ('{marker}')")
    if database == "stopped":
        docker("stop", DB_CONTAINER)

    # The second start finds what the first one left of the old install.
    for _ in range(2):
        upgraded_url = _start_then_stop_stack(cli_case, cli_case.home)
        _start_database()
        assert _query(upgraded_url, "SELECT note FROM upgrade_marker") == marker
        docker("stop", DB_CONTAINER)

    _remove_stack()
    new_home = cli_case.root / "new-home"
    new_home.mkdir()
    new_url = _start_then_stop_stack(cli_case, new_home)
    _assert_generated(new_url)
    _start_database()
    _assert_fixed_password_refused(new_url)
