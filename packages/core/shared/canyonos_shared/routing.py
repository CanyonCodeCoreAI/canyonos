# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The routing table's Redis keys. The reconciler (or, on Kubernetes, the operator)
publishes it; the Global Controller, governance and every replica read it."""

# Where new calls go: a draining replica leaves this list as soon as its drain starts.
ROUTING_ADDRESSES_KEY = "routing_table:addresses"
ROUTING_STATEFUL_KEY = "routing_table:stateful"
# Every replica that still exists, draining ones too, so their running calls can finish.
ROUTING_REPLICAS_KEY = "routing_table:replicas"
AGENTS_SET_KEY = "routing_table:agents"
# The agents with a replica up; an agent missing from it counts as down.
ROUTING_UP_KEY = "routing_table:up"


def is_stateful(redis_client, agent_name):
    """Whether `agent_name` keeps state in its replica's memory: `stateful: true` in its
    workflow_config.yaml. `redis_client` is a client whose replies are strings."""
    return redis_client.hget(ROUTING_STATEFUL_KEY, agent_name) == "true"
