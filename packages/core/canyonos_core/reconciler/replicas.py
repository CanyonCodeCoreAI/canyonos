# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Start, check and remove the Docker container one replica runs in. Every machine runs
containers the same way: this one directly, any other over SSH. On venv, a replica is a
process on this machine instead."""

import base64
import collections
import json
import logging
import os
import shutil
import signal
import socket
import ssl
import subprocess
import time
from contextlib import contextmanager, suppress
from functools import partial

import psutil

from canyonos_core.controller.controller_context import _is_local_host
from canyonos_core.controller.orchestrator import TARGET_ENV
from canyonos_core.controller.utils.container_log import dump_container_log
from canyonos_core.controller.utils.container_names import (
    CONTAINER_PORT,
    CONTROLLER_IMAGE,
    PROJECT_LABEL,
    ForeignContainerError,
    container_name,
    docker_group,
    docker_group_label_args,
    docker_name,
    image_name,
    metrics_container_name,
    redis_container_name,
    workspace_volume_name,
)
from canyonos_core.controller.utils import internal_ca, replica_identity
from canyonos_core.controller.utils.config_env import read_dotenv
from canyonos_core.controller.utils.env_file import env_file_args
from canyonos_shared.agent_image import REPLICA_COMMAND
from canyonos_shared.port_utils import is_port_conflict
from canyonos_core.controller.utils import redis_upgrade, redis_users
from canyonos_core.controller.utils.redis_client import PASSWORD_ENV, load_functions
from canyonos_core.controller.utils.redis_container import (
    _SERVER_TLS_FILES,
    REDIS_IMAGE,
    redis_run_args,
    redis_server_command,
    redis_tls_args,
)
from canyonos_core.controller.utils.redis_utils import _wait_for_redis
from canyonos_core.llm_gateway.hooks import GATEWAY_PORT, PROXY_CA_BUNDLE, PROXY_PORT
from canyonos_core.reconciler import providers
from canyonos_core.reconciler.providers.shared_utils.docker_host import (
    container_log_tail,
    container_running,
)
from canyonos_core.reconciler.providers.shared_utils.llm_gateway_env import (
    _llm_gateway_env_vars,
)
from canyonos_core.reconciler.providers.shared_utils.resource_limits import (
    DEFAULT_MEMORY_MB,
    resource_limit_args,
)
from canyonos_core.stub_generator import (
    BUNDLE_ENV_FILE,
    BUNDLE_VENV_LINK,
    TOY_PACKAGES_DIR,
    TOY_PACKAGES_VOLUME,
    TOY_START_SCRIPT,
    agent_base_image,
    gateway_venv_dir,
)

logger = logging.getLogger(__name__)

MAX_PORT_ATTEMPTS = 50
# How long a draining replica may keep running before it is removed anyway, and so
# its grace period from SIGTERM to the kill, as a pod's is on Kubernetes.
DRAIN_TIMEOUT_SECONDS = 180
HOST_GATEWAY = "host.docker.internal"
# On venv: a folder per process, with its pid and output.log.
PROCESSES_DIR = os.path.expanduser("~/.canyonos/processes")


def start_process(name, command, env, cwd):
    """Start `command` in a session of its own, its output appended to `output.log` in
    `name`'s folder, and save its pid there. Returns the pid."""
    folder = os.path.join(PROCESSES_DIR, name)
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "output.log"), "a") as output:
        process = subprocess.Popen(
            command,
            env=env,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    with open(os.path.join(folder, "pid"), "w") as f:
        f.write(str(process.pid))
    return process.pid


def process_pid(name):
    """The pid `start_process` saved for `name` while that process runs, else None. An
    exited process its starter has not reaped yet counts as gone."""
    try:
        with open(os.path.join(PROCESSES_DIR, name, "pid")) as f:
            pid = int(f.read())
        return pid if psutil.Process(pid).status() != psutil.STATUS_ZOMBIE else None
    except (FileNotFoundError, psutil.NoSuchProcess):
        return None


def stop_process(name):
    """Kill the process groups `start_process` started under `name` at once, as
    `docker rm -f` does, then delete its folder. A process already gone is not an error."""
    folder = os.path.join(PROCESSES_DIR, name)
    # The whole group, even when its first process has exited but a child still runs.
    with (
        suppress(FileNotFoundError, ProcessLookupError),
        open(os.path.join(folder, "pid")) as f,
    ):
        pid = int(f.read())
        # The output wrapper runs the Local Controller in a process group of its own.
        with suppress(psutil.NoSuchProcess):
            for child in psutil.Process(pid).children():
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
        os.killpg(pid, signal.SIGKILL)
    shutil.rmtree(folder, ignore_errors=True)


def _refuse_other_workflow_groups_container(controller, container, host, user):
    """Raise instead of replacing a running container that has this replica's name
    but belongs to another workflow group. Workflow groups `my` with agent `app-worker`
    and `my-app` with agent `worker` both name a replica `canyonos-my-app-worker-0`; a
    container with no group label predates workflow groups and is replaced as before."""
    labels = controller._run_cmd(
        [
            "docker",
            "inspect",
            "-f",
            f'{{{{index .Config.Labels "{PROJECT_LABEL}"}}}}',
            container,
        ],
        host,
        user,
    )
    if labels.returncode != 0:
        if "no such" in (labels.stderr or "").lower():
            return
        raise ForeignContainerError(
            f"Cannot launch {container}: a container with that name is running but "
            f"Docker would not say which workflow group owns it: {labels.stderr.strip()}"
        )
    owner = labels.stdout.strip()
    if owner and owner != docker_group():
        raise ForeignContainerError(
            f"Cannot launch {container}: a container with that name already runs in "
            f"Docker group {owner}, not {docker_group()}. Rename the agent or the "
            "workflow folder so the names no longer collide."
        )


def publishes_port(machine):
    """Whether a replica's container port is published on its machine. Only callers on
    other machines need it, so only a replica on another machine publishes it. A replica
    on this machine is reached by name on the workflow group's network. A venv replica
    listens on a port of this machine."""
    return os.environ.get(TARGET_ENV) == "venv" or not _is_local_host(
        machine["private_host"]
    )


def launch(
    controller,
    machine,
    agent_spec,
    host_port,
    replica_id,
    replica_uid,
    gateway_port=GATEWAY_PORT,
    proxy_port=PROXY_PORT,
):
    """Start a replica's container on its machine, publishing it on `host_port` or the
    next free port when `publishes_port` says so (replacing a leftover one with the same
    name), and return the replica's record. An agent's own image must already be on the machine.
    Starts another machine's Redis first if it isn't running. Used by the provisioner for
    every launch. On venv, starts a process on `host_port` whose LLM gateway and proxy
    take `gateway_port` and `proxy_port`."""
    agent_name = agent_spec["name"]
    image = image_name(agent_name)
    host = machine["private_host"]
    user = machine.get("user")
    container = container_name(replica_id)
    # What the workflow group's network calls the replica: its container name, which
    # carries the workflow group too, can pass DNS's 63-character limit.
    network_name = docker_name(replica_id)
    is_local = _is_local_host(host)
    venv = os.environ.get(TARGET_ENV) == "venv"
    if venv:
        redis_host = "127.0.0.1"
        proxy_ca_bundle = os.path.join(
            PROCESSES_DIR, container, "proxy", "ca-bundle.pem"
        )
        # A process left under this name has no record, like an orphaned container.
        stop_process(container)
    else:
        # A remote machine has no workflow group network, so reach its Redis via the host.
        redis_host = redis_container_name(host) if is_local else HOST_GATEWAY
        proxy_ca_bundle = PROXY_CA_BUNDLE

        inspect = controller._run_cmd(
            ["docker", "inspect", "-f", "{{.State.Running}}", container], host, user
        )
        if inspect.returncode == 0 and inspect.stdout.strip() == "true":
            _refuse_other_workflow_groups_container(controller, container, host, user)
            logger.warning(
                "No Redis record for %s but a container with that name is already running; "
                "treating it as orphaned and recreating.",
                container,
            )
            controller._run_cmd(["docker", "rm", "-f", "-v", container], host, user)

    redis_port = controller.redis_ports.get(host, 6379)
    machine_redis = controller.machine_redis_for_replica(
        {"private_host": host, "redis_port": redis_port}
    )
    # Started with its machine; this restarts one that died since.
    start_redis(controller, host, user)
    # The functions the replica calls, which a new or emptied Redis lacks.
    load_functions(machine_redis.client)

    publish = publishes_port(machine)
    # Bound to the private IP other machines call, not to every interface it has.
    bind_ip = None if is_local else host
    for attempt in range(MAX_PORT_ATTEMPTS):
        # Other machines can't resolve container names, so they reach a replica on
        # another machine at its host, on its published port.
        if venv:
            agent_host, agent_port = "127.0.0.1", host_port
        elif is_local:
            agent_host, agent_port = network_name, CONTAINER_PORT
        else:
            agent_host, agent_port = host, host_port
        address = f"{agent_host}:{agent_port}"
        # Last thing before `docker run`, after any orphan under this name is gone.
        _clear_stale_status(machine_redis, host, address, container)

        env = {
            "CANYONOS_SHUTDOWN_GRACE_SECONDS": str(DRAIN_TIMEOUT_SECONDS),
            "CANYONOS_AGENT_PORT": str(agent_port),
            "CANYONOS_AGENT_HOST": agent_host,
            # The replica builds its ID from these, as `replica_id` was built.
            replica_identity.AGENT_ENV: agent_name,
            replica_identity.UID_ENV: replica_uid,
            "CANYONOS_REDIS_HOST": redis_host,
            "CANYONOS_REDIS_PORT": str(redis_port),
            **(
                {
                    "CANYONOS_BUDGET_REDIS": f"{private_ip_for_other_machines(controller)}:"
                    f"{controller.redis_ports['localhost']}"
                }
                if not is_local
                else {}
            ),
            "CANYONOS_POLL_INTERVAL": str(controller.config.get("poll_interval", 5)),
            # Route the agent's LLM SDK calls through the in-container gateway for telemetry.
            **_llm_gateway_env_vars(gateway_port, proxy_port, proxy_ca_bundle),
            "CANYONOS_LOGS_ENABLED": str(
                bool(controller.config.get("logs", True))
            ).lower(),
        }
        if venv:
            cwd = os.path.join(
                controller.workspace, "docker_container", docker_name(agent_name)
            )
            env_file = controller.env_file_of(agent_spec)
            workflow_env = read_dotenv(env_file) if env_file else {}
            with open(os.path.join(cwd, BUNDLE_ENV_FILE)) as f:
                bundle_env = json.load(f)
            command = [
                os.path.realpath(os.path.join(cwd, BUNDLE_VENV_LINK)) + "/bin/python",
                *REPLICA_COMMAND,
            ]
            resources = agent_spec["resources"]
            start_process(
                container,
                [*command, "--port", str(host_port)],
                {
                    # Nothing else from this environment: it holds the CA's key.
                    "PATH": os.environ["PATH"],
                    "HOME": os.environ["HOME"],
                    **workflow_env,
                    **env,
                    PASSWORD_ENV: os.environ[PASSWORD_ENV],
                    **internal_ca.certificate_env([container, "127.0.0.1"]),
                    **bundle_env,
                    "CANYONOS_LC_PORT": str(host_port),
                    "CANYONOS_GATEWAY_PORT": str(gateway_port),
                    "CANYONOS_PROXY_PORT": str(proxy_port),
                    "CANYONOS_PROXY_CA_BUNDLE": proxy_ca_bundle,
                    "CANYONOS_GATEWAY_PYTHON": os.path.join(
                        gateway_venv_dir(), "bin", "python"
                    ),
                    "CANYONOS_MEMORY_LIMIT_MB": str(
                        resources.get("memory") or DEFAULT_MEMORY_MB
                    ),
                    "CANYONOS_CPU_LIMIT": str(resources["cpu"]),
                },
                cwd,
            )
            break

        cmd = [
            "docker",
            "run",
            "-d",
            *docker_group_label_args(),
            *(
                ["--network", docker_group(), "--network-alias", network_name]
                if is_local
                else ["--restart", "unless-stopped"]
            ),
            "--name",
            container,
            # Docker Desktop resolves this automatically; native Linux Docker
            # (e.g. an EC2 test box) does not unless told to.
            "--add-host",
            "host.docker.internal:host-gateway",
            *(_publish_args(bind_ip, host_port, CONTAINER_PORT) if publish else []),
            "--stop-timeout",
            str(DRAIN_TIMEOUT_SECONDS),
            *(arg for name, value in env.items() for arg in ("-e", f"{name}={value}")),
        ]

        cmd.extend(resource_limit_args(agent_spec.get("resources")))

        remote = _remote(controller, host, user)
        with (
            # Named for the address its callers dial too: another machine's private IP.
            internal_ca.certificate_env_file_args(
                [network_name, container, agent_host], remote
            ) as certificate_args,
            redis_users.login_env_file_args(redis_users.AGENT, remote) as login_args,
            _image_args(controller, agent_spec, image, host, user) as image_args,
        ):
            cmd.extend([*certificate_args, *login_args, *image_args])
            result = controller._run_cmd(cmd, host, user)

        if result.returncode == 0:
            break
        if is_port_conflict(result.stderr):
            # A failed port bind leaves a `Created` container under this name; remove it
            # so the retry doesn't hit a name conflict instead of the port conflict.
            controller._run_cmd(["docker", "rm", "-f", "-v", container], host, user)
            host_port += 1
            continue
        if "contains whitespaces" in result.stderr:
            raise RuntimeError(
                f"{result.stderr.strip()} Docker reads .env lines only as "
                "KEY=value, with no `export` and no spaces around `=`."
            )
        raise RuntimeError(f"Failed to launch {container}: {result.stderr}")
    else:
        raise RuntimeError(
            f"Failed to launch {container}: no free port found after "
            f"{MAX_PORT_ATTEMPTS} attempts"
        )

    replica = {
        "agent_name": agent_name,
        "provider": agent_spec["provider"],
        "replica_id": replica_id,
        "replica_uid": replica_uid,
        "private_host": host,
        "public_host": machine["public_host"],
        "host_port": str(host_port),
        "container_port": str(host_port if venv else CONTAINER_PORT),
        # An unpublished replica's only address is the one on the workflow group's network, as a
        # pod's is on Kubernetes.
        "published_address": f"{host}:{host_port}" if publish else address,
        "address": address,
        "redis_host": redis_host,
        "redis_port": str(redis_port),
        "container_name": container,
    }
    if user:
        replica["user"] = user
    if machine.get("container_timeout"):
        try:
            _wait_until_reachable(address, int(machine["container_timeout"]))
        except TimeoutError:
            # Show the log now: removing a failed launch can take its machine and log with it.
            dump_container_log(
                replica, "unreachable", partial(log_tail, controller._run_cmd)
            )
            raise
    logger.info("Replica ready: %s -> %s", container, replica["published_address"])
    return replica


def _refused_tls(error):
    """True when Redis took the connection but not this workflow group's TLS: a
    plaintext Redis lets the handshake time out, one of another CA fails it. A
    connection that never opened (a security group, a stopped machine) is not."""
    while error is not None:
        if isinstance(error, ssl.SSLError) or "handshake" in str(error):
            return True
        error = error.__cause__ or error.__context__
    return False


def start_redis(controller, host, user):
    """Start a machine's Redis container, unless it is already running, and wait until it
    answers. This machine's Redis is the Global Controller's, so only another machine gets
    one here.

    With the workflow group's CA, Redis takes only TLS clients with a certificate it
    signed, as this machine's does: its own certificate names the machine's private IP,
    which the Global Controller dials, and host.docker.internal, which its replicas do."""
    if _is_local_host(host):
        return
    name = redis_container_name(host)
    redis_port = controller.redis_ports.get(host, 6379)
    machine_redis = controller.machine_redis_for_replica(
        {"private_host": host, "redis_port": redis_port}
    )
    if container_running(controller, name, host, user):
        try:
            _wait_for_redis(machine_redis, host, redis_port)
        except TimeoutError as error:
            if redis_upgrade.old_redis(
                name, lambda cmd: controller._run_cmd(cmd, host, user)
            ):
                raise RuntimeError(
                    f"Redis container {name} on {host} was started by an older "
                    "CanyonOS, with no Redis users. Run `canyonos stop` for this "
                    "workflow group, then deploy again. The stop loses the data of "
                    f"the Redis on {host}."
                ) from error
            if not _refused_tls(error):
                raise
            # Started before its workflow group's traffic was TLS, or by another CA.
            raise RuntimeError(
                f"Redis container {name} on {host} is running but does not answer "
                "this workflow group's Global Controller. Run `canyonos stop` for this "
                f"workflow group (or `docker rm -f -v {name}` on {host}), then deploy again."
            ) from error
        return
    # No -f: a Redis the inspect only failed to see running is never removed. Its data
    # volume stays, for the new one.
    controller._run_cmd(["docker", "rm", "-v", name], host, user)
    run_args = redis_run_args(host, lambda cmd: controller._run_cmd(cmd, host, user))
    remote = _remote(controller, host, user)
    with (
        internal_ca.certificate_env_file_args(
            [name, HOST_GATEWAY, host], remote
        ) as certificate_args,
        redis_users.acl_env_file_args(remote) as user_args,
    ):
        result = controller._run_cmd(
            [
                "docker",
                "run",
                "-d",
                *docker_group_label_args(),
                "--name",
                name,
                *resource_limit_args(),
                "-p",
                f"{redis_port}:{redis_port}",
                *run_args,
                *certificate_args,
                *user_args,
                REDIS_IMAGE,
                *redis_server_command(redis_port, tls=internal_ca.available()),
            ],
            host,
            user,
        )
    if result.returncode != 0:
        raise RuntimeError(
            f"Failed to start Redis on {host}: {(result.stderr or result.stdout or '').strip()}"
        )
    _wait_for_redis(machine_redis, host, redis_port)


def start_redis_process(redis_port):
    """On venv, start this machine's Redis as a process on `redis_port`, unless it runs,
    with the TLS and password a Redis container gets. The password stays in a 0600
    config file, off the command line."""
    name = redis_container_name("localhost")
    if process_pid(name) is not None:
        return
    folder = os.path.join(PROCESSES_DIR, name)
    tls_dir = os.path.join(folder, "tls")
    os.makedirs(tls_dir, exist_ok=True)
    certificate_env = internal_ca.certificate_env([name, "127.0.0.1"])
    config = f"bind 127.0.0.1\nrequirepass {os.environ[PASSWORD_ENV]}\ndir {folder}\n"
    files = {
        **{
            os.path.join(tls_dir, file_name): base64.b64decode(
                certificate_env[env_name]
            )
            for env_name, file_name in _SERVER_TLS_FILES
        },
        os.path.join(folder, "redis.conf"): config.encode(),
    }
    for path, content in files.items():
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            output.write(content)
    start_process(
        name,
        [
            "redis-server",
            os.path.join(folder, "redis.conf"),
            *redis_tls_args(redis_port, tls_dir),
        ],
        {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]},
        folder,
    )


