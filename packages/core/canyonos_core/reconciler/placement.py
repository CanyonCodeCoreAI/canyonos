# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Choose the machine each new replica runs on."""


def place(machines, provider_name, replica):
    """Put a replica on its provider's least loaded machine, by the larger of CPU and
    memory fill; a machine started for one agent takes one of its replicas. A pool never
    refuses. None when the provider has no machine for it."""
    agent_name = replica["agent_spec"]["name"]
    candidates = [
        m
        for m in machines
        if m["provider"] == provider_name
        and (
            m["record"].get("agent_name") is None
            or (m["record"]["agent_name"] == agent_name and not m["used"]["replicas"])
        )
    ]
    if not candidates:
        return None
    machine = min(
        candidates,
        key=lambda m: (
            max(
                m["used"]["cpu"] / m["capacity"]["cpu"],
                m["used"]["memory"] / m["capacity"]["memory"],
            )
            if m["capacity"]
            else 0
        ),
    )
    machine["used"]["cpu"] += replica["cpu"]
    machine["used"]["memory"] += replica["memory"]
    machine["used"]["replicas"] += 1
    machine["replicas"].append(replica)
    return machine
