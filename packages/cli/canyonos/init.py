# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
Set up the Global Controller container of a Docker deploy, and read its saved state.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

from pyfiglet import figlet_format

from canyonos import (
    env,
    internal_ca,
    ports,
    redis_login,
    stack,
    ui,
    workflow_group,
)
from canyonos.constants import (
    dashboard_port,
    workflow_group_config_path,
    existing_config_path,
    local_redis_port,
    private_ip,
    public_ip,
    read_config,
)
from canyonos.docker_cmd import (
    DOCKER_PULL_TIMEOUT,
    DOCKER_QUICK_TIMEOUT,
    DOCKER_RUN_TIMEOUT,
    DOCKER_SOCKET,
    active_docker_socket,
    cleanup_docker,
    mounted_docker_socket,
    run_docker,
)
from canyonos.errors import CommandError
from canyonos_shared import docker_names, redis_users
from canyonos_shared.redis_address import (
    DEFAULT_REDIS_PORT,
    REDIS_HOST_ENV,
    REDIS_PORT_ENV,
)


# `env.PROD_CORE_IMAGE`, unless a developer points it at their checkout's build.
GC_IMAGE = env.core_image
# The CanyonOS API's database, where the Global Controller writes metrics, spans and
# logs. Always set, empty for none, so the workflow group's `.env`, which it loads
# without overriding, never fills it with a URL meant for workflow code.
DATABASE_URL_ENV = "DATABASE_URL"

# Files reach it by upload through the CanyonOS API, not from the host.
GC_WORKSPACE_PATH = "/workspace"

DOCKER_RUNTIMES = {
    "orbstack": (["orb", "start"], "OrbStack"),
    "colima": (["colima", "start"], None),
    "desktop-linux": (None, "Docker"),
    "default": (None, "Docker"),
}
DOCKER_START_TIMEOUT = 60


def docker_running():
    """Return True if the Docker daemon answers `docker info`."""
    try:
        return (
            run_docker(
                ["docker", "info"],
                timeout=DOCKER_QUICK_TIMEOUT,
                action="docker info",
            ).returncode
            == 0
        )
    except RuntimeError:
        return False


def docker_start_command():
    """The command that starts the daemon for the active context, or None."""
    try:
        result = run_docker(
            ["docker", "context", "show"],
            timeout=DOCKER_QUICK_TIMEOUT,
            action="docker context show",
        )
    except RuntimeError:
        return None

    context = result.stdout.strip() if result.returncode == 0 else "default"
    command, app = DOCKER_RUNTIMES.get(context, (None, "Docker"))
    if command and shutil.which(command[0]):
        return command
    # Docker Desktop's CLI starts it on any OS; --detach returns before it is up.
    if app == "Docker" and _docker_desktop_cli():
        return ["docker", "desktop", "start", "--detach"]
    # A Docker Desktop too old for that CLI, or another macOS app.
    if app and sys.platform == "darwin" and os.path.isdir(f"/Applications/{app}.app"):
        return ["open", "-a", app]
    return None


def _docker_desktop_cli():
    """True when `docker desktop` (Docker Desktop 4.37 and later) is installed."""
    try:
        result = run_docker(
            ["docker", "desktop", "version"],
            timeout=DOCKER_QUICK_TIMEOUT,
            action="docker desktop version",
        )
    except RuntimeError:
        return False
    return result.returncode == 0


