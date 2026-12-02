# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The names of a project's Kubernetes objects, as the operator gives them
(packages/operator/internal/builders/names.go). Several projects share a namespace, so
each object is named after its project: `<project>-<the name it had when a namespace
ran one project>`. The CLI keeps an identical copy (canyonos/kubernetes_names.py), and
`bun run kubernetes-names:check` checks both against the cases the operator's tests
check (packages/operator/internal/builders/testdata/object_names.json).

No imports beyond the standard library: the CLI's copy is the same file."""

import hashlib
import re

# A StatefulSet's pods carry the label controller-revision-hash, `<name>-<10
# characters>`, which may be at most 63 characters.
MAX_OBJECT_NAME = 52
_HASH_LENGTH = 8
_NOT_DNS = re.compile(r"[^a-z0-9-]+")
# A name a Service may have: a letter first, never a hyphen last.
_DNS_LABEL = re.compile(r"^[a-z]([-a-z0-9]*[a-z0-9])?$")

# The names a project's own objects had, which their names now end with.
ENDPOINT_SUFFIX = "canyonos-endpoint"  # the Service callers use, and its Ingress
WORKLOAD_SUFFIX = "endpoint"  # the endpoint's StatefulSet and headless Service
REDIS_SUFFIX = "canyonos-redis"
GC_SUFFIX = "canyonos-gc"
API_KEY_SUFFIX = "canyonos-api-key"
ENDPOINT_PORT = 8080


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
    """`<project>-<suffix>`; when that is not a Service name of at most 52 characters,
    `<project, shortened>-<hash>-<suffix>`, the hash being the first 8 hex characters of
    the sha256 of `<project>/<suffix>`, with an `x` first when the project's name does not
    start with a letter. A suffix too long to keep is shortened with the rest."""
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


def endpoint_service(project):
    """The project's endpoint Service, the one callers use."""
    return object_name(project, ENDPOINT_SUFFIX)
