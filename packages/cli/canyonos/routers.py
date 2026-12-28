# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The routers a workflow group's workflows name with `router:`. `canyonos deploy`
registers the workflow group with each, so it reads the group's futures from its
CanyonOS API, and `canyonos stop` unregisters it before the workflow group stops."""

import json
import os
import urllib.request
from http.client import HTTPException

from canyonos import ui, workflow_group
from canyonos.api import wait_for_router_listing
from canyonos.auth import group_api_key
from canyonos.constants import (
    WORKFLOW_GROUP_CONFIG,
    read_config,
    workflow_config_path,
    workflow_env_path,
)
from canyonos_shared.config_env import expand_env_value, read_dotenv

TIMEOUT_SECONDS = 10


def tell_routers(path, name=None, *, registration_state=None, **message):
    """POST to `path` on the router of each workflow of workflow group `name`, by
    default the one this command acts on, as its record's configs name them: its
    workflow_group_id, its API key and `message`, waiting for each to answer."""
    record = workflow_group.state_dir(name)
    config = read_config(os.path.join(record, WORKFLOW_GROUP_CONFIG))
    group_env = read_dotenv(os.path.join(record, ".env"))
    routers = set()
    for workflow, entry in (config.get("workflows") or {}).items():
        workflow_config = read_config(
            workflow_config_path(os.path.join(record, workflow))
        )
        if url := (workflow_config.get("router") or {}).get("url"):
            workflow_env = read_dotenv(workflow_env_path(entry["path"]))
            routers.add(expand_env_value(url, {**workflow_env, **group_env}))
    key = group_api_key(name)
    if (
        routers
        and registration_state is not None
        and not wait_for_router_listing(registration_state, key)
    ):
        ui.warn("The API didn't list the workflow group. Redeploy to register it.")
        return
    data = json.dumps(
        {
            "workflow_group_id": config.get("workflow_group_id"),
            "api_key": key,
            **message,
        }
    ).encode()
    for router in routers:
        try:
            request = urllib.request.Request(
                router.rstrip("/") + path,
                data=data,
                headers={"Content-Type": "application/json"},
            )
            urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS).close()
        except (OSError, ValueError, HTTPException) as e:
            ui.warn(f"The router at {router} didn't answer {path}: {e}")
