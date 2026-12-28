# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The ports CanyonOS holds on this machine, and how a command picks one: a port the
config sets is used, or refused when taken; any other starts at its last or default
port and moves to the next one that is free and no other part of CanyonOS here claims.
"""

import contextlib
import json
import os

from canyonos import ui, workflow_group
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
    """Map each port CanyonOS holds or has picked here to what holds it. The stack's
    (the CanyonOS API and the dashboard) are its running ports, else the ones it starts
    on next; with `picking_stack`, only its running ones."""
    # Imported here: both pick their own ports through this module.
    from canyonos.stack import (
        running_api_port,
        running_web_port,
        service_ports,
    )
    from canyonos.forwards import forward_port, running_forwards

    claims = {}
    with contextlib.suppress(OSError):
        for name in os.listdir(workflow_group.records_dir()):
            with contextlib.suppress(OSError, ValueError):
                path = os.path.join(workflow_group.records_dir(), name, "state.json")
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
        raise CommandError(str(error)) from None
    if port != preferred and what:
        why = f"is {STACK}'s" if claims.get(preferred) == STACK else "is taken"
        ui.warn(f"Port {preferred} {why}, so {what} is on {port}.")
    return port