def _ensure_docker_running(timeout=DOCKER_START_TIMEOUT):
    if docker_running():
        return
    if shutil.which("docker") is None:
        raise RuntimeError(
            "Docker isn't installed. Install Docker Desktop or OrbStack, then rerun."
        )

    command = docker_start_command()
    if command is None:
        info = run_docker(
            ["docker", "info"], timeout=DOCKER_QUICK_TIMEOUT, action="docker info"
        )
        if "permission denied" in info.stderr.lower():
            raise RuntimeError(
                "Docker is running, but this user isn't allowed to use it. Add yourself "
                "to the docker group (`sudo usermod -aG docker $USER`, then log in "
                "again) and rerun."
            )
        raise RuntimeError(
            "Docker isn't running, and there's no way to start it for the current "
            "docker context. Start it (on Linux: `sudo systemctl start docker`) and re-run."
        )

    ui.say(f"Docker isn't running -- starting it with `{' '.join(command)}`...")
    run_docker(
        command,
        timeout=DOCKER_START_TIMEOUT,
        action="Starting the Docker runtime",
        check=True,
    )

    deadline = time.time() + timeout
    with ui.status("Waiting for the Docker daemon..."):
        while time.time() < deadline:
            if docker_running():
                ui.ok("Docker is running.")
                return
            time.sleep(1)

    raise RuntimeError(
        f"Docker did not become ready within {timeout}s. Start it manually and re-run."
    )


def docker_env(state):
    """Env for a host-side `docker` call on the engine a deploy's container was created
    on, whatever context is active now; None (inherit the caller's) when the state names
    no plain unix socket."""
    socket = state.get("docker_socket")
    if not socket:
        return None
    return {**os.environ, "DOCKER_HOST": f"unix://{socket}"}


def _image_present(image):
    return (
        subprocess.run(
            ["docker", "image", "inspect", image], capture_output=True
        ).returncode
        == 0
    )


def _pull_image(image=GC_IMAGE):
    if image != env.PROD_CORE_IMAGE and _image_present(image):
        return
    result = run_docker(
        ["docker", "pull", image],
        timeout=DOCKER_PULL_TIMEOUT,
        action=f"docker pull {image}",
    )
    if result.returncode != 0:
        if image == env.LOCAL_CORE_IMAGE:
            raise RuntimeError(
                f"No {image} image on this machine, and it is not in a registry. "
                "Build it from the repo root with `bun run canyonos:dev`, "
                "then retry with `cli-dev` in that shell."
            )
        raise RuntimeError(
            f"docker pull {image} failed: {result.stderr.strip() or result.stdout.strip()}"
        )


def _named_container(name=None):
    """(id, running) for the container holding exactly this name, or (None, False).
    The name defaults to this workflow group's Global Controller container."""
    name = name or workflow_group.gc_container_name()
    try:
        result = run_docker(
            ["docker", "inspect", "--format", "{{.Id}} {{.State.Running}}", name],
            timeout=DOCKER_QUICK_TIMEOUT,
            action=f"Inspecting Docker container {name}",
        )
    except RuntimeError:
        return None, False
    if result.returncode != 0:
        return None, False
    fields = result.stdout.split()
    if not fields:
        return None, False
    return fields[0], fields[1:2] == ["true"]


def _free_container_name():
    """Remove a dead container holding the workflow group's Global Controller name.
    Refuse a running one: a controller this CLI lost track of, whose Redis and agent
    containers removing it would orphan."""
    container_id, running = _named_container()
    if container_id is None:
        return
    if running:
        raise RuntimeError(
            f"The container name {workflow_group.gc_container_name()} is held by a "
            f"running Global Controller ({container_id[:12]}). Run `canyonos stop "
            f"{workflow_group.workflow_group_name()}` to tear it down first."
        )
    failure = cleanup_docker(
        ["docker", "rm", "-f", container_id],
        action=f"Removing stale Docker container {container_id[:12]}",
        missing_text="No such container",
    )
    if failure:
        raise RuntimeError(failure)


def _create_workspace_volume():
    """Create the workflow group's workspace volume up front, so it carries the
    workflow group's label and shows in its Docker group; a volume that already exists is
    reused."""
    volume = workflow_group.workspace_volume()
    run_docker(
        [
            "docker",
            "volume",
            "create",
            *workflow_group.docker_group_label_args(),
            volume,
        ],
        timeout=DOCKER_QUICK_TIMEOUT,
        action=f"Creating Docker volume {volume}",
        check=True,
    )


def _api_database_env():
    """The Global Controller's DATABASE_URL: the CanyonOS API's database, or empty when
    no API runs."""
    return {DATABASE_URL_ENV: stack.running_api_database_url() or ""}


