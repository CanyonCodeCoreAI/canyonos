# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Publish the configured agent specs to Redis and read them back in the reconciler."""

import json

from canyonos_core.reconciler.providers.shared_utils.resource_limits import (
    DEFAULT_CPU,
    DEFAULT_MEMORY_MB,
)

# A JSON list of names, not a set: an empty list still exists, so it reads as [] not None.
ACTIVE_AGENTS_KEY = "agents:active"


def _spec_key(agent_name):
    return f"agent:{agent_name}:spec"


def _published_names(redis_client):
    raw = redis_client.get(ACTIVE_AGENTS_KEY)
    return None if raw is None else json.loads(raw)


def write_config_specs(agent_specs, redis_client):
    """Publish each agent's spec to Redis, writing the agent list last."""
    for agent_spec in agent_specs:
        name = agent_spec["name"]
        resources = agent_spec.get("resources", {})
        replicas = agent_spec.get("replicas", 1)
        redis_client.hset_multiple(
            f"agent:{name}:",
            {
                "resources": json.dumps(resources),
                "replicas": json.dumps(replicas),
                "stateful": json.dumps(agent_spec.get("stateful", False)),
                "provider": agent_spec["provider"],
            },
        )
        redis_client.hset_multiple(
            f"agent:{name}:resources",
            {
                "cpu": str(resources.get("cpu", DEFAULT_CPU)),
                "memory": str(resources.get("memory", DEFAULT_MEMORY_MB)),
                "replicas": json.dumps(replicas),
            },
        )
        # Already env-expanded, so the reconciler never re-parses the YAML.
        redis_client.set(_spec_key(name), json.dumps(agent_spec))

    names = [agent_spec["name"] for agent_spec in agent_specs]
    stale = set(_published_names(redis_client) or []) - set(names)
    redis_client.set(ACTIVE_AGENTS_KEY, json.dumps(names))
    # Deleted only once the list no longer names them.
    if stale:
        redis_client.delete(*(_spec_key(name) for name in stale))


def read_config_specs(redis_client):
    """Every published agent spec, or None when nothing has published them yet."""
    names = _published_names(redis_client)
    if names is None:
        return None
    if not names:
        return []

    agent_specs = []
    for name in names:
        raw = redis_client.get(_spec_key(name))
        if raw is None:
            continue
        agent_specs.append(json.loads(raw))
    return agent_specs or None
