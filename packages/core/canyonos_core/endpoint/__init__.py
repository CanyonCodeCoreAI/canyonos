# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The routes a workflow group serves, and the Redis records that tell the CanyonOS API
about them.

The CanyonOS API serves every route over HTTP (`POST /<workflow_id>`,
`GET /status/<request_id>`, answers, questions and webhooks). It sends each call
straight to a replica of the route's agent.
"""

import json

from canyonos_core.schema import qualified_name

# The CanyonOS API reads the workflow group's routes here.
ADDRESS_KEY = "endpoint:address"

# The Global Controller writes every webhook, secret included, here for the API.
WEBHOOKS_KEY = "endpoint:webhooks"

# Set while the workflow group finishes its open requests and takes no new ones. The
# CanyonOS API sets it; the Global Controller clears it when it applies a deploy.
FINISHING_KEY = "workflow_group:finishing"

# The deploy the Global Controller last applied: a digest of the workspace's files and
# the API key hash. A start that applies the same one is a restart, which keeps
# FINISHING_KEY.
APPLIED_DEPLOY_KEY = "workflow_group:applied_deploy"


def endpoint_routes(config):
    """Return the `endpoint.routes` of a workflow group's raw config, each with its
    method's argument names from its `functions:` entry."""
    functions = {
        (agent["name"], function["name"]): function
        for agent_spec in config["agents"]
        for agent in [agent_spec, *agent_spec.get("agents", [])]
        for function in agent.get("functions") or []
    }
    routes = []
    for route in config["endpoint"]["routes"]:
        agent_name = qualified_name(route["workflow"], route["agent"])
        function = functions.get((agent_name, route["method"]), {})
        arguments = function.get("arguments") or []
        routes.append(
            {
                "workflow": route["workflow"],
                "workflow_id": route.get("workflow_id"),
                "agent": route["agent"],
                "method": route["method"],
                "arguments": [argument["name"] for argument in arguments],
            }
        )
    return routes


def endpoint_record(manifest):
    """Return the routes of a validated manifest as the Global Controller publishes them
    at ADDRESS_KEY: per route the workflow, its workflow_id, the agent and method it
    calls, and that method's argument names from its `functions:` entry."""
    routes = []
    for route in manifest.endpoint.routes:
        agent_name = qualified_name(route.workflow, route.agent)
        agent_spec = next(a for a in manifest.agents if a.name == agent_name)
        function = next(f for f in agent_spec.functions if f.name == route.method)
        routes.append(
            {
                "workflow": route.workflow,
                "workflow_id": route.workflow_id,
                "agent": route.agent,
                "method": route.method,
                "arguments": [argument.name for argument in function.arguments],
            }
        )
    return {"routes": json.dumps(routes)}
