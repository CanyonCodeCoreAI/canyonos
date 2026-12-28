# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The venv target: the workflow group runs as processes on this machine, with no
Docker or web dashboard. The CLI runs the CanyonOS API from this checkout or its
release, and the API starts the Global Controller with the env file the CLI writes."""

import contextlib
import importlib.util
import io
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from pathlib import Path

from uv import find_uv_bin

from canyonos import workflow_group, internal_ca, ports, records, tools, ui
from canyonos.api import (
    CLEAN_REQUEST_TIMEOUT_SECONDS,
    delete_workflow_group,
    docker_api_headers,
    is_running,
    list_workflow_groups,
    put_registration,
    workflow_group_status,
)
from canyonos.auth import API_KEY_HASH_ENV, hash_api_key
from canyonos.constants import (
    existing_config_path,
    local_redis_port,
    read_config,
    workflow_group_config_path,
)
from canyonos.stack import (
    REDIS_ENCRYPTION_KEY_ENV,
    PhaseFailure,
    _endpoint_healthy,
    _stack_secrets,
    _verify,
    deploy_key,
)
from canyonos.env import VERSION
from canyonos.errors import CommandError
from canyonos.init import DATABASE_URL_ENV
from canyonos.os_support import make_private_dir, spawn_detached, write_private_file
from canyonos.routers import tell_routers
from canyonos.targets import delete_each
from canyonos_shared import docker_names
from canyonos_shared.port_utils import claim_ports
from canyonos_shared.redis_address import (
    DEFAULT_REDIS_PORT,
    REDIS_HOST_ENV,
    REDIS_PORT_ENV,
)
from canyonos_shared.redis_users import PASSWORD_ENV

VENV_DIR = Path.home() / ".canyonos" / "venv"
# The pid and port of this machine's CanyonOS API, from its start until `stop --all`.
API_JSON = VENV_DIR / "api.json"
# packages/api of the checkout this CLI runs from.
API_DIR = Path(__file__).resolve().parents[3] / "api"
# The API keeps each workflow group's files in a folder named by its workflow_group_id.
WORKSPACE_DIR = VENV_DIR / "workspace"
# First on the PATH of the API and the Global Controllers it starts.
BIN_DIR = VENV_DIR / "bin"
# Without DATABASE_URL, the API serves a PGlite database in this folder on a Unix socket.
DATABASE_DIR = VENV_DIR / "database"
RELEASE_URL = (
    "https://github.com/CanyonCodeCoreAI/canyonos/releases/download/v{version}/{asset}"
)


def _release_archive(name):
    """This CLI's release's `name` archive for this machine, downloaded."""
    system, arch = tools.this_platform()
    system = {"darwin": "macos"}.get(system, system)
    arch = {"amd64": "x86_64"}.get(arch, arch)
    asset = f"{name}-{system}-{arch}.tar.gz"
    with ui.status(f"Downloading {asset}..."):
        return tools._download(RELEASE_URL.format(version=VERSION, asset=asset))


def _install_uv_and_redis_server(path):
    """Copy the uv that comes with this CLI into BIN_DIR, and download redis-server
    there from this CLI's release unless `path` has one."""
    uv = Path(find_uv_bin())
    tools.write_program(BIN_DIR / uv.name, uv.read_bytes())
    if not shutil.which("redis-server", path=path):
        archive = _release_archive("canyonos-redis")
        tools.write_program(
            BIN_DIR / "redis-server",
            tools._extract(archive, "redis-server", is_zip=False),
        )


def _core_python():
    """The Python the API runs the Global Controller with: this CLI's own when it has
    canyonos_core, else that of a venv in VENV_DIR with this CLI's canyonos-core."""
    if importlib.util.find_spec("canyonos_core"):
        return sys.executable
    core = VENV_DIR / f"core-{VERSION}"
    python = core / "bin" / "python"
    with ui.status(f"Installing canyonos-core {VERSION} in {core}..."):
        for args in (
            ["venv", "--allow-existing", "--python", "3.12", str(core)],
            ["pip", "install", "--python", str(python), f"canyonos-core=={VERSION}"],
        ):
            if subprocess.run([find_uv_bin(), "--quiet", *args]).returncode:
                raise CommandError(
                    f"uv couldn't install canyonos-core {VERSION} in {core}: see its "
                    "error above"
                )
    return str(python)


