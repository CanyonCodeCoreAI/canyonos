# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A replica's ID, `<agent>-<8 hex>` (`Alpha-1a2b3c4d`), the same on every target.

Whatever starts a replica gives it its agent's name and a UID of its own, new for every
replica: the reconciler draws a UUID, and on Kubernetes the operator hands each pod its
pod UID. The replica and the record of it both build the ID from those two with
`replica_id`, so they always name it the same, and a replacement never takes the ID of
the replica it replaces. The operator builds it the same way in Go
(`internal/redisstate.ReplicaID`); the replica contract's `replica_id.examples`
(replica_contract.json) are checked against both, so change them with either.

Stdlib only: agent images import it flat, as `canyonos_replica_identity`.
"""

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
