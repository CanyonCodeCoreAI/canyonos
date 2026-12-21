# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Manage the local CanyonOS stack: the CanyonOS API, which every command that runs or
reads a deploy here calls, its database, and the dashboard, the optional web app on it."""

from __future__ import annotations

import importlib.resources
import json
import os
import re
import secrets
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator

from canyonos import deployment, env, ports, ui
from canyonos.auth import hash_api_key
from canyonos.constants import (
    DEFAULT_API_PORT,
    DEFAULT_DASHBOARD_PORT,
    public_ip,
)
from canyonos.docker_cmd import (
    DOCKER_CLEANUP_TIMEOUT,
    DOCKER_QUICK_TIMEOUT,
    mounted_docker_socket,
)
from canyonos.errors import CommandError
from canyonos.os_support import (
    container_user,
    file_lock,
    make_private_dir,
    write_private_file,
)
from canyonos_shared.port_utils import (
    DEFAULT_MAX_PORT_ATTEMPTS,
    clashed_port,
    is_port_free,
    next_port,
)

COMPOSE_PROJECT = "canyonos-stack"
# The name `docker network connect` and every workflow group's containers reach each
# service's container by.
CONTAINER_NAMES = {
    "api": "canyonos-api",
    "db": "canyonos-db",
    "web": "canyonos-dashboard",
    "https": "canyonos-https",
}
# The volume the stack's own Postgres keeps its data in.
DB_VOLUME = "canyonos-db-data"
# The stack as a CLI before 0.2.5 started it: its compose project, folder and database
# container. `canyonos serve` moves its data and folder over, and `stop` and `clean` act
# on it too, until v0.2.6.
LEGACY_COMPOSE_PROJECT = "canyonos-dashboard"
LEGACY_STATE_DIR_NAME = "dashboard"
LEGACY_DB_CONTAINER = "canyonos-dashboard-db"
# Where that stack's database data stayed after the move, kept until `clean --all`.
LEGACY_DB_VOLUME_FILE = "legacy-db-volume"
# The names the containers of a workflow group deployed before 0.2.5 reach the api and
# db by, given as network aliases until v0.2.6.
LEGACY_NETWORK_ALIASES = {
    "api": "canyonos-dashboard-api",
    "db": "canyonos-dashboard-db",
}
API_IMAGE = env.api_image
WEB_IMAGE = env.web_image
# The services whose image the CLI picks, each with it and the variable that sets it.
SERVICE_IMAGES = {
    "api": (API_IMAGE, env.API_IMAGE_VAR),
    "web": (WEB_IMAGE, env.WEB_IMAGE_VAR),
}
LOCK_WAIT_MESSAGE = (
    "waiting for another canyonos command to finish with the CanyonOS stack"
)
# Made once per machine and kept in the stack's `.env`: the API encrypts each workflow's
# Redis password in its database with it.
SECRET_KEYS = ("CANYONOS_REDIS_PASSWORD_ENCRYPTION_KEY",)
# The machine's deploy key, made once and kept raw beside the stack's `.env`: every
# `/v1/workflow-groups` call the CLI makes sends it, and only it lets a call create a
# workflow group. The API gets its SHA-256 in DEPLOY_KEY_HASH_ENV.
DEPLOY_KEY_FILE = "deploy_key"
DEPLOY_KEY_HASH_ENV = "CANYONOS_DEPLOY_KEY_HASH"
# In the stack's `.env`: "1" while the API serves HTTPS, which `https.compose.yml` adds.
HTTPS_ENV = "CANYONOS_HTTPS"
# Also there while it does: the folder Caddy keeps its certificate in, and the user and
# group it runs as, yours, so what it writes there is yours to remove.
HTTPS_DIR_ENV = "CANYONOS_HTTPS_DIR"
HTTPS_USER_ENV = "CANYONOS_HTTPS_USER"
# The Postgres the CanyonOS API and every Global Controller use: a URL of yours, set once
# in the shell and then kept in the stack's `.env`, or else the stack's own `db`, by the
# name workflow groups' containers reach it at.
DATABASE_URL_ENV = "DATABASE_URL"
LOCAL_DATABASE_URL = "postgresql://canyonos:canyonos@canyonos-db:5432/canyonos"
# LOCAL_DATABASE_URL before 0.2.5, which a stack's `.env` may keep: counted as the
# stack's own `db` until v0.2.6.
LEGACY_LOCAL_DATABASE_URL = (
    "postgresql://canyonos:canyonos@canyonos-dashboard-db:5432/canyonos"
)
# The services the stack publishes on the host, each with the port it listens on
# in its container, the host port it starts from, and its name in a warning: the web
# app (none, as the CLI prints its address itself) and the CanyonOS API, which the CLI
# and every workflow call reach.
SERVICE_PORTS = {
    "web": (8080, DEFAULT_DASHBOARD_PORT, None),
    "api": (8080, DEFAULT_API_PORT, "the CanyonOS API"),
}
# Where the postgres image keeps its data, and the stack's database mounts DB_VOLUME.
POSTGRES_DATA = "/var/lib/postgresql/data"
# The services a workflow group's containers reach by container name on its network.
NETWORK_SERVICES = ("api", "db")
# What a deploy needs running: the API runs and stops its Global Controller.
API_SERVICES = ("db", "api")
STACK_SERVICES = (*API_SERVICES, "web")
# Caddy, in `https.compose.yml`: it serves the workflow calls on 443 while HTTPS is on.
HTTPS_SERVICE = "https"


@dataclass(frozen=True)
class ServeResult:
    """How far starting the stack got, and whether it succeeded."""

    ok: bool
    phase: str
    message: str
    url: str | None = None
    log_path: str | None = None


class PhaseFailure(Exception):
    """Raised when a step of starting the stack fails, naming the step."""

    def __init__(self, phase: str, message: str):
        super().__init__(message)
        self.phase = phase
        self.message = message


@dataclass(frozen=True)
class Stack:
    """Where the stack's files live on this machine, and the host port each of its
    services (`SERVICE_PORTS`) is published on."""

    state_dir: Path
    host_ports: dict[str, int]

    @property
    def env_path(self) -> Path:
        """Path to the machine's stack `.env`, where `canyonos serve` writes the
        stack's settings and secrets, shared by every workflow group."""
        return self.state_dir / ".env"