def _api_command():
    """How to start this machine's CanyonOS API, and in which folder: from this
    checkout with bun, else from this CLI's release, downloaded once."""
    if (API_DIR / "src" / "server.ts").exists():
        return ["bun", "run", "src/server.ts"], API_DIR
    release = VENV_DIR / f"api-{VERSION}"
    if not release.exists():
        partial = release.with_name(release.name + ".partial")
        archive = io.BytesIO(_release_archive("canyonos-api"))
        # nosemgrep: trailofbits.python.tarfile-extractall-traversal.tarfile-extractall-traversal  # noqa: ERA001
        with tarfile.open(fileobj=archive, mode="r:gz") as files:
            files.extractall(partial, filter="data")
        os.replace(partial, release)
    return [str(release / "canyonos-api" / "canyonos-api")], release / "canyonos-api"


def _ensure_api():
    """The port of this machine's CanyonOS API: the one `api.json` records while its
    process runs and answers, else that of a new one it starts."""
    with contextlib.suppress(OSError, ValueError):
        running = json.loads(API_JSON.read_text(encoding="utf-8"))
        os.kill(running["pid"], 0)
        if _endpoint_healthy(f"http://127.0.0.1:{running['port']}/v1/healthz"):
            return running["port"]
    make_private_dir(VENV_DIR)
    otelcol_dir = tools.path(tools.OTELCOL).parent
    path = os.pathsep.join((str(BIN_DIR), str(otelcol_dir), os.environ["PATH"]))
    _install_uv_and_redis_server(path)
    core_python = _core_python()
    command, cwd = _api_command()
    with ports.held():
        port = ports.pick(8080, "CanyonOS API", ports.claimed())
        claim_ports([port])
    api_secrets = _stack_secrets(VENV_DIR / "api.env", (REDIS_ENCRYPTION_KEY_ENV,))
    write_private_file(
        VENV_DIR / "api.env",
        "".join(f"{name}={value}\n" for name, value in api_secrets.items()),
    )
    env = {
        "PATH": path,
        "HOME": str(Path.home()),
        "NODE_ENV": "production",
        "PORT": str(port),
        "HOST": "127.0.0.1",
        "API_URL": f"http://127.0.0.1:{port}",
        "CANYONOS_TARGET": "venv",
        "DOCKER_SOCKET": "",
        REDIS_HOST_ENV: "127.0.0.1",
        "CANYONOS_WORKSPACE_DIR": str(WORKSPACE_DIR),
        "CANYONOS_CORE_PYTHON": core_python,
        DATABASE_URL_ENV: os.environ.get(DATABASE_URL_ENV) or str(DATABASE_DIR),
        "REDIS_PASSWORD_ENCRYPTION_KEY": api_secrets[REDIS_ENCRYPTION_KEY_ENV],
        "CANYONOS_DEPLOY_KEY_HASH": hash_api_key(deploy_key()),
        "WORKFLOWS_TICK_INTERVAL_MS": os.environ.get("WORKFLOWS_TICK_INTERVAL_MS", ""),
    }
    pid = spawn_detached(
        command,
        cwd=cwd,
        env=env,
        log_path=VENV_DIR / "api.log",
    )
    API_JSON.write_text(json.dumps({"pid": pid, "port": port}), encoding="utf-8")
    try:
        _verify({"api": port}, ("api",))
    except PhaseFailure:
        raise CommandError(
            f"This machine's CanyonOS API did not start: see {VENV_DIR / 'api.log'}"
        ) from None
    return port


