# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Picks what starts, replaces and removes a workflow group's replicas, and how they run.
Every orchestrator must keep `agent:<agent>:desired_replicas` and
`agent_instance:<replica_id>` (`address` written last) current in Redis for the GC."""

import importlib
import os
from typing import TYPE_CHECKING, Protocol, cast

TARGET_ENV = "CANYONOS_TARGET"
# Each target's runtime module, by CANYONOS_TARGET; unset means Docker and EC2.
_RUNTIMES = {
    "": "canyonos_core.reconciler.docker_runtime",
    "venv": "canyonos_core.reconciler.venv_runtime",
}


class Orchestrator(Protocol):
    """The methods every orchestrator has, and the only ones the Global Controller may call."""

    telemetry_only_through_collector: bool

    def remove_stale_containers(self): ...
    def start_support_services(self): ...
    def register_background_processes(self, supervisor): ...
    def restart_stalled_reconciler(self, supervisor): ...
    def undo_support_services(self): ...
    def set_replicas(self, agent_name, count): ...
    def apply_configured_replicas(self, counts): ...
    def forget_removed_agents(self, removed): ...
    def can_reach(self, url): ...
    def poll_machine_metrics(self): ...
    def machine_redis_for_replica(self, replica): ...
    def replica_log_tail(self, replica, lines): ...
    def remove_all_replicas(self): ...
    def stop_support_services(self, clean): ...


def orchestrator_for(gc) -> Orchestrator:
    """The orchestrator for this process, from CANYONOS_TARGET (unset: the reconciler)."""
    target = os.environ.get(TARGET_ENV, "")
    if target == "":
        from canyonos_core.controller.canyon_orchestrator import CanyonOrchestrator

        return CanyonOrchestrator(gc)
    if target == "venv":
        from canyonos_core.controller.canyon_orchestrator import VenvOrchestrator

        return VenvOrchestrator(gc)
    if target == "kubernetes":
        from canyonos_core.kubernetes.orchestrator import KubernetesOrchestrator

        return KubernetesOrchestrator(gc)
    raise ValueError(
        f"Unknown {TARGET_ENV} {target!r}: use kubernetes or venv, or leave it unset "
        "for Docker and EC2."
    )


class Runtime(Protocol):
    """The names every runtime module defines, and the only ones callers may use."""

    CLAIMED_PORT_FIELDS: tuple[str, ...]
    FIRST_CLAIMED_PORT: int
    RESTARTS_ON_FAILURE: bool
    RUNS_COLLECTOR_CONTAINER: bool

    def agent_builder(self, workspace, manifest, config): ...
    def publishes_port(self, machine): ...
    def launch(
        self,
        controller,
        machine,
        agent_spec,
        host_port,
        replica_id,
        replica_uid,
        gateway_port=...,
        proxy_port=...,
    ): ...
    def remove_container(self, controller, record): ...
    def is_running(self, controller, record): ...
    def log_tail(self, run_cmd, record, lines): ...


def runtime() -> Runtime:
    """The runtime module of this process's target, from CANYONOS_TARGET (unset: Docker)."""
    target = os.environ.get(TARGET_ENV, "")
    if target not in _RUNTIMES:
        raise ValueError(
            f"{TARGET_ENV} {target!r} has no runtime: use venv, or leave it unset for "
            "Docker and EC2."
        )
    return cast(Runtime, importlib.import_module(_RUNTIMES[target]))


if TYPE_CHECKING:
    from canyonos_core.reconciler import docker_runtime, venv_runtime

    # ty fails here when a runtime module stops matching Runtime.
    _DOCKER: Runtime = docker_runtime
    _VENV: Runtime = venv_runtime
