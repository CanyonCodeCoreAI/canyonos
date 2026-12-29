# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The Redis keys two or more core files use, each named once: a constant, or a function
of the ID in the key, which gives a SCAN pattern for `"*"`. A key with an owner, such as
the routing table's in routing.py, stays there."""

# The requests whose root call finished, for the Global Controller to clean up.
COMPLETED_REQUESTS_KEY = "request:completed"
# Each workflow's action when a request reaches its max cost, as JSON by workflow name.
ON_MAX_COST_KEY = "budget:on_max_cost"
# What `<file>.yaml` holds, as JSON.
LLMS_CONFIG_KEY = "llms:config"
PROMPTS_CONFIG_KEY = "prompts:config"
SCALING_CONFIG_KEY = "scaling:config"
# The current model prices, which add to llm_prices.json's.
LLM_PRICES_KEY = "llm_prices:models"
# Each workflow's `router:` and workflow group, as JSON by workflow name.
ROUTER_URLS_KEY = "router:urls"


def future_key(future_id):
    """One call's hash: its request, agent, method, arguments, times and outcome."""
    return f"future:{future_id}"


def future_consumers_key(future_id):
    """The set of addresses a call's result is sent to."""
    return f"future:{future_id}:consumers"


def future_logs_key(future_id):
    """The stream that holds a call's log entries."""
    return f"future:{future_id}:logs"


def future_model_key(future_id):
    """The hash of model responses a call keeps for a rerun."""
    return f"future:{future_id}:model"


def future_keys(future_id):
    """Every key of one call, with the `:children` replicas of 0.2.4 and older write."""
    return [
        future_key(future_id),
        f"future:{future_id}:children",
        future_consumers_key(future_id),
        future_logs_key(future_id),
        future_model_key(future_id),
    ]


def request_context_key(request_id):
    """The `_context` a request was sent with, as JSON."""
    return f"request:{request_id}:context"


def request_cost_key(request_id):
    """What a request's model calls cost so far, in USD."""
    return f"request:{request_id}:cost"


def request_futures_key(request_id):
    """The set of a request's call IDs."""
    return f"request:{request_id}:futures"


def request_locked_key(request_id):
    """Set by cleanup: while it exists, no write recreates the request's keys."""
    return f"request:{request_id}:locked"


def request_result_key(request_id):
    """The hash of a request's outcome, kept a while after cleanup."""
    return f"request:{request_id}:result"


def request_root_key(request_id):
    """The ID of a request's root call."""
    return f"request:{request_id}:future"


def request_waiting_key(request_id):
    """The list of questions a request waits on, as JSON, newest first."""
    return f"request:{request_id}:waiting"


def affinity_key(request_id):
    """The hash of the replica each stateful agent of a request is bound to."""
    return f"affinity:{request_id}"


def telemetry_delivered_key(request_id):
    """Set once a request's spans and logs are stored, so cleanup may run."""
    return f"telemetry:delivered:{request_id}"


def controller_status_key(address):
    """The status of the replica at `address`, its Local Controller's `host:port`."""
    return f"controller:{address}:status"


def controller_metrics_key(address):
    """The hash of a replica's heartbeat and request counters."""
    return f"controller:{address}:metrics"


def controller_draining_key(address):
    """Set when the reconciler starts draining a replica."""
    return f"controller:{address}:draining"


def agent_replicas_key(agent_name):
    """The set of an agent's replica IDs."""
    return f"agent:{agent_name}:instances"


def replica_record_key(replica_id):
    """The hash of one replica's record: its agent, machine, address and container."""
    return f"agent_instance:{replica_id}"


def replica_hourly_cost_key(replica_id):
    """What one replica costs an hour, in USD."""
    return f"agent:{replica_id}:hourly_cost"


def machine_record_key(launch_id):
    """The hash of one started machine's record."""
    return f"machine_record:{launch_id}"


def machine_metrics_key(host):
    """The hash of a machine's latest resource usage."""
    return f"machine:{host}:metrics"
