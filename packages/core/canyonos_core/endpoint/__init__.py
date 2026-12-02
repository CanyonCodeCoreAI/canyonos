# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The workflow group's runtime: an agentless Local Controller that the CanyonOS API
hands each workflow call to over gRPC, and the Redis record that tells the API which
routes the workflow group serves.

The CanyonOS API serves every route over HTTP (`POST /<workflow_id>`,
`GET /status/<request_id>`, answers, questions and webhooks); this container serves
none of them.
"""

import json

from canyonos_core.schema import qualified_name

# CPUs the endpoint's container gets.
ENDPOINT_CPUS = 2

# The name of the endpoint's replica spec; agents are named `<workflow>.<agent>`, so
# none can take it.
ENDPOINT_AGENT_NAME = "endpoint"

# The CanyonOS API reads the workflow group's routes here.
ADDRESS_KEY = "endpoint:address"

# The Global Controller writes every webhook, secret included, here for the API.
WEBHOOKS_KEY = "endpoint:webhooks"

# The Global Controller writes the workflow group's id and its workflows here.
IDENTITY_KEY = "controller:identity"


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
