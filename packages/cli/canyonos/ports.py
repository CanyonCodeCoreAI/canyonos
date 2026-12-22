# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The ports CanyonOS holds on this machine, and the one rule a command picks a port by.

A port the config sets (`dashboard_port`, a forward's fixed port) is used as it is,
or refused when it is taken: what reads it back would otherwise look for it where it
isn't. Any other port starts at the one it had last time, or its default, and moves to
the next one that is free on every interface (`port_utils.is_port_free`) and claimed by
nothing else of CanyonOS here: another workflow group's Redis (its state.json), a
running port-forward (its record), the CanyonOS API and the dashboard, or a process
that may not have bound its port yet (`port_utils.claimed_ports`).

A command picks its ports and writes them down under `held()`, so two commands at
the same moment never pick the same one.
"""

import contextlib
import json
import os

from canyonos import deployment, ui
from canyonos.errors import CommandError
from canyonos.os_support import file_lock
from canyonos_shared.port_utils import (
    PORTS_LOCK_FILE,
    claimed_ports,
    find_free_port,
)

STACK = "the CanyonOS stack"


@contextlib.contextmanager
def held():
    """Hold the lock every command picks a port under, waiting for one that has it."""
    # Beside `workflows/`, not in it: every entry there is read as a workflow group.
    lock = os.path.expanduser(PORTS_LOCK_FILE)
    os.makedirs(os.path.dirname(lock), exist_ok=True)
    with file_lock(lock, wait=True):
        yield


def claimed(dashboard_port=None, picking_stack=False):
    """The ports CanyonOS holds here or has picked to, each with what holds it: the
    stack's (the CanyonOS API and the dashboard) are the running one's, else the ones
    it starts on next (`stack.service_ports`, with `dashboard_port`, the config's).
    When `picking_stack`, the stack's own ports are being picked, so only the ones
    its running services publish hold: a port it merely picked to is its to take."""
    # Imported here: both pick their own ports through this module.
    from canyonos.stack import (
        running_api_port,
        running_web_port,
        service_ports,
    )
    from canyonos.forwards import forward_port, running_forwards

    claims = {}
    with contextlib.suppress(OSError):
        for name in os.listdir(deployment.deployments_dir()):
            with contextlib.suppress(OSError, ValueError):
                path = os.path.join(deployment.deployments_dir(), name, "state.json")
                with open(path, encoding="utf-8") as f:
                    state = json.load(f)
                if isinstance(state.get("redis_port"), int):
                    claims[state["redis_port"]] = f"workflow group {name}"
    for name in running_forwards():
        claims[forward_port(name)] = f"the port-forward {name}"
    claims.update(dict.fromkeys(claimed_ports(), "a process starting here"))
    if picking_stack:
        published = (running_web_port(), running_api_port())
        claims.update({port: STACK for port in published if port})
    else:
        claims.update(dict.fromkeys(service_ports(dashboard_port).values(), STACK))
    return claims


def pick(preferred, what, claims):
    """The first port at or after `preferred` that is free and not in `claims`, with a
    warning naming where `what` went when that isn't `preferred` (none without
    `what`, for a caller that shows the port itself)."""
    try:
        port = find_free_port(preferred, skip=frozenset(claims))
    except RuntimeError as error:
        # port_utils stays byte for byte core's copy, so it can't raise CommandError.
        raise CommandError(str(error)) from None
    if port != preferred and what:
        why = f"is {STACK}'s" if claims.get(preferred) == STACK else "is taken"
        ui.warn(f"Port {preferred} {why}, so {what} is on {port}.")
    return port