def _controller_env_path(workflow_group_id):
    """Where a deploy writes the env the CanyonOS API starts the Global Controller of
    workflow group `workflow_group_id` with."""
    return WORKSPACE_DIR / workflow_group_id / ".canyonos" / "controller-env.json"


def _controller_env(workflow_group_id):
    """The env the last deploy of workflow group `workflow_group_id` wrote for its
    Global Controller, or None before one did. A stop keeps it, and with it the Redis
    password the next deploy reuses."""
    path = _controller_env_path(workflow_group_id)
    try:
        controller_env = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise CommandError(
            f"Could not read {path}: {error}. Move or remove that file, then run "
            "`canyonos deploy` again."
        ) from None
    if not isinstance(controller_env, dict):
        raise CommandError(
            f"{path} is invalid. Move or remove that file, then run `canyonos deploy` "
            "again."
        )
    return controller_env


def _without_key(controller_env):
    """Whether the Global Controller env `controller_env` runs its deploy with no API
    key, so the endpoint checks nothing."""
    return not controller_env.get(API_KEY_HASH_ENV)


def state():
    """This folder's workflow group as `canyonos.api` takes it on venv: this machine's
    CanyonOS API, started unless it runs, called with this machine's deploy key, and
    `auth_disabled` when its last deploy set no API key.
    FileNotFoundError, as on Docker, when this folder has no workflow group."""
    workflow_group_id = read_config(workflow_group_config_path()).get(
        "workflow_group_id"
    )
    if not workflow_group_id:
        raise FileNotFoundError(workflow_group_config_path())
    return _state_of(workflow_group_id)


def _state_of(workflow_group_id):
    controller_env = workflow_group_id and _controller_env(workflow_group_id)
    return {
        "api_url": f"http://127.0.0.1:{_ensure_api()}",
        "api_headers": docker_api_headers(),
        "workflow_group_id": workflow_group_id,
        "auth_disabled": bool(controller_env) and _without_key(controller_env),
        "api_name": "this machine's CanyonOS API",
        "older_api_fix": "Restart it: kill the pid in ~/.canyonos/venv/api.json",
        "other_release": (
            "This machine's CanyonOS API runs",
            "Restart it: kill the pid in ~/.canyonos/venv/api.json",
        ),
        "clean_timeout": CLEAN_REQUEST_TIMEOUT_SECONDS,
    }


def add_default_settings(config):
    pass


def ensure_ready():
    if (API_DIR / "src" / "server.ts").exists() and not shutil.which("bun"):
        raise CommandError(
            "`target: venv` runs the CanyonOS API from this checkout with bun, which "
            "this machine lacks. Install it with `curl -fsSL https://bun.sh/install | "
            "bash`, then run `canyonos deploy` again.",
            "tool_missing",
        )


def asks_for_resources():
    return False


def bring_up(key, banner):
    """Start this machine's CanyonOS API, write the env the API starts the Global
    Controller with, and register the workflow group with the API. A running
    Global Controller is stopped first when its env changes."""
    api = state()
    env_path = _controller_env_path(api["workflow_group_id"])
    controller_env = _controller_env(api["workflow_group_id"]) or {}
    kept_port = int(controller_env.get(REDIS_PORT_ENV, DEFAULT_REDIS_PORT))
    redis_port = local_redis_port(existing_config_path())
    wanted = {
        API_KEY_HASH_ENV: hash_api_key(key),
        DATABASE_URL_ENV: os.environ.get(DATABASE_URL_ENV)
        or f"postgresql:///postgres?host={DATABASE_DIR}",
    }
    # A new Redis port, API key or database needs a new Global Controller.
    if (
        redis_port not in (None, kept_port)
        or not wanted.items() <= controller_env.items()
    ):
        if is_running(workflow_group_status(api)):
            delete_workflow_group(api)
        if redis_port is None:
            with ports.held():
                redis_port = ports.pick(kept_port, "Redis", ports.claimed())
                claim_ports([redis_port])
        controller_env = {
            REDIS_HOST_ENV: "127.0.0.1",
            REDIS_PORT_ENV: str(redis_port),
            docker_names.DOCKER_PROJECT_ENV: workflow_group.workflow_group_name(),
            "CANYONOS_WORKFLOW_GROUP_ID": api["workflow_group_id"],
            PASSWORD_ENV: controller_env.get(PASSWORD_ENV) or secrets.token_urlsafe(32),
            **internal_ca.gc_env(),
            **wanted,
        }
        make_private_dir(env_path.parent)
        write_private_file(env_path, json.dumps(controller_env))
    registered = put_registration(
        api,
        {
            "workflows": workflow_group.workflow_names_by_id(),
            "redis_host": workflow_group.redis_container_name(),
            "redis_port": int(controller_env[REDIS_PORT_ENV]),
            "redis_password": controller_env[PASSWORD_ENV],
            "redis_tls": internal_ca.client_certificate("api"),
        },
    )
    names = ", ".join(workflow["name"] for workflow in registered["workflows"])
    ui.ok(f"Registered {names} with the CanyonOS API")


