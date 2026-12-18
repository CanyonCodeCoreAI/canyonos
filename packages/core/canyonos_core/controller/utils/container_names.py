# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Docker names, labels, the controller port and image for everything CanyonOS launches.

Every place that creates, bootstraps, or cleans up a container, image, or volume
derives the name from here, so replica launch and the controller's
stale-container removal cannot drift apart. The names the `canyonos` CLI uses too come
from `canyonos_shared.docker_names`.

The workflow group comes from `CANYONOS_DOCKER_PROJECT`, which the CLI sets on the
Global Controller container. It is read on every call, never at import, so a
process that sets it late still names things right. Without it, every name and
label falls back to the plain `canyonos-...` form used before workflow groups existed.
"""

import os

from canyonos_shared import docker_names
from canyonos_shared.docker_names import DOCKER_PROJECT_ENV, PROJECT_LABEL, docker_name

# The gRPC port a local controller listens on inside every agent container.
CONTAINER_PORT = 50051

# Set by the CLI to the image the GC itself runs; the metrics collectors run it
# too. No default: guessing one means silently running a stale
# image that need not hold the code this GC was built from.
CONTROLLER_IMAGE = os.environ.get("CANYONOS_CONTROLLER_IMAGE")
# Set by the CLI to the official release image of its version. Machines other than this
# one run their metrics collector from it: CONTROLLER_IMAGE may be a dev image built
# here, which they have no registry to pull from.
COLLECTOR_IMAGE = os.environ.get("CANYONOS_COLLECTOR_IMAGE")


class ForeignContainerError(RuntimeError):
    """A container with one of this workflow group's names is running but is not this
    workflow group's to replace or remove; nothing was launched in its place."""


def _workflow_group():
    return os.environ.get(DOCKER_PROJECT_ENV, "")


def docker_group():
    """Return the Docker Desktop group this workflow group's containers show under,
    `canyonos-<workflow group>`, or `canyonos` when no workflow group is set."""
    return docker_names.docker_group(_workflow_group())


def docker_group_label_args():
    """Return the `docker run` flags that put a container in this workflow group's
    Docker group, so two workflow groups on one machine show and clean up apart."""
    return ["--label", f"{PROJECT_LABEL}={docker_group()}"]


def container_name(replica_id):
    """Return the Docker container name for one agent replica,
    `canyonos-<workflow group>-<replica ID>` (e.g.
    `canyonos-prod-portfolio--intentagent-1a2b3c4d`)."""
    return f"{docker_group()}-{docker_name(replica_id)}"


def redis_container_name(host):
    """The single source of truth for this name -- every caller (the controller
    that creates it, and every launch that points an agent at it) must agree,
    or agents connect to a Redis container that doesn't exist under the name
    they were given."""
    return docker_names.redis_container_name(_workflow_group(), host)


def redis_data_volume(host):
    """Return the Docker volume the Redis container on `host` keeps its data in (AOF), so
    a Redis that restarts, or is started again after its container was removed, has
    every key it had. `canyonos stop` removes it with the workflow group."""
    return f"{redis_container_name(host)}-data"


def metrics_container_name(host):
    """Return the name of the machine-metrics collector on one host; the controller
    reuses a running one and clears a stopped one under this name."""
    return f"{docker_group()}-metrics-{host.replace('.', '-')}"


def image_name(agent_name):
    """Return the image tag a deploy builds for an agent and its replicas run, so a
    workflow group's rebuild never replaces another workflow group's image."""
    return docker_names.image_name(_workflow_group(), agent_name)


def workspace_volume_name():
    """Return the Docker volume the workflow group's files are synced into, as the CLI names it."""
    return docker_names.workspace_volume_name(_workflow_group())