def machine_metrics_key(host):
    """The Redis hash a machine's metrics collector writes to, in that machine's Redis."""
    return f"machine:{host}:metrics"


def start_local_metrics_collector(controller):
    """Start this machine's metrics collector from the Global Controller's own image,
    reusing one already running, and return its container name, or None if it could not
    start. Used by the Global Controller at startup and by each full reconcile pass. None
    on venv, where the Global Controller runs it as a thread."""
    if os.environ.get(TARGET_ENV) == "venv":
        return None
    if not CONTROLLER_IMAGE:
        logger.error(
            "CANYONOS_CONTROLLER_IMAGE is unset, so no machine metrics collector "
            "can be started; machine-level metrics will be missing."
        )
        return None
    wants_gpu = any(
        spec.get("resources", {}).get("gpu") for spec in controller.agent_specs
    )
    return start_metrics_collector(
        controller,
        "localhost",
        None,
        CONTROLLER_IMAGE,
        controller.redis_ports["localhost"],
        wants_gpu,
    )


def start_metrics_collector(controller, host, user, image, redis_port, wants_gpu):
    """Start a machine's metrics collector from `image`, reusing one already running,
    and return its container name, or None if it could not start. Best-effort: a
    failure is logged, never raised, since a machine without one still runs replicas."""
    name = metrics_container_name(host)
    try:
        if container_running(controller, name, host, user):
            logger.debug("Metrics collector already running on %s; reusing.", host)
            return name
        # Clear any stale (stopped) container of the same name before recreating.
        controller._run_cmd(["docker", "rm", "-f", name], host, user)
        cmd = [
            "docker",
            "run",
            "-d",
            *docker_group_label_args(),
            "--name",
            name,
            "--restart",
            "unless-stopped",
            "--pid=host",
            "--network=host",
            "-v",
            "/:/host:ro",
        ]
        # --gpus fails `docker run` on a machine without the nvidia container runtime.
        if wants_gpu:
            cmd += ["--gpus", "all"]
        cmd += [
            # With --network=host the collector reaches the machine's published Redis
            # port on loopback.
            "-e",
            "CANYONOS_REDIS_HOST=localhost",
            "-e",
            f"CANYONOS_REDIS_PORT={redis_port}",
            "-e",
            f"CANYONOS_METRICS_KEY={machine_metrics_key(host)}",
            "-e",
            f"CANYONOS_POLL_INTERVAL={controller.config.get('poll_interval', 5)}",
        ]
        remote = _remote(controller, host, user)
        with (
            internal_ca.certificate_env_file_args([name], remote) as certificate_args,
            redis_users.login_env_file_args(redis_users.METRICS, remote) as login_args,
        ):
            cmd += [
                *certificate_args,
                *login_args,
                # The controller image's entrypoint launches the GC; override it to
                # run the collector instead.
                "--entrypoint",
                "python",
                image,
                "-m",
                "canyonos_core.machine_metrics_poller",
            ]
            result = controller._run_cmd(cmd, host, user)
        if result.returncode != 0:
            logger.warning(
                "Failed to start metrics collector on %s: %s",
                host,
                (result.stderr or result.stdout or "").strip(),
            )
            return None
        logger.info(
            "Started machine metrics collector %s on %s from %s (key=%s).",
            name,
            host,
            image,
            machine_metrics_key(host),
        )
        return name
    except Exception as e:
        logger.warning("Failed to start metrics collector on %s: %s", host, e)
        return None


