# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Register a workflow group with the local CanyonOS API as its Global Controller is
created: join the API to the group's network, then have it store each workflow's name
and the group's Redis. Deploy stops if this fails: status and query need it."""

from __future__ import annotations

import time

from canyonos import internal_ca, workflow_group
from canyonos.api import ApiError, put_registration
from canyonos.stack import join_workflow_group_network
from canyonos.init import controller_redis

# How long a 5xx or unanswered registration is tried again.
RETRY_SECONDS = 60
RETRY_DELAY_SECONDS = 2


class RegistrationError(Exception):
    """Raised when the CanyonOS API does not register the workflow group."""


def _registration(state: dict) -> dict:
    """What the CanyonOS API stores for the workflow group `state` records: each workflow's
    name by its workflow_id, and the Redis its Global Controller was created for, with
    a client certificate its CA signs when that Redis takes only TLS."""
    return {
        "workflows": workflow_group.workflow_names_by_id(),
        **controller_redis(state),
        "redis_tls": internal_ca.client_certificate("api"),
    }


def register_workflows(state: dict) -> list[dict]:
    """Join the CanyonOS API to the workflow group's network, where it reaches the
    group's Redis by name, then register the group, whose Global Controller need not
    run, retrying a 5xx for up to RETRY_SECONDS. Returns each workflow's
    `{workflow_id, name}`."""
    joined = join_workflow_group_network(workflow_group.docker_group())
    if joined is not None:
        raise RegistrationError(joined)
    try:
        registration = _registration(state)
    except RuntimeError as e:
        raise RegistrationError(str(e)) from None
    deadline = time.monotonic() + RETRY_SECONDS
    while True:
        try:
            return put_registration(state, registration)["workflows"]
        except ApiError as e:
            final = e.status is not None and e.status < 500
            if final or time.monotonic() > deadline:
                raise RegistrationError(str(e)) from None
        time.sleep(RETRY_DELAY_SECONDS)