def _run(
    argv: list[str],
    env: dict[str, str] | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        capture_output=True,
        check=False,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=timeout,
    )


def _state_dir() -> Path:
    """The stack's folder, holding the deploy key and the Redis password encryption key,
    which must never be made again: the folder a CLI before 0.2.5 kept, moved here the
    first time it is needed, with a link left at the old path until v0.2.6."""
    home = Path.home() / ".canyonos"
    state_dir = home / "stack"
    legacy = home / LEGACY_STATE_DIR_NAME
    if not state_dir.exists() and legacy.is_dir() and not legacy.is_symlink():
        try:
            legacy.rename(state_dir)
        except FileNotFoundError:
            pass
        with suppress(OSError):
            legacy.symlink_to(state_dir.name, target_is_directory=True)
    return state_dir


@contextmanager
def stack_lock(on_wait: Callable[[], None] | None = None) -> Iterator[None]:
    """Hold the machine-wide stack lock for the duration of the block.

    Every command that starts, stops, or removes the shared stack takes it, so
    two workflow folders never interleave their compose calls, port choice, or
    secrets. Blocks until the lock is free, calling `on_wait` first when
    another command holds it. Raises PhaseFailure("validate", ...) when the
    lock file cannot be opened or locked.
    """
    state_dir = _state_dir()
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise PhaseFailure("validate", "the stack's state directory is not writable")

    with ExitStack() as held:
        try:
            held.enter_context(
                file_lock(state_dir / ".lock", wait=True, on_wait=on_wait)
            )
        except OSError as e:
            raise PhaseFailure("validate", f"could not lock the stack: {e}") from e
        yield


def _project_argv(project: str = COMPOSE_PROJECT) -> list[str]:
    """`docker compose` for the stack's project, found by name from any directory."""
    return ["docker", "compose", "-p", project]


def _compose_argv(stack: Stack, manifest: Path) -> list[str]:
    """`docker compose` for the stack with its `.env`, and the HTTPS overlay beside
    `manifest` while that `.env` turns HTTPS on. `manifest` may be the onefile binary's
    own resource path, which has `parent` but none of `Path`'s other methods."""
    overlay = manifest.parent / "https.compose.yml"
    return [
        *_project_argv(),
        "--env-file",
        str(stack.env_path),
        "-f",
        str(manifest),
        *(["-f", str(overlay)] if api_https() else []),
    ]


def _container_name(service: str) -> str:
    """The container name `stack.compose.yml` gives `service`."""
    return CONTAINER_NAMES[service]


def join_deployment_network(network: str) -> str | None:
    """Connect the stack's api and database to a workflow group's network: the api
    reaches that workflow group's Redis by name, and the workflow group's telemetry and
    endpoint reach them by theirs. Returns why it couldn't, or None once connected,
    already or now."""
    for service in NETWORK_SERVICES:
        container = _container_name(service)
        alias = ["--alias", LEGACY_NETWORK_ALIASES[service]]
        # Lowest gateway priority: a network that sorts before the stack's own would
        # otherwise take the container's default gateway and its published ports, cutting
        # every connection through them. A Docker CLI before 28 has no such flag.
        command = [
            "docker",
            "network",
            "connect",
            "--gw-priority",
            "-1",
            *alias,
            network,
            container,
        ]
        result = _run(command)
        detail = (result.stderr or result.stdout).strip()
        if result.returncode != 0 and "unknown flag" in detail:
            result = _run(["docker", "network", "connect", *alias, network, container])
            detail = (result.stderr or result.stdout).strip()
        # No database container runs while CanyonOS uses a Postgres of yours.
        missing_database = service == "db" and "No such container" in detail
        if (
            result.returncode != 0
            and "already exists in network" not in detail
            and not missing_database
        ):
            return (
                f"connecting {container} to the network {network} failed: "
                f"{detail or f'exit code {result.returncode}'}"
            )
    return None


