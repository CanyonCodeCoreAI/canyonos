# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The routers a workflow group's workflows name with `router:`. `canyonos deploy`
registers the workflow group with each, so it reads the group's futures from its
CanyonOS API, and `canyonos stop` unregisters it before the workflow group stops."""

import json
import os
import urllib.request

from canyonos import deployment, ui
from canyonos.auth import group_api_key
from canyonos.constants import DEPLOYMENT_CONFIG, read_config, workflow_config_path

TIMEOUT_SECONDS = 10


def tell_routers(path, name=None, **message):
    """POST to `path` on the router of each workflow of workflow group `name`, by
    default the one this command acts on, as its record's configs name them: its
    workflow_group_id, its API key and `message`, waiting for each to answer. One that
    doesn't only warns: the LLM gateway sends calls as written without it."""
    record = deployment.state_dir(name)
    config = read_config(os.path.join(record, DEPLOYMENT_CONFIG))
    routers = {
        (
            read_config(workflow_config_path(os.path.join(record, workflow))).get(
                "router"
            )
            or {}
        ).get("url")
        for workflow in config.get("workflows") or {}
    }
    data = json.dumps(
        {
            "workflow_group_id": config.get("workflow_group_id"),
            "api_key": group_api_key(name),
            **message,
        }
    ).encode()
    for router in routers - {None}:
        request = urllib.request.Request(
            router.rstrip("/") + path,
            data=data,
            headers={"Content-Type": "application/json"},
        )
        try:
            urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS).close()
        except OSError as e:
            ui.warn(f"The router at {router} didn't answer {path}: {e}")
