# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Register a workflow group with the local CanyonOS API as its Global Controller is
created: join the API to the group's network, then have it store each workflow's name
and the group's Redis. Deploy stops if this fails: status and query need it."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

from canyonos import deployment, internal_ca
from canyonos.auth import bearer_header, workflow_group_api_key
from canyonos.api import ApiError, put_registration
from canyonos.stack import join_deployment_network
from canyonos.init import controller_redis

# How long a 5xx or unanswered registration is tried again.
RETRY_SECONDS = 60
RETRY_DELAY_SECONDS = 2
TIMEOUT_SECONDS = 10
# Replaying a recorded week writes many rows; slower on a slow machine under Docker.
SAMPLE_DATA_TIMEOUT_SECONDS = 60


class RegistrationError(Exception):
    """Raised when the CanyonOS API does not register the workflow group."""


def _error_message(error: urllib.error.HTTPError) -> str:
    """The api's error message from its `{error, message}` envelope, else the HTTP status."""
    try:
        body = json.loads(error.read())
    except (OSError, ValueError):
        body = None
    if isinstance(body, dict) and isinstance(body.get("message"), str):
        return body["message"]
    return f"the CanyonOS API answered HTTP {error.code}"


def _post(
    url: str,
    payload: bytes,
    key: str | None,
    timeout: float = TIMEOUT_SECONDS,
) -> dict:
    request = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", **bearer_header(key)},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        registered = json.loads(response.read())
    if not isinstance(registered, dict):
        raise RegistrationError("the CanyonOS API answered with an unexpected body")
    return registered


def _api_port() -> int:
    """The host port the CanyonOS API is on."""
    from canyonos.stack import service_ports

    return service_ports()["api"]


def _registration(state: dict) -> dict:
    """What the CanyonOS API stores for the workflow group `state` records: each workflow's
    name by its workflow_id, and the Redis its Global Controller was created for, with
    a client certificate its CA signs when that Redis takes only TLS."""
    return {
        "workflows": deployment.workflow_names_by_id(),
        **controller_redis(state),
        "redis_tls": internal_ca.client_certificate("api"),
    }


def register_workflows(state: dict) -> list[dict]:
    """Join the CanyonOS API to the workflow group's network, where it reaches the
    group's Redis by name, then register the group, whose Global Controller need not
    run, retrying a 5xx for up to RETRY_SECONDS. Returns each workflow's
    `{workflow_id, name}`."""
    joined = join_deployment_network(deployment.deployment_group())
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


def add_sample_data(
    workflow_group_id: str,
    workflow_id: str,
    workflow: str,
    api_port: int | None = None,
) -> dict:
    """Ask the CanyonOS API to replay its bundled run of `workflow` into workflow
    `workflow_id`, spread over the week ending now. Returns `{spans, logs, metrics}`."""
    base_url = f"http://127.0.0.1:{api_port or _api_port()}"
    url = (
        f"{base_url}/v1/workflow-groups/{workflow_group_id}"
        f"/workflows/{workflow_id}/sample-data"
    )
    payload = json.dumps({"workflow": workflow}).encode()
    try:
        return _post(
            url,
            payload,
            workflow_group_api_key(workflow_group_id),
            SAMPLE_DATA_TIMEOUT_SECONDS,
        )
    except urllib.error.HTTPError as e:
        raise RegistrationError(_error_message(e)) from None
    except (OSError, ValueError) as e:
        raise RegistrationError(f"the CanyonOS API did not answer: {e}") from None
