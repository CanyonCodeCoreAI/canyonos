# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Start, check and remove the Docker container one replica runs in. Every machine runs
containers the same way: this one directly, any other over SSH."""

import logging
import os
import socket
import ssl
import time
from contextlib import contextmanager
from functools import partial

from canyonos_core.controller.controller_context import _is_local_host
from canyonos_core.controller.utils.container_log import dump_container_log
from canyonos_core.controller.utils.container_names import (
    CONTAINER_PORT,
    CONTROLLER_IMAGE,
    PROJECT_LABEL,
    ForeignContainerError,
    container_name,
    data_volume_name,
    docker_group,
    docker_group_label_args,
    docker_name,
    image_name,
    metrics_container_name,
    redis_container_name,
    workspace_volume_name,
)
from canyonos_core.controller.utils import internal_ca, replica_identity
from canyonos_core.controller.utils.env_file import env_file_args
from canyonos_core.controller.utils.port_utils import is_port_conflict
from canyonos_core.controller.utils.redis_client import (
    password_env_args,
    redis_server_command,
)
from canyonos_core.controller.utils.redis_utils import _wait_for_redis
from canyonos_core.reconciler import providers
from canyonos_core.reconciler.providers.shared_utils.docker_host import (
    container_log_tail,
    container_running,
)
from canyonos_core.reconciler.providers.shared_utils.llm_gateway_env import (
    llm_gateway_docker_env_args,
)
from canyonos_core.reconciler.providers.shared_utils.resource_limits import (
    resource_limit_args,
)
from canyonos_core.stub_generator import (
    TOY_PACKAGES_DIR,
    TOY_PACKAGES_VOLUME,
    TOY_START_SCRIPT,
    agent_base_image,
)

logger = logging.getLogger(__name__)

MAX_PORT_ATTEMPTS = 50
# How long a draining replica may keep running before it is removed anyway, and so
# its grace period from SIGTERM to the kill, as a pod's is on Kubernetes.
DRAIN_TIMEOUT_SECONDS = 180
HOST_GATEWAY = "host.docker.internal"


def _port_bound(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        # docker publishes ports with SO_REUSEADDR, so a lingering TIME_WAIT
        # socket doesn't stop it. Match that, or the probe reports a port as
        # taken right after a container that used it went down.
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return True
    return False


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


def publishes_port(controller, machine, agent_spec):
    """Whether a replica's container port is published on its machine. Only callers on
    other machines need it: a replica on another machine, and the endpoint its agents
    there call back. A database is published on its `db_port`. Any other replica on this
    machine is reached by name on the workflow group's network, so it publishes nothing."""
    return (
        not _is_local_host(machine["private_host"])
        or agent_spec.get("type") == "database"
        or _callback_host(controller, agent_spec) is not None
    )


