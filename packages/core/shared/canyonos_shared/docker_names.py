# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The Docker names of a workflow group's containers, images and volume, which the CLI
creates or removes and the Global Controller builds and launches.

Each name starts with the workflow group's Docker group, `canyonos-<workflow group>`,
the `com.docker.compose.project` label it shows under in Docker Desktop. The CLI knows
the workflow group from the folder it runs in; the Global Controller from
`CANYONOS_DOCKER_PROJECT`, which the CLI sets on its container.
"""

DOCKER_PROJECT_ENV = "CANYONOS_DOCKER_PROJECT"
PROJECT_LABEL = "com.docker.compose.project"


def docker_group(workflow_group):
    """`canyonos-<workflow group>`, or the plain `canyonos` used before workflow groups
    existed when `workflow_group` is empty."""
    return f"canyonos-{workflow_group}" if workflow_group else "canyonos"


def docker_name(name):
    """An agent name or replica ID as Docker names it: lowercase, and the `.` of
    `<workflow>.<agent>` written `--`, since a container name is also a hostname."""
    return name.lower().replace(".", "--")


def image_name(workflow_group, agent_name):
    """The image a deploy builds for an agent and its replicas run, so a workflow
    group's rebuild never replaces another workflow group's image."""
    return f"{docker_group(workflow_group)}-{docker_name(agent_name)}"


def redis_container_name(workflow_group, host):
    """The workflow group's Redis container on `host` (`localhost` on the deploying
    machine)."""
    return f"{docker_group(workflow_group)}-redis-{host.replace('.', '-')}"


def workspace_volume_name(workflow_group):
    """The Docker volume the workflow group's files are copied into for a deploy."""
    return f"{docker_group(workflow_group)}-workspace"