def _wait_until_reachable(address, timeout):
    """Wait until the launched container accepts TCP connections."""
    host, port = address.split(":")
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, int(port)), timeout=2):
                return True
        except OSError:
            time.sleep(0.5)
    raise TimeoutError(f"Replica address never became reachable at {address}.")


def _remote(controller, host, user):
    """The `remote` of a private env file (env_file.values_env_file_args) for a container
    on `host`: None on this machine."""
    return None if _is_local_host(host) else (controller, host, user)


def _publish_args(bind_ip, host_port, container_port):
    """Return the `docker run -p` args, on `bind_ip` alone when one is given."""
    published = f"{host_port}:{container_port}"
    return ["-p", f"{bind_ip}:{published}" if bind_ip else published]


def private_ip_for_other_machines(controller):
    """This machine's private IP, where the workflow group's other machines reach it, or
    None when its provider runs every agent on this machine, or when the CLI found no
    private IP."""
    provider = controller.config.get("provider", providers.DEFAULT)
    # A provider that declares no machines, as a pool or one per replica, has one
    # machine: this one.
    schema = providers.schema(provider)
    if not (schema.MACHINE_TYPES or schema.MACHINE_PER_REPLICA):
        return None
    return os.environ.get("CANYONOS_PRIVATE_IP") or None