def _create_container(image=GC_IMAGE, redis_port=DEFAULT_REDIS_PORT, auth_env=()):
    """Create the workflow group's Global Controller container, which the CanyonOS API
    starts once the files are uploaded, with Redis's port and `auth_env` (the key hash
    options). Returns its ID and its socket when that is a real one on this machine."""
    active_socket = active_docker_socket()
    network_name = workflow_group.docker_group()
    network = run_docker(
        [
            "docker",
            "network",
            "create",
            *workflow_group.network_label_args(),
            network_name,
        ],
        timeout=DOCKER_QUICK_TIMEOUT,
        action=f"Creating Docker network {network_name}",
    )
    if (
        network.returncode != 0
        and "already exists" not in (network.stderr or "").lower()
    ):
        raise RuntimeError(
            f"Could not create Docker network {network_name}: "
            f"{network.stderr.strip() or network.stdout.strip()}"
        )
    host_private_ip = private_ip()
    host_public_ip = public_ip()
    ca_env = internal_ca.gc_env()
    database_env = _api_database_env()
    # Secrets go in `docker create`'s environment, named bare below, not its argv.
    gc_env = {**os.environ, **ca_env, **database_env}
    workflow_group_id = read_config(workflow_group_config_path())["workflow_group_id"]
    _create_workspace_volume()
    # Its Redis users' passwords, which it reads there: its own for each connection.
    redis_login.ensure_passwords(image)
    _free_container_name()
    cmd = [
        "docker",
        "create",
        # Without a handler PID 1 ignores SIGTERM; the init forwards it to the deploy.
        "--init",
        *workflow_group.docker_group_label_args(),
        *workflow_group.gc_role_label_args(),
        *workflow_group.workflow_group_label_args(workflow_group_id),
        "--name",
        workflow_group.gc_container_name(),
        "--network",
        network_name,
        # The GC launches Redis and agent containers through this host's Docker daemon.
        "-v",
        f"{mounted_docker_socket()}:{DOCKER_SOCKET}",
        "-v",
        f"{workflow_group.workspace_volume()}:{GC_WORKSPACE_PATH}",
        "-v",
        f"{workflow_group.redis_login_volume()}:{redis_users.LOGIN_DIR}",
        "--add-host=host.docker.internal:host-gateway",
        "-e",
        f"{REDIS_HOST_ENV}={workflow_group.redis_container_name()}",
        "-e",
        f"{REDIS_PORT_ENV}={redis_port}",
        "-e",
        f"DOCKER_HOST=unix://{DOCKER_SOCKET}",
        # The GC launches collectors from its own image, which it can't see from inside.
        "-e",
        f"CANYONOS_CONTROLLER_IMAGE={image}",
        # Other machines run the release image's collector: no registry has a dev image.
        "-e",
        f"CANYONOS_COLLECTOR_IMAGE={env.PROD_CORE_IMAGE}",
        # A bare name copies the host's value when set, so agent images match its CPU.
        "-e",
        "CANYONOS_DOCKER_PLATFORM",
        # Names and labels every container the GC launches with this workflow group.
        "-e",
        f"{docker_names.DOCKER_PROJECT_ENV}={workflow_group.workflow_group_name()}",
        "-e",
        f"CANYONOS_WORKFLOW_GROUP_ID={workflow_group_id}",
        *auth_env,
        "-e",
        f"{redis_users.USERNAME_ENV}={redis_users.CONTROLLER}",
        "-e",
        f"{redis_users.PASSWORD_FILE_ENV}={redis_users.LOGIN_DIR}/{redis_users.CONTROLLER}",
        *(arg for name in (*ca_env, *database_env) for arg in ("-e", name)),
    ]
    if host_private_ip:
        cmd.extend(["-e", f"CANYONOS_PRIVATE_IP={host_private_ip}"])
    if host_public_ip:
        cmd.extend(["-e", f"CANYONOS_PUBLIC_IP={host_public_ip}"])
    cmd.append(image)
    result = run_docker(
        cmd,
        timeout=DOCKER_RUN_TIMEOUT,
        action="Creating the Global Controller container",
        env=gc_env,
    )
    if result.returncode != 0:
        raise RuntimeError(
            "Could not create the CanyonOS controller container: "
            f"{result.stderr.strip()}"
        )
    container_id = result.stdout.strip()
    if not container_id:
        raise RuntimeError(
            "Docker created the Global Controller but returned no container ID."
        )
    # Only a real socket on this machine is recorded: later host-side `docker` calls
    # are pointed at it, and the alias names no socket here.
    return container_id, active_socket