def deployed(name):
    """The deploy of the recorded workflow group `name`, as the Global Controller env its
    deploy wrote says, or None before one did. A stop keeps that env, so a stopped
    workflow group lists as not running."""
    workflow_group_id = records.workflow_group_id(name)
    controller_env = workflow_group_id and _controller_env(workflow_group_id)
    if not controller_env:
        return None
    return {"auth_disabled": _without_key(controller_env)}


def reachable_url(url, state):
    return url


def router_api_url():
    return state()["api_url"]


def has_dashboard():
    return False


def dashboard_running():
    return True


def start_dashboard_in_background():
    pass


def stop(refs, from_folder, dry_run):
    return delete_each(refs, _delete, dry_run)


def clean(refs, dry_run):
    return delete_each(refs, _delete, dry_run)


def _delete():
    """Unregister this folder's workflow group from each router its workflows name,
    then stop it through this machine's CanyonOS API."""
    name = workflow_group.workflow_group_name()
    tell_routers("/unregister")
    with ui.status(f"Stopping {name}..."):
        delete_workflow_group(state())
    ui.ok(f"Stopped {name}")


def stop_all(dry_run):
    """Stop every workflow group on this machine's CanyonOS API, then that API and the
    processes a dead Global Controller left. True once all are stopped. `dry_run` only
    reports them."""
    ui.json_result["workflow_groups"] = []
    if not API_JSON.exists():
        return True
    if dry_run:
        for name in records.names():
            if records.target(name) == "venv":
                ui.json_result["workflow_groups"].append(name)
                ui.would_remove(f"workflow group {name} and its replicas")
        ui.hint("This machine's CanyonOS API would stop.")
        return True
    listed = [
        group["workflow_group_id"] for group in list_workflow_groups(_state_of(None))
    ]
    if listed and not delete_each(listed, _delete, dry_run=False):
        return False
    subprocess.run(
        [_core_python(), "-m", "canyonos_core.cli", "stop-processes"], check=True
    )
    _stop_api()
    ui.ok("Stopped this machine's CanyonOS API")
    return True


def _stop_api():
    """SIGTERM the CanyonOS API `api.json` records and wait until its process is gone."""
    pid = json.loads(API_JSON.read_text(encoding="utf-8"))["pid"]
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGTERM)
        while True:
            # Reaps it when this command started it.
            with contextlib.suppress(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)
            os.kill(pid, 0)
            time.sleep(0.1)
    API_JSON.unlink()


def workflow_images(name, workflow):
    return []


def serve(restart):
    api_url = f"http://127.0.0.1:{_ensure_api()}"
    ui.say(
        "`target: venv` runs no web dashboard. This machine's CanyonOS API is at "
        f"{api_url}"
    )
    ui.json_result.update(dashboard_url=None, api_url=api_url)
    return None


def start_dashboard():
    return None


def dashboard_url():
    return None


def upload_warnings(config_text):
    return []


def health_checks():
    return []


def place():
    return None