@contextmanager
def _image_args(controller, agent_spec, image, host, user):
    """Yield the `docker run` args that end the command and pick what runs: the agent's
    own image with its workflow's `.env`. Explicit -e flags before it still win, so a
    stray CANYONOS_* line in someone's .env cannot break agent wiring.
    """
    with env_file_args(
        controller,
        controller.env_file_of(agent_spec),
        host,
        user,
        _is_local_host(host),
    ) as args:
        if "agents" not in agent_spec:
            yield [*args, image]
            return
        # A toy bundle builds no image, to deploy faster: a stock image runs its mounted build context.
        yield [
            *args,
            "--mount",
            f"type=volume,source={workspace_volume_name()},target=/app,"
            f"volume-subpath=docker_container/{docker_name(agent_spec['name'])}",
            "-v",
            f"{TOY_PACKAGES_VOLUME}:{TOY_PACKAGES_DIR}",
            "-w",
            "/app",
            agent_base_image(
                os.path.join(controller.workspace, agent_spec["workflow"])
            ),
            "sh",
            TOY_START_SCRIPT,
        ]


def _clear_stale_status(machine_redis, host, address, container):
    """Delete the status and drain keys the container about to start will own.

    The keys have no TTL and the address is derived from the container name, so
    whatever the last container at this address said -- in this run or one
    that crashed -- is still there, and the readiness wait would read it as the
    new container's. Fails closed: a launch that cannot clear them must not
    proceed, or a stale "healthy" passes for a container that never came up, and
    a stale drain flag has the new container turn requests away.
    """
    try:
        machine_redis.delete(
            f"controller:{address}:status", f"controller:{address}:draining"
        )
    except Exception as e:
        raise RuntimeError(
            f"Cannot launch {container}: could not clear the stale status "
            f"keys at {address} on {host}: {e}"
        ) from e


