# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Docker and EC2: each replica runs in a Docker container on its machine, from the
agent's image, this machine directly and any other over SSH. Reached through
`orchestrator.runtime()`."""

import logging
import os
from contextlib import contextmanager
from functools import partial

from canyonos_core.agent_build import build_images, generate_build_contexts
from canyonos_core.controller.controller_context import _is_local_host
from canyonos_core.controller.utils import internal_ca, redis_users
from canyonos_core.controller.utils.container_names import (
    CONTAINER_PORT,
    PROJECT_LABEL,
    ForeignContainerError,
    container_name,
    docker_group,
    docker_group_label_args,
    docker_name,
    image_name,
    redis_container_name,
    workspace_volume_name,
)
from canyonos_core.controller.utils.env_file import env_file_args
from canyonos_shared.port_utils import is_port_conflict
from canyonos_core.llm_gateway.hooks import GATEWAY_PORT, PROXY_CA_BUNDLE, PROXY_PORT
from canyonos_core.reconciler import providers
from canyonos_core.reconciler.providers.shared_utils.docker_host import (
    container_log_tail,
    container_running,
)
from canyonos_core.reconciler.providers.shared_utils.resource_limits import (
    resource_limit_args,
)
from canyonos_core.reconciler.replicas import (
    DRAIN_TIMEOUT_SECONDS,
    HOST_GATEWAY,
    _clear_stale_status,
    _remote,
    finish_launch,
    prepare_replica_redis,
    replica_env,
)
from canyonos_core.stub_generator import (
    TOY_PACKAGES_DIR,
    TOY_PACKAGES_VOLUME,
    TOY_START_SCRIPT,
    agent_base_image,
    target_docker_platform,
)

logger = logging.getLogger(__name__)

# The record fields of the ports a replica claims on its machine: its published port.
CLAIMED_PORT_FIELDS: tuple[str, ...] = ("host_port",)
# Docker starts the Global Controller's container again when it crashes.
RESTARTS_ON_FAILURE: bool = True
# This machine's metrics collector is a container each reconcile pass starts again.
RUNS_COLLECTOR_CONTAINER: bool = True
MAX_PORT_ATTEMPTS = 50


def agent_builder(workspace, manifest, config):
    """Generate the agents' build contexts and return the function that, given a list to
    add its build processes to, builds their images."""
    platform = target_docker_platform(config.get("provider", providers.DEFAULT))

    # Docker runs a toy bundle's context on the agent base image, so it builds none.
    bundles = {spec["name"] for spec in config.get("agents", []) if "agents" in spec}
    bake_targets = [
        target
        for target in generate_build_contexts(manifest, config, workspace)
        if target["service"] not in bundles
    ]
    return partial(build_images, workspace, bake_targets, platform)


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
    on this machine is reached by name on the workflow group's network."""
    return not _is_local_host(machine["private_host"])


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
    every launch."""
    agent_name = agent_spec["name"]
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

    redis_port, machine_redis = prepare_replica_redis(controller, host, user)
    publish = publishes_port(machine)
    # Bound to the private IP other machines call, not to every interface it has.
    bind_ip = None if is_local else host
    for attempt in range(MAX_PORT_ATTEMPTS):
        # Other machines can't resolve container names, so they reach a replica on
        # another machine at its host, on its published port.
        if is_local:
            agent_host, agent_port = network_name, CONTAINER_PORT
        else:
            agent_host, agent_port = host, host_port
        address = f"{agent_host}:{agent_port}"
        # Last thing before `docker run`, after any orphan under this name is gone.
        _clear_stale_status(machine_redis, host, address, container)

        env = replica_env(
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
            PROXY_CA_BUNDLE,
        )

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

    return finish_launch(
        controller,
        machine,
        agent_spec,
        replica_id,
        replica_uid,
        host_port,
        CONTAINER_PORT,
        address,
        publish,
        redis_host,
        redis_port,
        log_tail,
    )


def _publish_args(bind_ip, host_port, container_port):
    """Return the `docker run -p` args, on `bind_ip` alone when one is given."""
    published = f"{host_port}:{container_port}"
    return ["-p", f"{bind_ip}:{published}" if bind_ip else published]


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


def remove_container(controller, record):
    """Remove a replica's container from its machine; a container that is already gone
    is not an error. Its machine is left running."""
    container = record.get("container_name")
    if not container:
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
    return container_running(
        controller, record["container_name"], record["private_host"], record.get("user")
    )


def log_tail(run_cmd, record, lines):
    """Return the last `lines` lines (a number or `all`) of the replica container's
    output, read with `run_cmd` on its machine. Raises RuntimeError with the reason if
    they can't be read."""
    return container_log_tail(
        run_cmd,
        record.get("container_name"),
        record["private_host"],
        record.get("user"),
        lines,
    )