def _save_state(container_id, docker_socket=None, redis_port=None, auth_disabled=False):
    """Atomically write GC state so interruption cannot truncate the old record;
    `auth_disabled` records a deploy with no API key, for `canyonos list`."""
    state_dir = workflow_group.state_dir()
    os.makedirs(state_dir, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=state_dir,
            prefix="state.",
            suffix=".tmp",
            delete=False,
        ) as f:
            temporary_path = f.name
            json.dump(
                {
                    "container_id": container_id,
                    "docker_socket": docker_socket,
                    "redis_port": redis_port,
                    "workflow_group_id": read_config(workflow_group_config_path()).get(
                        "workflow_group_id"
                    ),
                    "workflow_group_dir": os.getcwd(),
                    "auth_disabled": auth_disabled,
                },
                f,
            )
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary_path, workflow_group.state_path())
    except Exception:
        if temporary_path is not None:
            try:
                os.remove(temporary_path)
            except FileNotFoundError:
                pass
        raise


def load_state(state_path=None):
    """Read a workflow group's Global Controller container and ports from the state file
    at `state_path`. Without one, this folder's workflow group as its target reaches it:
    on Docker its state file in its record under `~/.canyonos/workflows`."""
    if state_path is None:
        from canyonos.targets import target

        return target().state()
    try:
        with open(state_path, encoding="utf-8") as f:
            state = json.load(f)
    except FileNotFoundError:
        raise
    except (OSError, ValueError) as e:
        raise CommandError(
            f"Could not read CanyonOS state at {state_path}: {e}. "
            "Move or remove that file, then run `canyonos deploy` again."
        ) from None

    if (
        not isinstance(state, dict)
        or not isinstance(state.get("container_id"), str)
        or not state["container_id"]
    ):
        raise CommandError(
            f"CanyonOS state at {state_path} is invalid. "
            "Move or remove that file, then run `canyonos deploy` again."
        )
    return state


def stop_existing():
    # Deferred: stop.py imports from this module, so a top-level import cycles.
    from canyonos.stop import stop_if_safe

    if os.path.isfile(workflow_group.state_path()) and stop_if_safe(load_state()):
        ui.warn(
            "Starting a new Global Controller anyway; the leftovers above need cleaning up by hand."
        )


def _saved_state():
    """The last deploy's state, empty without a readable state file."""
    if not os.path.isfile(workflow_group.state_path()):
        return {}
    try:
        return load_state()
    except (OSError, RuntimeError):
        return {}


def _inspect_container(state):
    """Docker's record of the container `state` records, on the engine it was created
    on, or None when it is gone or Docker can't say."""
    try:
        result = run_docker(
            ["docker", "container", "inspect", state["container_id"]],
            timeout=DOCKER_QUICK_TIMEOUT,
            action=f"Inspecting Docker container {state['container_id'][:12]}",
            env=docker_env(state),
        )
    except RuntimeError:
        return None
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)[0]
    except (ValueError, IndexError, KeyError):
        return None