def leave_deployment_network(network: str) -> None:
    """Disconnect the stack's api and database from a workflow group's network, so the
    network can go; one not connected, or a Docker that doesn't answer in time, is left
    to the network removal that follows to report."""
    for service in NETWORK_SERVICES:
        try:
            _run(
                [
                    "docker",
                    "network",
                    "disconnect",
                    "--force",
                    network,
                    _container_name(service),
                ],
                timeout=DOCKER_CLEANUP_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            pass


def _deployment_networks() -> list[str]:
    """The name of every workflow group's network on this machine."""
    listed = _run(
        [
            "docker",
            "network",
            "ls",
            "--filter",
            f"label={deployment.ROLE_LABEL}={deployment.NETWORK_ROLE}",
            "--format",
            "{{.Name}}",
        ]
    )
    return listed.stdout.split()


def _leave_deployment_networks() -> None:
    """Disconnect a stopped stack from every workflow group's network before it starts.
    Docker Desktop publishes the api's port through one of the networks the container
    starts on, and loses it for the host once that network is disconnected, so the api
    must start on its own network only and join the workflow groups' afterwards."""
    for network in _deployment_networks():
        leave_deployment_network(network)


def _join_deployment_networks() -> None:
    """Connect a just-started stack to every workflow group's network, so
    workflow groups already running keep their API when compose recreates it."""
    for network in _deployment_networks():
        join_deployment_network(network)


def running_web_port() -> int | None:
    """The host port an already-running `web` container (the dashboard) owns, if any
    -- so re-running `canyonos serve` reconnects to the same stack instead of
    picking a new port out from under it."""
    return _published_port("web", SERVICE_PORTS["web"][0])


def running_api_port() -> int | None:
    """The host port an already-running CanyonOS API container owns, if any."""
    return _published_port("api", SERVICE_PORTS["api"][0])


def running_api_database_url() -> str | None:
    """The DATABASE_URL the CanyonOS API container runs with, or None when there is no
    such container."""
    result = _run(
        [
            "docker",
            "container",
            "inspect",
            "--format",
            "{{json .Config.Env}}",
            _container_name("api"),
        ]
    )
    if result.returncode != 0:
        return None
    variables = dict(line.partition("=")[::2] for line in json.loads(result.stdout))
    return variables.get(DATABASE_URL_ENV)


def running_api_image() -> str | None:
    """The ID of the image the CanyonOS API container runs from, or None when there is
    no such container."""
    try:
        result = _run(
            [
                "docker",
                "container",
                "inspect",
                "--format",
                "{{.Image}}",
                _container_name("api"),
            ]
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _published_port(service: str, container_port: int) -> int | None:
    """The host port the running stack's `service` publishes `container_port`
    on, or None when it isn't running."""
    try:
        result = _run(["docker", "container", "inspect", _container_name(service)])
    except OSError:
        return None
    if result.returncode != 0:
        return None

    try:
        containers = json.loads(result.stdout)
        bindings = (
            containers[0]["NetworkSettings"]["Ports"].get(f"{container_port}/tcp") or []
        )
    except (IndexError, KeyError, TypeError, json.JSONDecodeError):
        return None

    for binding in bindings:
        if binding.get("HostIp") in {"127.0.0.1", "0.0.0.0", "::"}:
            try:
                return int(binding["HostPort"])
            except (KeyError, TypeError, ValueError):
                continue
    return None


def _ports_path() -> Path:
    return _state_dir() / "ports.json"


def _saved_service_ports() -> dict[str, int]:
    """The ports picked last, by service; empty before the first pick."""
    try:
        saved = json.loads(_ports_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(saved, dict):
        return {}
    return {
        service: port
        for service, port in saved.items()
        if service in SERVICE_PORTS and isinstance(port, int)
    }


def _save_service_ports(picked: dict[str, int]) -> None:
    _state_dir().mkdir(parents=True, exist_ok=True)
    _ports_path().write_text(json.dumps(picked) + "\n", encoding="utf-8")


def _pinned(dashboard_port: int | None) -> dict[str, int]:
    """The services whose port the config sets: `web`, by `dashboard_port`."""
    return {"web": dashboard_port} if dashboard_port else {}


def service_ports(dashboard_port: int | None = None) -> dict[str, int]:
    """The host ports the stack's services are on, by service: a running
    stack's, else the ones it starts on next: `dashboard_port` (the config's) for
    `web`, else the ones picked last, else their defaults."""
    saved = {**_saved_service_ports(), **_pinned(dashboard_port)}
    return {
        service: _published_port(service, container_port) or saved.get(service, default)
        for service, (container_port, default, _what) in SERVICE_PORTS.items()
    }


def pick_service_ports(
    claims: dict[int, str] | None = None,
    dashboard_port: int | None = None,
    services: tuple[str, ...] = tuple(SERVICE_PORTS),
) -> dict[str, int]:
    """Pick and save the host ports the stack's `services` start on, under
    `ports.held()`: a running stack's, else `dashboard_port` for `web` as it is
    (`_validate` refuses it when taken), else the defaults when they are free and not
    in `claims` (by default, what the rest of CanyonOS here claims), else the next
    port that is. A service not among `services` keeps the port it has, or the one it
    starts on next, without a pick, so bringing up the API alone never moves the web
    app's port."""
    claims = dict(ports.claimed(picking_stack=True) if claims is None else claims)
    saved = _saved_service_ports()
    pinned = _pinned(dashboard_port)
    picked = {}
    for service, (container_port, default, what) in SERVICE_PORTS.items():
        port = _published_port(service, container_port) or pinned.get(service)
        if port is None and service in services:
            port = ports.pick(default, what, claims)
        if port is None:
            port = saved.get(service, default)
        claims[port] = ports.STACK
        picked[service] = port
    if picked != saved:
        _save_service_ports(picked)
    return picked


def _validate(configured_port: int | None, services: tuple[str, ...]) -> Stack:
    """Checks docker is usable and the state dir is writable, then returns a
    Stack on the running stack's ports, else on the ones
    `pick_service_ports` picks, with `configured_port` for the web (failing when it
    is taken and the web app is among `services`)."""
    if shutil.which("docker") is None:
        raise PhaseFailure("validate", "docker is not on PATH")

    try:
        if _run(["docker", "info"]).returncode != 0:
            raise PhaseFailure("validate", "docker daemon or socket is unavailable")
        if _run(["docker", "compose", "version"]).returncode != 0:
            raise PhaseFailure("validate", "docker compose is unavailable")
    except OSError:
        raise PhaseFailure("validate", "docker daemon or socket is unavailable")

    state_dir = _state_dir()
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        probe_path = state_dir / ".write-probe"
        with open(probe_path, "w", encoding="utf-8") as probe:
            probe.write("")
        probe_path.unlink()
    except OSError:
        raise PhaseFailure("validate", "the stack's state directory is not writable")

    # Past the ports the rest of CanyonOS here holds or picked, such as an endpoint's
    # that Docker publishes only once its deploy gets that far.
    with ports.held():
        claims = ports.claimed(picking_stack=True)
        if (
            configured_port
            and "web" in services
            and running_web_port() is None
            and (configured_port in claims or not is_port_free(configured_port))
        ):
            raise PhaseFailure(
                "validate",
                f"Port {configured_port} is taken. Change `dashboard_port`, or remove "
                "it so CanyonOS picks a free port.",
            )
        try:
            picked = pick_service_ports(claims, configured_port, services)
        except RuntimeError as e:
            raise PhaseFailure("validate", str(e)) from e

    return Stack(state_dir, picked)


def _env_value(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def _read_existing_secret(env_path: Path, key: str) -> str | None:
    """The value `key` already has in the stack's `.env`, so a secret made once stays the
    same across `canyonos serve` runs; None when the file or the value is missing."""
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None

    for line in lines:
        name, separator, value = line.partition("=")
        if separator and name == key and _env_value(value):
            return _env_value(value)
    return None


def api_deploy_key_hash() -> str | None:
    """The hash of the deploy key the CanyonOS API was last started with, or None when
    it was never started here or was started by a CLI before deploy keys."""
    return _read_existing_secret(_state_dir() / ".env", DEPLOY_KEY_HASH_ENV)


def api_https() -> bool:
    """True when the CanyonOS API was last started serving HTTPS, as the stack's `.env`
    records: what `canyonos serve`, the boot command and the commands that only read or
    stop a deploy start it with again."""
    return _read_existing_secret(_state_dir() / ".env", HTTPS_ENV) == "1"


def https_on(configured: bool) -> bool:
    """Whether the API serves HTTPS, for a workflow group whose `https` is `configured`:
    only on a machine with a public IP, the one address Let's Encrypt certifies."""
    return configured and public_ip() is not None


def https_dir() -> Path:
    """Where Caddy keeps its ACME account and certificates, so a restart reuses them."""
    return Path.home() / ".canyonos" / "https"


def _https_env(https: bool) -> dict[str, str]:
    """The stack's `.env` entries for HTTPS: off, or on with Caddy's folder, made here
    by you, and your user and group for Caddy to run as."""
    if not https:
        return {HTTPS_ENV: "0"}
    https_dir().mkdir(exist_ok=True)
    return {
        HTTPS_ENV: "1",
        HTTPS_DIR_ENV: str(https_dir()),
        HTTPS_USER_ENV: container_user(),
    }


def deploy_key() -> str:
    """This machine's deploy key, kept in the stack's folder under `~/.canyonos`
    and readable only by you; made there the first time it is needed, by whichever
    command gets there first. Raises CommandError when it can't be read or made."""
    path = _state_dir() / DEPLOY_KEY_FILE
    try:
        if not path.exists():
            make_private_dir(path.parent)
            staged = path.with_name(f".{DEPLOY_KEY_FILE}-{secrets.token_hex(8)}")
            write_private_file(staged, secrets.token_hex(32) + "\n")
            try:
                # A link is made whole or not at all, and never over a key another
                # command made meanwhile.
                os.link(staged, path)
            except FileExistsError:
                pass
            finally:
                staged.unlink(missing_ok=True)
        key = path.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise CommandError(
            f"Could not read or make the deploy key {path}: {error.strerror or error}"
        ) from error
    if not key:
        raise CommandError(
            f"The deploy key {path} is empty. Remove it, then run `canyonos serve`, "
            "which makes a new one and restarts the CanyonOS API with it."
        )
    return key


def _stack_secrets(env_path: Path) -> dict[str, str]:
    """Each of the stack's secrets: the one its `.env` already holds, or a new random one."""
    return {
        key: _read_existing_secret(env_path, key) or secrets.token_urlsafe(32)
        for key in SECRET_KEYS
    }


def _api_database_url(env_path: Path) -> str:
    """The CanyonOS API's database: the URL of yours the stack's `.env` keeps, whatever
    the shell holds; else the shell's DATABASE_URL, which is then kept; else the stack's
    own `db`. A shell with another URL only gets a warning naming the file to change."""
    kept = _read_existing_secret(env_path, DATABASE_URL_ENV)
    shell = os.environ.get(DATABASE_URL_ENV)
    if not kept or kept in {LOCAL_DATABASE_URL, LEGACY_LOCAL_DATABASE_URL}:
        return shell or LOCAL_DATABASE_URL
    if shell and shell != kept:
        ui.warn(
            "DATABASE_URL in this shell is not the CanyonOS API's database, which "
            f"CanyonOS keeps using: change it in {env_path} to use another."
        )
    return kept


def _env_line(key: str, value: str) -> str:
    if " " in value or "#" in value:
        return f'{key}="{value}"\n'
    return f"{key}={value}\n"


def _prepare(
    stack: Stack, https: bool, database_url: str
) -> tuple[dict[str, str], str]:
    try:
        make_private_dir(stack.state_dir)
        managed_env = {
            **_stack_secrets(stack.env_path),
            "CANYONOS_API_IMAGE": API_IMAGE,
            "CANYONOS_WEB_IMAGE": WEB_IMAGE,
            **{
                f"CANYONOS_{service.upper()}_PORT": str(port)
                for service, port in stack.host_ports.items()
            },
            # Where callers reach the API, which it reports workflow URLs under: this
            # machine's public IP on EC2, else loopback, as the web app's address.
            "CANYONOS_PUBLIC_HOST": public_ip() or "127.0.0.1",
            **_https_env(https),
            DATABASE_URL_ENV: database_url,
            DEPLOY_KEY_HASH_ENV: hash_api_key(deploy_key()),
            # The API runs each workflow group's Global Controller through the same
            # engine the CLI created that container on.
            "CANYONOS_DOCKER_SOCKET": mounted_docker_socket(),
        }
        write_private_file(
            stack.env_path,
            "".join(_env_line(key, value) for key, value in managed_env.items()),
        )
        (stack.state_dir / "stack.json").write_text(
            json.dumps(
                {
                    "schema_version": 5,
                    "version": env.VERSION,
                    "compose_project": COMPOSE_PROJECT,
                }
            )
            + "\n",
            encoding="utf-8",
        )
    except (OSError, RuntimeError, ValueError):
        raise PhaseFailure("prepare", "could not prepare the stack's state directory")

    return managed_env, "stack state prepared"


def _command_failure_message(
    message: str,
    result: subprocess.CompletedProcess[str],
    managed_env: dict[str, str],
) -> str:
    detail = next(
        (line.strip() for line in reversed(result.stderr.splitlines()) if line.strip()),
        None,
    )
    if detail is None:
        return message
    return f"{message}: {_redact_logs(detail, *_secret_values(managed_env))}"


def _start_failure_message(
    result: subprocess.CompletedProcess[str], managed_env: dict[str, str]
) -> str:
    """Say why `docker compose up` failed, naming the port when another process or
    container already holds one the stack publishes."""
    port = clashed_port(result.stderr)
    if port:
        return f"port {port} is already in use by another process or container"
    return _command_failure_message("docker compose up failed", result, managed_env)


def _compose_env(managed_env: dict[str, str]) -> dict[str, str]:
    # Compose prefers the process environment over --env-file, so a shell's
    # CANYONOS_API_IMAGE=local would beat the resolved image ref we wrote.
    return {**os.environ, **managed_env}


def _pull(
    stack: Stack,
    manifest: Path,
    managed_env: dict[str, str],
    services: tuple[str, ...],
) -> str:
    """Pull the images of `services` the machine lacks, so starting the API alone needs
    no web app image."""
    try:
        result = _run(
            [*_compose_argv(stack, manifest), "pull", "--policy", "missing", *services],
            env=_compose_env(managed_env),
        )
    except OSError:
        raise PhaseFailure("pull", "could not run docker compose pull")
    if result.returncode != 0:
        failure = _command_failure_message(
            "docker compose pull failed", result, managed_env
        )
        missing = _missing_images(services)
        raise PhaseFailure("pull", _missing_message(missing, failure) or failure)
    return "stack images pulled"


def _image_here(image: str) -> bool:
    """Whether the Docker engine has `image`; True when it can't say, so a pull that
    failed for another reason is not blamed on it."""
    try:
        inspected = _run(
            ["docker", "image", "inspect", image], timeout=DOCKER_QUICK_TIMEOUT
        )
    except (OSError, subprocess.TimeoutExpired):
        return True
    return inspected.returncode == 0


def _missing_images(services: tuple[str, ...]) -> list[tuple[str, str]]:
    """The images the CLI picks for `services` that this machine does not have, each
    with the variable that sets it."""
    return [
        SERVICE_IMAGES[service]
        for service in services
        if service in SERVICE_IMAGES and not _image_here(SERVICE_IMAGES[service][0])
    ]


def _missing_message(missing: list[tuple[str, str]], failure: str) -> str:
    """Say which of the stack's images a failed pull (`failure`) left missing and how
    to get one, for `canyonos serve` and every command that starts the API; "" when
    none is missing."""
    if not missing:
        return ""
    images = " and ".join(image for image, _variable in missing)
    if env.is_production:
        fix = "Check that this machine can pull it."
    else:
        variables = " and ".join(variable for _image, variable in missing)
        fix = (
            f"Point {variables} at an image this machine has, or build this "
            "checkout's with `bun run canyonos:dev` and retry with `cli-dev` in that shell."
        )
    verb = "are" if len(missing) > 1 else "is"
    return f"{images} {verb} not on this machine and could not be pulled ({failure}). {fix}"


def _remove(
    stack: Stack,
    manifest: Path,
    managed_env: dict[str, str],
    services: tuple[str, ...],
) -> None:
    """Stop and remove the containers of `services`, so `_start` makes new ones; a
    service with none has nothing to remove."""
    if not services:
        return
    try:
        result = _run(
            [*_compose_argv(stack, manifest), "rm", "--stop", "--force", *services],
            env=_compose_env(managed_env),
        )
    except OSError:
        raise PhaseFailure("start", "could not run docker compose rm")
    if result.returncode != 0:
        raise PhaseFailure(
            "start",
            _command_failure_message("docker compose rm failed", result, managed_env),
        )


def _project_has_containers(stack: Stack, manifest: Path) -> bool:
    try:
        result = _run([*_compose_argv(stack, manifest), "ps", "-aq"])
    except OSError:
        return False
    return result.returncode == 0 and bool(result.stdout.strip())


def _start(
    stack: Stack,
    manifest: Path,
    managed_env: dict[str, str],
    services: tuple[str, ...],
    movable: bool,
    https: bool,
) -> tuple[Stack, dict[str, str]]:
    """Run `docker compose up` for `services`, with what they depend on, and return the
    stack and env it started with. A port
    Docker refuses moves to the next one the rest of CanyonOS here doesn't claim, the
    web port only when `movable` (no `dashboard_port`), so only a port Docker holds
    is chosen. A container of a service the compose files no longer hold, as Caddy's
    once HTTPS is off, is removed."""
    others = frozenset(ports.claimed(picking_stack=True))
    for _ in range(DEFAULT_MAX_PORT_ATTEMPTS):
        try:
            result = _run(
                [
                    *_compose_argv(stack, manifest),
                    "up",
                    "-d",
                    "--remove-orphans",
                    "--wait",
                    "--wait-timeout",
                    "180",
                    *services,
                ],
                env=_compose_env(managed_env),
            )
        except OSError:
            raise PhaseFailure("start", "could not run docker compose up")
        if result.returncode == 0:
            return stack, managed_env
        clashed = clashed_port(result.stderr)
        service = next(
            (
                service
                for service, port in stack.host_ports.items()
                if port == clashed and (movable or service != "web")
            ),
            None,
        )
        if service is None:
            raise PhaseFailure("start", _start_failure_message(result, managed_env))
        moved = next_port(clashed, others | set(stack.host_ports.values()))
        stack = replace(stack, host_ports={**stack.host_ports, service: moved})
        _save_service_ports(stack.host_ports)
        managed_env, _ = _prepare(stack, https, managed_env[DATABASE_URL_ENV])
    raise PhaseFailure(
        "start", f"no free port found after {DEFAULT_MAX_PORT_ATTEMPTS} attempts"
    )


def _endpoint_healthy(url: str, timeout: float = 5) -> bool:
    """True if `url` answers 200 right now -- one attempt, no retry."""
    try:
        response = urllib.request.urlopen(url, timeout=timeout)
        try:
            return response.status == 200
        finally:
            response.close()
    except (OSError, urllib.error.URLError):
        return False


def _container_health(name: str) -> str | None:
    """The container's Docker healthcheck status (e.g. "healthy"), or None if
    it has none, isn't running, or doesn't exist."""
    result = _run(["docker", "inspect", "-f", "{{.State.Health.Status}}", name])
    if result.returncode != 0:
        return None
    status = result.stdout.strip()
    return status if status and status != "<no value>" else None


def dashboard_url(port: int) -> str:
    """Where people open the dashboard: this machine's public IP on EC2, else loopback."""
    return f"http://{public_ip() or '127.0.0.1'}:{port}"


def _health_urls(host_ports: dict[str, int], services: tuple[str, ...]) -> list[str]:
    """What answers 200 once `services` are up: the API on its own port once its
    database is ready, and the web app with the API behind its proxy when the web app
    is among them."""
    urls = [f"http://127.0.0.1:{host_ports['api']}/v1/readyz"]
    if "web" in services:
        web_url = f"http://127.0.0.1:{host_ports['web']}"
        urls += [f"{web_url}/healthz", f"{web_url}/api/v1/healthz"]
    return urls


def _verify(host_ports: dict[str, int], services: tuple[str, ...]) -> None:
    urls = _health_urls(host_ports, services)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if all(_endpoint_healthy(url) for url in urls):
            return
        time.sleep(1)
    raise PhaseFailure(
        "verify", "the stack's health checks did not return 200 within 30 seconds"
    )


def _secret_values(managed_env: dict[str, str]) -> list[str]:
    return [
        managed_env[key]
        for key in (*SECRET_KEYS, DEPLOY_KEY_HASH_ENV)
        if managed_env[key]
    ]


def _redact_logs(logs: str, *secret_values: str) -> str:
    redacted = logs
    for secret in secret_values:
        redacted = redacted.replace(secret, "[redacted]")
    return re.sub(r"://[^/\s@]+@", "://[redacted]@", redacted)


def _capture_failure_logs(
    stack: Stack, manifest: Path, managed_env: dict[str, str]
) -> Path:
    """Save the stack's recent logs, secrets removed, and return the file's path."""
    try:
        result = _run(
            [*_compose_argv(stack, manifest), "logs", "--no-color", "--tail", "200"]
        )
        logs = f"{result.stdout}\n{result.stderr}"
    except OSError:
        logs = "Unable to collect docker compose logs."

    log_dir = stack.state_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    log_path = log_dir / f"serve-{timestamp}.log"
    write_private_file(
        log_path,
        _redact_logs(logs, *_secret_values(managed_env)),
    )
    return log_path


def _cleanup(stack: Stack, manifest: Path) -> None:
    """Remove the containers a failed first start made, never the database's volume,
    which may hold the data `_adopt_legacy_stack` just moved."""
    try:
        _run([*_compose_argv(stack, manifest), "down"])
    except OSError:
        return


def _legacy_containers() -> list[str]:
    """The containers of the stack a CLI before 0.2.5 started, running or not."""
    try:
        listed = _run(
            [
                "docker",
                "ps",
                "--all",
                "--filter",
                f"label=com.docker.compose.project={LEGACY_COMPOSE_PROJECT}",
                "--format",
                "{{.Names}}",
            ]
        )
    except OSError:
        return []
    return listed.stdout.split() if listed.returncode == 0 else []


def _inspect(container: str, template: str) -> str:
    result = _run(["docker", "container", "inspect", "--format", template, container])
    return result.stdout.strip() if result.returncode == 0 else ""


def _has_data(volume: str, image: str) -> bool:
    """Whether `volume` exists and holds anything, looked at with `image`'s shell."""
    if _run(["docker", "volume", "inspect", volume]).returncode != 0:
        return False
    listed = _run(
        ["docker", "run", "--rm", "--entrypoint", "ls", "-v", f"{volume}:/data", image]
        + ["-A", "/data"]
    )
    return listed.returncode != 0 or bool(listed.stdout.strip())


def _copy_legacy_database(image: str) -> None:
    """Copy the stopped LEGACY_DB_CONTAINER's data into DB_VOLUME, made here with the
    labels compose gives the volume it makes. A copy that fails leaves no volume, so
    the next start tries again. Raises PhaseFailure."""
    _run(
        [
            "docker",
            "volume",
            "create",
            "--label",
            f"com.docker.compose.project={COMPOSE_PROJECT}",
            "--label",
            "com.docker.compose.volume=db-data",
            DB_VOLUME,
        ]
    )
    copied = _run(
        [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "cp",
            "--volumes-from",
            LEGACY_DB_CONTAINER,
            "-v",
            f"{DB_VOLUME}:/to",
            image,
            "-a",
            f"{POSTGRES_DATA}/.",
            "/to/",
        ]
    )
    if copied.returncode != 0:
        _run(["docker", "volume", "rm", DB_VOLUME])
        detail = (copied.stderr or copied.stdout).strip()
        raise PhaseFailure(
            "migrate",
            f"could not copy the database of {LEGACY_DB_CONTAINER} into {DB_VOLUME}: "
            f"{detail or f'exit code {copied.returncode}'}. It is stopped and whole; "
            "run `canyonos serve` to try again.",
        )


def _keep_legacy_volume(volume: str) -> None:
    """Record the volume the old database's data stays in, for `clean --all`."""
    path = _state_dir() / LEGACY_DB_VOLUME_FILE
    try:
        kept = path.read_text(encoding="utf-8").split()
    except OSError:
        kept = []
    if volume not in kept:
        path.write_text("\n".join([*kept, volume]) + "\n", encoding="utf-8")


def _adopt_legacy_stack(local_database: bool) -> None:
    """Move the stack a CLI before 0.2.5 started to this one's names, once, until
    v0.2.6. With this stack's own database, copy the old database's data into
    DB_VOLUME while that holds nothing yet, then remove the old containers, which hold
    this stack's ports. The old data stays in its volume until `clean --all`. Raises
    PhaseFailure("migrate", ...), leaving the old stack stopped and whole."""
    containers = _legacy_containers()
    if not containers:
        return
    legacy = _project_argv(LEGACY_COMPOSE_PROJECT)
    if _run([*legacy, "stop"]).returncode != 0:
        raise PhaseFailure("migrate", f"could not stop {LEGACY_COMPOSE_PROJECT}")
    if LEGACY_DB_CONTAINER in containers:
        image = _inspect(LEGACY_DB_CONTAINER, "{{.Config.Image}}")
        volume = _inspect(
            LEGACY_DB_CONTAINER,
            f'{{{{range .Mounts}}}}{{{{if eq .Destination "{POSTGRES_DATA}"}}}}'
            "{{.Name}}{{end}}{{end}}",
        )
        if local_database and not _has_data(DB_VOLUME, image):
            _copy_legacy_database(image)
            ui.ok(
                f"Moved the CanyonOS database from {LEGACY_DB_CONTAINER} to {DB_VOLUME}"
            )
        if volume:
            _keep_legacy_volume(volume)
            ui.hint(
                f"Its data before 0.2.5 stays in the Docker volume {volume}, which "
                "`canyonos clean --all` removes."
            )
    if _run([*legacy, "down"]).returncode != 0:
        raise PhaseFailure("migrate", f"could not remove {LEGACY_COMPOSE_PROJECT}")


def _stack_compose_command(
    command: list[str], *leftover_flags: str, project: str = COMPOSE_PROJECT
) -> bool:
    """Run `docker compose <command>` on the stack's project, then confirm it worked.

    Compose finds the project's containers by their labels, so this needs
    neither the project's `.env` nor the manifest. True only when `ps` with
    `leftover_flags` lists none of them afterward; a missing stack is
    already the desired end state.
    """
    try:
        if _run([*_project_argv(project), *command]).returncode != 0:
            return False
        leftover = _run([*_project_argv(project), "ps", "-q", *leftover_flags])
    except OSError:
        return False
    return leftover.returncode == 0 and not leftover.stdout.strip()


def _locked_stack_compose_command(command: list[str], *leftover_flags: str) -> bool:
    """`_stack_compose_command` under the stack lock, on the stack and on the one a CLI
    before 0.2.5 left (until v0.2.6); False when the lock or either fails."""
    try:
        with stack_lock():
            return all(
                [
                    _stack_compose_command(command, *leftover_flags),
                    _stack_compose_command(
                        command, *leftover_flags, project=LEGACY_COMPOSE_PROJECT
                    ),
                ]
            )
    except PhaseFailure:
        return False


def stop_stack() -> bool:
    """`docker compose stop` -- halts web/api/db, keeping them for a later `canyonos serve`."""
    return _locked_stack_compose_command(["stop"])


def _remove_volumes() -> bool:
    """Remove the database's volume and the ones `_adopt_legacy_stack` kept."""
    path = _state_dir() / LEGACY_DB_VOLUME_FILE
    try:
        volumes = path.read_text(encoding="utf-8").split()
    except OSError:
        volumes = []
    removed = True
    for volume in [DB_VOLUME, *volumes]:
        if _run(["docker", "volume", "inspect", volume]).returncode != 0:
            continue
        removed = _run(["docker", "volume", "rm", volume]).returncode == 0 and removed
    if removed:
        path.unlink(missing_ok=True)
    return removed


def teardown_stack() -> bool:
    """`docker compose down` -- removes the stack's web/api/db containers entirely,
    with the database's data."""
    removed = _locked_stack_compose_command(["down", "--volumes"], "--all")
    return _remove_volumes() and removed


def run_stack(
    phase_reporter: Callable[[str, str], None] | None,
    configured_port: int | None,
    renewed: tuple[str, ...] = (),
    services: tuple[str, ...] = STACK_SERVICES,
    *,
    https: bool,
) -> ServeResult:
    """Start `services` of the local stack, with what they depend on, for `canyonos
    serve` and `canyonos deploy`, reporting each step; on failure, save the logs and
    remove what this run started. Its API takes this machine's deploy key, made here
    the first time, on its `/v1/workflow-groups` routes; each workflow group's own key
    is its Global Controller's and the API's database's, never the stack's. The
    `renewed` services start in new containers even when they run, as the api does for
    `canyonos serve` and for a deploy whose API runs another image or deploy key. The
    result's URL is the dashboard's when `services` hold the web app. With `https`,
    Caddy starts beside the API and serves the workflow calls on 443.

    The whole run holds the stack lock, so a concurrent serve, stop, or clean
    from another workflow folder waits for it rather than racing it.
    """

    def report(result: ServeResult) -> None:
        if phase_reporter is not None:
            phase_reporter(result.phase, result.message)

    stack: Stack | None = None
    managed_env: dict[str, str] | None = None
    manifest: Path | None = None
    # Whether the stack predates this serve, so a failure only tears down what
    # this run brought up. Read once, before anything here can change it.
    had_containers = False
    with ExitStack() as resources:
        try:
            resources.enter_context(
                stack_lock(
                    lambda: report(ServeResult(True, "validate", LOCK_WAIT_MESSAGE))
                )
            )
            database_url = _api_database_url(_state_dir() / ".env")
            if database_url != LOCAL_DATABASE_URL:
                services = tuple(service for service in services if service != "db")
            _adopt_legacy_stack(local_database="db" in services)
            stack = _validate(configured_port, services)
            report(ServeResult(True, "validate", "stack prerequisites validated"))

            managed_env, prepare_message = _prepare(stack, https, database_url)
            if https and "api" in services:
                services = (*services, HTTPS_SERVICE)
            report(ServeResult(True, "prepare", prepare_message))

            manifest_resource = importlib.resources.files("canyonos").joinpath(
                "stack.compose.yml"
            )
            manifest = resources.enter_context(
                importlib.resources.as_file(manifest_resource)
            )
            had_containers = _project_has_containers(stack, manifest)

            report(
                ServeResult(True, "pull", _pull(stack, manifest, managed_env, services))
            )

            # Only an api that starts here must start off the workflow groups' networks.
            # A running one keeps them: it reads each running workflow group's Redis over
            # them, and a deploy reads its status through it while the web app starts.
            if "api" in renewed or running_api_port() is None:
                _leave_deployment_networks()
            _remove(stack, manifest, managed_env, renewed)
            stack, managed_env = _start(
                stack,
                manifest,
                managed_env,
                services,
                movable=not configured_port,
                https=https,
            )
            _join_deployment_networks()
            report(ServeResult(True, "start", "stack started"))

            _verify(stack.host_ports, services)
            url = dashboard_url(stack.host_ports["web"]) if "web" in services else None
            report(ServeResult(True, "verify", "stack health checks passed", url))
            return ServeResult(True, "verify", "stack health checks passed", url)
        except PhaseFailure as failure:
            log_path = None
            if (
                failure.phase in {"pull", "start", "verify"}
                and stack
                and managed_env
                and manifest
            ):
                log_path = _capture_failure_logs(stack, manifest, managed_env)
                if not had_containers:
                    _cleanup(stack, manifest)
            return ServeResult(
                False,
                failure.phase,
                failure.message,
                None,
                str(log_path) if log_path else None,
            )
