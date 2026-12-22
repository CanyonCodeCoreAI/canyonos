# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""What starting a replica needs on every target: each machine's Redis and metrics
collector, a replica's env and record, and on venv this machine's processes. What
differs per target is in docker_runtime.py and venv_runtime.py."""

import base64
import logging
import os
import shutil
import signal
import socket
import ssl
import subprocess
import time
from contextlib import suppress
from functools import partial

import psutil

from canyonos_core.controller.controller_context import _is_local_host
from canyonos_core.controller.utils.container_log import dump_container_log
from canyonos_core.controller.utils.container_names import (
    CONTROLLER_IMAGE,
    container_name,
    docker_group_label_args,
    metrics_container_name,
    redis_container_name,
)
from canyonos_core.controller.utils import internal_ca, replica_identity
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
from canyonos_core.reconciler import providers
from canyonos_core.reconciler.providers.shared_utils.docker_host import (
    container_running,
)
from canyonos_core.reconciler.providers.shared_utils.llm_gateway_env import (
    _llm_gateway_env_vars,
)
from canyonos_core.reconciler.providers.shared_utils.resource_limits import (
    resource_limit_args,
)

logger = logging.getLogger(__name__)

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


def prepare_replica_redis(controller, host, user):
    """Start the Redis a replica on `host` reports to again if it died since its machine
    started, load the functions replicas call into it, and return its port and client."""
    redis_port = controller.redis_ports.get(host, 6379)
    machine_redis = controller.machine_redis_for_replica(
        {"private_host": host, "redis_port": redis_port}
    )
    # Started with its machine; this restarts one that died since.
    start_redis(controller, host, user)
    # The functions the replica calls, which a new or emptied Redis lacks.
    load_functions(machine_redis.client)
    return redis_port, machine_redis


def replica_env(
    controller,
    agent_spec,
    replica_uid,
    agent_host,
    agent_port,
    redis_host,
    redis_port,
    is_local,
    gateway_port,
    proxy_port,
    proxy_ca_bundle,
):
    """The env every replica starts with, listening at `agent_host`:`agent_port`."""
    return {
        "CANYONOS_SHUTDOWN_GRACE_SECONDS": str(DRAIN_TIMEOUT_SECONDS),
        "CANYONOS_AGENT_PORT": str(agent_port),
        "CANYONOS_AGENT_HOST": agent_host,
        # The replica builds its ID from these, as `replica_id` was built.
        replica_identity.AGENT_ENV: agent_spec["name"],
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
        "CANYONOS_LOGS_ENABLED": str(bool(controller.config.get("logs", True))).lower(),
    }


def finish_launch(
    controller,
    machine,
    agent_spec,
    replica_id,
    replica_uid,
    host_port,
    container_port,
    address,
    publish,
    redis_host,
    redis_port,
    log_tail,
):
    """Return the record of a replica just started on `machine`. When the machine sets a
    container timeout, first wait until the replica answers, showing its log, read with
    `log_tail`, if it never does."""
    agent_name = agent_spec["name"]
    host = machine["private_host"]
    user = machine.get("user")
    container = container_name(replica_id)
    replica = {
        "agent_name": agent_name,
        "provider": agent_spec["provider"],
        "replica_id": replica_id,
        "replica_uid": replica_uid,
        "private_host": host,
        "public_host": machine["public_host"],
        "host_port": str(host_port),
        "container_port": str(container_port),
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
    start. Used by the Global Controller at startup and by each full reconcile pass."""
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