def remove_container(controller, record):
    """Remove a replica's container from its machine; a container that is already gone
    is not an error. Its machine is left running."""
    container = record.get("container_name")
    if not container:
        return
    if os.environ.get(TARGET_ENV) == "venv":
        stop_process(container)
        return

    result = controller._run_cmd(
        ["docker", "rm", "-f", "-v", container],
        record["private_host"],
        record.get("user"),
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        if "no such container" not in detail.casefold():
            raise RuntimeError(
                f"Failed to remove container {container}: "
                f"{detail or f'exit code {result.returncode}'}"
            )


def is_running(controller, record):
    """True if the replica's container is running on its machine; an unreachable machine
    counts as not running. Used before reusing a replica that already has a record, and
    before removing one that stopped itself."""
    if os.environ.get(TARGET_ENV) == "venv":
        return process_pid(record["container_name"]) is not None
    return container_running(
        controller, record["container_name"], record["private_host"], record.get("user")
    )


def log_tail(run_cmd, record, lines):
    """Return the last `lines` lines (a number or `all`) of the replica container's
    output, read with `run_cmd` on its machine. Raises RuntimeError with the reason if
    they can't be read."""
    if os.environ.get(TARGET_ENV) == "venv":
        path = os.path.join(PROCESSES_DIR, record["container_name"], "output.log")
        try:
            with open(path) as f:
                return [
                    line.rstrip("\n")
                    for line in collections.deque(
                        f, maxlen=None if lines == "all" else int(lines)
                    )
                ]
        except FileNotFoundError:
            raise RuntimeError(f"no output log at {path}") from None
    return container_log_tail(
        run_cmd,
        record.get("container_name"),
        record["private_host"],
        record.get("user"),
        lines,
    )