def launch(controller, machine, agent_spec, host_port, replica_id, replica_uid):
    """Start a replica's container on its machine, publishing it on `host_port` or the
    next free port when `publishes_port` says so (replacing a leftover one with the same
    name), and return the replica's record. An agent's own image must already be on the machine.
    Starts another machine's Redis first if it isn't running. Used by the provisioner for
    every launch."""
    agent_name = agent_spec["name"]
    agent_type = agent_spec.get("type", "agent")
    image = image_name(agent_name)
    host = machine["private_host"]
    user = machine.get("user")
    container = container_name(replica_id)
    # What the workflow group's network calls the replica: its container name, which
    # carries the workflow group too, can pass DNS's 63-character limit.
    network_name = docker_name(replica_id)
    is_local = _is_local_host(host)
    # A remote machine has no workflow group network, so reach its Redis via the host.
    redis_host = redis_container_name(host) if is_local else HOST_GATEWAY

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

    container_port = CONTAINER_PORT
    if agent_type == "database":
        host_port, container_port = int(agent_spec.get("db_port", 5432)), 5432
        if is_local and _port_bound(host_port):
            raise RuntimeError(
                f"db_port {host_port} is already in use and can't be reassigned "
                "automatically -- free it or change `db_port` in the database's config."
            )

    redis_port = controller.redis_ports.get(host, 6379)
    machine_redis = controller.machine_redis_for_replica(
        {"private_host": host, "redis_port": redis_port}
    )
    # Started with its machine; this restarts one that died since.
    start_redis(controller, host, user)

    callback_host = _callback_host(controller, agent_spec)
    publish = publishes_port(controller, machine, agent_spec)
    # Bound to the private IP other machines call, not to every interface the machine
    # has. A local database's db_port is the user's own and stays on every interface.
    bind_ip = callback_host or (None if is_local else host)
    for attempt in range(MAX_PORT_ATTEMPTS):
        # Other machines can't resolve container names, so they reach a replica on its
        # published port: a remote one at its host, the endpoint at the private IP.
        if is_local and not callback_host:
            agent_host, agent_port = network_name, container_port
        else:
            agent_host, agent_port = callback_host or host, host_port
        address = f"{agent_host}:{agent_port}"
        # Last thing before `docker run`, after any orphan under this name is gone.
        _clear_stale_status(machine_redis, host, address, container)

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
            *(_publish_args(bind_ip, host_port, container_port) if publish else []),
            "--stop-timeout",
            str(DRAIN_TIMEOUT_SECONDS),
            "-e",
            f"CANYONOS_SHUTDOWN_GRACE_SECONDS={DRAIN_TIMEOUT_SECONDS}",
            "-e",
            f"CANYONOS_AGENT_PORT={agent_port}",
            "-e",
            f"CANYONOS_AGENT_HOST={agent_host}",
            # The replica builds its ID from these, as `replica_id` was built.
            "-e",
            f"{replica_identity.AGENT_ENV}={agent_name}",
            "-e",
            f"{replica_identity.UID_ENV}={replica_uid}",
            "-e",
            f"CANYONOS_REDIS_HOST={redis_host}",
            "-e",
            f"CANYONOS_REDIS_PORT={redis_port}",
            *(
                [
                    "-e",
                    f"CANYONOS_BUDGET_REDIS={private_ip_for_other_machines(controller)}:"
                    f"{controller.redis_ports['localhost']}",
                ]
                if not is_local
                else []
            ),
            *password_env_args(is_local),
            "-e",
            f"CANYONOS_POLL_INTERVAL={controller.config.get('poll_interval', 5)}",
            # Route the agent's LLM SDK calls through the in-container gateway for telemetry.
            *llm_gateway_docker_env_args(),
            "-e",
            f"CANYONOS_LOGS_ENABLED={str(bool(controller.config.get('logs', True))).lower()}",
        ]

        if agent_type == "database":
            volume_path = agent_spec.get("volume_path")
            if volume_path:
                cmd.extend(["-v", f"{data_volume_name(agent_name)}:{volume_path}"])
            for key, value in agent_spec.get("env", {}).items():
                cmd.extend(["-e", f"{key}={value}"])
        # A stock database image capped at the agent defaults gets OOM-killed under load.
        cmd.extend(
            resource_limit_args(
                agent_spec.get("resources"), apply_defaults=agent_type != "database"
            )
        )

        with (
            # Named for the address its callers dial too: another machine's private IP.
            internal_ca.certificate_env_file_args(
                [network_name, container, agent_host], _remote(controller, host, user)
            ) as certificate_args,
            _image_args(controller, agent_spec, image, host, user) as image_args,
        ):
            cmd.extend([*certificate_args, *image_args])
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
            if not _refused_tls(error):
                raise
            # Started before its workflow group's traffic was TLS, or by another CA.
            raise RuntimeError(
                f"Redis container {name} on {host} is running but does not answer "
                "this workflow group's Global Controller. Run `canyonos stop` for this "
                f"workflow group (or `docker rm -f -v {name}` on {host}), then deploy again."
            ) from error
        return
    # No -f: a Redis the inspect only failed to see running is never removed.
    controller._run_cmd(["docker", "rm", "-v", name], host, user)
    with internal_ca.certificate_env_file_args(
        [name, HOST_GATEWAY, host], _remote(controller, host, user)
    ) as certificate_args:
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
                *certificate_args,
                "redis:alpine",
                *redis_server_command(
                    redis_port, local=False, tls=internal_ca.available()
                ),
            ],
            host,
            user,
        )
    if result.returncode != 0:
        raise RuntimeError(
            f"Failed to start Redis on {host}: {(result.stderr or result.stdout or '').strip()}"
        )
    _wait_for_redis(machine_redis, host, redis_port)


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
            *password_env_args(_is_local_host(host)),
            "-e",
            f"CANYONOS_METRICS_KEY={machine_metrics_key(host)}",
            "-e",
            f"CANYONOS_POLL_INTERVAL={controller.config.get('poll_interval', 5)}",
        ]
        with internal_ca.certificate_env_file_args(
            [name], _remote(controller, host, user)
        ) as certificate_args:
            cmd += [
                *certificate_args,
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
    """`internal_ca.certificate_env_file_args`'s `remote` for a container on `host`:
    None on this machine."""
    return None if _is_local_host(host) else (controller, host, user)


def _publish_args(bind_ip, host_port, container_port):
    """Return the `docker run -p` args, on `bind_ip` alone when one is given."""
    published = f"{host_port}:{container_port}"
    return ["-p", f"{bind_ip}:{published}" if bind_ip else published]


def _callback_host(controller, agent_spec):
    """Return the address agents on other machines call the endpoint's controller
    back on, this machine's private IP, or None for any other agent, when the
    workflow group's provider runs every agent on this machine, or when the CLI found no
    private IP. The endpoint's own spec always names the local provider, so the
    workflow group's is read from the config."""
    if agent_spec.get("type") != "endpoint":
        return None
    return private_ip_for_other_machines(controller)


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
    """Yield the `docker run` args that end the command and pick what runs.

    The endpoint runs the controller image as `python -m canyonos_core.endpoint`, its
    agentless Local Controller. Any other agent runs its own image with its workflow's
    `.env`; explicit -e flags before it still win, so a stray CANYONOS_* line in
    someone's .env cannot break agent wiring.
    """
    if agent_spec.get("type") == "endpoint":
        if not CONTROLLER_IMAGE:
            raise RuntimeError(
                "CANYONOS_CONTROLLER_IMAGE is unset, so the endpoint has no image to "
                "run. Redeploy with `canyonos deploy`."
            )
        yield [
            "--entrypoint",
            "python",
            CONTROLLER_IMAGE,
            "-m",
            "canyonos_core.endpoint",
        ]
        return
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

    result = controller._run_cmd(
        # -v: a database image's VOLUME leaves an anonymous volume no later replica
        # reuses.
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
    counts as not running. Used before reusing a replica that already has a record."""
    return container_running(
        controller, record["container_name"], record["private_host"], record.get("user")
    )


def log_tail(run_cmd, record, lines):
    """Return the last `lines` lines of the replica container's output, read with
    `run_cmd` on its machine. Raises RuntimeError with the reason if they can't be read."""
    return container_log_tail(
        run_cmd,
        record.get("container_name"),
        record["private_host"],
        record.get("user"),
        lines,
    )
