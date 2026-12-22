# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A replica's ID, `<agent>-<8 hex>`, which the replica and its record both build from
its agent's name and a UID new for every replica. The operator builds it the same way
in Go (`internal/redisstate.ReplicaID`)."""

import os
import uuid

AGENT_ENV = "CANYONOS_REPLICA_AGENT"
UID_ENV = "CANYONOS_REPLICA_UID"


def new_uid():
    """A UID for a replica about to start."""
    return str(uuid.uuid4())


def replica_id(agent_name, replica_uid):
    """The replica's ID: its agent's name and the first 8 hex digits of its UID."""
    return f"{agent_name}-{replica_uid.replace('-', '').lower()[:8]}"


def from_environment(environ=None):
    """This replica's ID, from what started it; None when it was given no agent or UID."""
    environ = os.environ if environ is None else environ
    agent_name, replica_uid = environ.get(AGENT_ENV), environ.get(UID_ENV)
    if not agent_name or not replica_uid:
        return None
    return replica_id(agent_name, replica_uid)