def controller_redis(state):
    """The Redis the Global Controller container `state` records was created for (host
    and port, as `docker create` handed them) and the CanyonOS API's login to it, which
    the API registers. Raises RuntimeError when Docker can't say."""
    container = _inspect_container(state) or {}
    variables = dict(
        line.partition("=")[::2]
        for line in (container.get("Config") or {}).get("Env") or []
    )
    try:
        redis = {
            "redis_host": variables[REDIS_HOST_ENV],
            "redis_port": int(variables[REDIS_PORT_ENV]),
        }
    except (KeyError, ValueError):
        raise RuntimeError(
            "Could not read the Redis settings of the Global Controller container "
            f"{state['container_id'][:12]}."
        ) from None
    image = (container.get("Config") or {}).get("Image") or GC_IMAGE
    password = redis_login.read_passwords(image).get(redis_users.DASHBOARD)
    if not password:
        raise RuntimeError(
            f"The Redis login volume {workflow_group.redis_login_volume()} holds no "
            "password for the dashboard. Run `canyonos stop`, then deploy again."
        )
    return {
        **redis,
        "redis_username": redis_users.DASHBOARD,
        "redis_password": password,
    }


def _can_reuse_container(state, image, auth_env):
    workflow_group_id = read_config(workflow_group_config_path())["workflow_group_id"]
    if (
        not state
        or state.get("workflow_group_id") != workflow_group_id
        or local_redis_port(existing_config_path())
        not in (None, state.get("redis_port"))
    ):
        return False
    container = _inspect_container(state)
    if container is None:
        return False
    wanted = run_docker(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image],
        timeout=DOCKER_QUICK_TIMEOUT,
        action=f"Inspecting image {image}",
    )
    config = container.get("Config") or {}
    labels = config.get("Labels") or {}
    variables = dict(
        line.partition("=")[::2] for line in config.get("Env") or [] if "=" in line
    )
    # The hash reaches the Global Controller only at create, so a new key replaces it.
    return (
        (container.get("State") or {}).get("Status") in ("running", "created")
        and container.get("Image") == wanted.stdout.strip()
        and labels.get(workflow_group.WORKFLOW_GROUP_LABEL) == workflow_group_id
        and set(auth_env[1::2]) <= set(config.get("Env") or [])
        and variables.get(DATABASE_URL_ENV) == _api_database_env()[DATABASE_URL_ENV]
    )


def run_init(banner=True, image=GC_IMAGE, auth_env=(), auth_disabled=False):
    """Keep this workflow group's Global Controller container when it can be reused,
    else create one, which the CanyonOS API starts once the files are uploaded, and
    save its state. Run at the start of `canyonos deploy`."""
    if banner:
        ui.gradient(figlet_format("CANYON OS", font="ansi_shadow", width=200))

    # Read before stop_existing() removes the state, so a redeploy keeps its ports.
    saved = _saved_state()
    with ui.status("Pulling Global Controller image..."):
        _pull_image(image)
    if _can_reuse_container(saved, image, auth_env):
        container = _inspect_container(saved) or {}
        running = (container.get("State") or {}).get("Running")
        kept = "already running" if running else "kept"
        ui.ok(f"Global Controller {kept} in container {saved['container_id'][:12]}")
        return
    stop_existing()

    # After stop_existing(), so old ports read free; under the lock, so others see ours.
    config_path = existing_config_path()
    with ports.held():
        claims = ports.claimed(dashboard_port(config_path))
        # A taken `redis.port` is left to the GC, which reuses a crashed deploy's Redis.
        redis_port = local_redis_port(config_path)
        if redis_port is None:
            preferred_redis = saved.get("redis_port") or DEFAULT_REDIS_PORT
            redis_port = ports.pick(preferred_redis, "Redis", claims)
        with ui.status("Creating Global Controller container..."):
            container_id, docker_socket = _create_container(
                image=image, redis_port=redis_port, auth_env=auth_env
            )
        try:
            _save_state(container_id, docker_socket, redis_port, auth_disabled)
        except OSError as e:
            cleanup_failure = cleanup_docker(
                ["docker", "rm", "-f", container_id],
                action=f"Removing Global Controller {container_id[:12]}",
                missing_text="No such container",
            )
            detail = (
                f" Automatic cleanup also failed: {cleanup_failure}"
                if cleanup_failure
                else ""
            )
            raise RuntimeError(
                "Could not save Global Controller state at "
                f"{workflow_group.state_path()}: {e}. Removed container "
                f"{container_id[:12]}.{detail}"
            ) from None
    ui.ok(f"Global Controller created in container {container_id[:12]}")
