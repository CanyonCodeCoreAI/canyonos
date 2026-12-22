# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The names the operator gives a project's Kubernetes objects, `<project>-<suffix>`.
Standard library only: `bun run kubernetes-names:check` loads this file on its own and
checks it against the operator's tests."""

import hashlib
import re

# A StatefulSet's pods get a `<name>-<10 characters>` label of at most 63 characters.
MAX_OBJECT_NAME = 52
_HASH_LENGTH = 8
_NOT_DNS = re.compile(r"[^a-z0-9-]+")
# A name a Service may have: a letter first, never a hyphen last.
_DNS_LABEL = re.compile(r"^[a-z]([-a-z0-9]*[a-z0-9])?$")
# A run of separators in an image name; a registry repository takes one at a time.
_SEPARATORS = re.compile(r"[._-]{2,}")

WORKLOAD_SUFFIX = "endpoint"  # the endpoint's StatefulSet and headless Service
REDIS_SUFFIX = "canyonos-redis"
GC_SUFFIX = "canyonos-gc"
API_KEY_SUFFIX = "canyonos-api-key"


def resource_name(agent_name):
    """An agent's name as Kubernetes names allow it: lowercase, with anything but
    letters, digits and hyphens turned into hyphens (`Portfolio_Agent` becomes
    `portfolio-agent`), at most 63 characters."""
    name = _NOT_DNS.sub("-", agent_name.lower()).strip("-")
    if not name:
        raise ValueError(f"Agent name {agent_name!r} has no letters or digits to use")
    return name[:63].rstrip("-")


def _clean(name):
    return _NOT_DNS.sub("-", name.lower()).strip("-")


def object_name(project, suffix):
    name = f"{project}-{suffix}"
    if len(name) <= MAX_OBJECT_NAME and _DNS_LABEL.match(name):
        return name
    digest = hashlib.sha256(f"{project}/{suffix}".encode()).hexdigest()[:_HASH_LENGTH]
    head, tail = _clean(project), _clean(suffix)
    if not head or not "a" <= head[0] <= "z":
        head = "x" + head
    room = MAX_OBJECT_NAME - len(tail) - _HASH_LENGTH - 2
    if tail and room >= 1:
        return f"{head[:room].rstrip('-')}-{digest}-{tail}"
    joined = f"{head}-{tail}" if tail else head
    return f"{joined[: MAX_OBJECT_NAME - _HASH_LENGTH - 1].rstrip('-')}-{digest}"


def agent_object_name(project, agent_name):
    """The name of an agent's CanyonAgent, StatefulSet and headless Service."""
    return object_name(project, resource_name(agent_name))


def env_secret_name(project, workflow):
    """The name of the Secret with a workflow's `.env` over its workflow group's, which
    `kubernetes-plan` writes and the workflow's agents read."""
    return f"{project}-{resource_name(workflow)}-env"


def registry_repository(image_name):
    """`image_name` as a repository OpenShift's registry takes: each run of separators
    made one `.`, and none at the end."""
    return _SEPARATORS.sub(".", image_name).rstrip("._-")
