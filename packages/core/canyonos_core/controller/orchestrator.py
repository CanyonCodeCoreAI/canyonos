# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The orchestrator: what starts, replaces and removes a workflow group's replicas, behind
the one object the Global Controller asks.

The Global Controller decides: config, policies, how many replicas each agent should
have, cleanup, telemetry. Running those replicas -- starting them, replacing them,
reading their machines, removing them on teardown -- goes through `gc.orchestrator`, so no
other Global Controller code needs to know where it runs.

`CanyonOrchestrator` is CanyonOS running them itself, on Docker and EC2: Redis and
machine-metrics containers, and the reconciler process with its providers. The
methods it calls stay on GlobalController, unchanged.

`KubernetesOrchestrator` (kubernetes/orchestrator.py) is Kubernetes: the operator and
Kubernetes run the pods, and the Global Controller only sets each CanyonAgent's replica
count.

`orchestrator_for` picks the implementation once, from CANYONOS_TARGET; unset means
the reconciler.

The methods are only half of what an orchestrator owes the Global Controller. The
other half is in the workflow group's Redis, which the Global Controller reads directly
(`state.get_desired`, `list_replicas`), so every orchestrator must keep these up to
date in the reconciler's format:

- `agent:<agent>:desired_replicas`: each agent's desired replica count.
- `agent_instance:<replica_id>`: one hash per running replica. `address` is written
  last: a record without it is a replica still starting.

On Docker and EC2 the reconciler writes them; on Kubernetes the operator does. Which
fields a record has, the replica's ID, and the env each replica starts with are the
replica contract, replica_contract.json beside this file; the E2E suites check both
targets against it (tests/e2e/replica_contract.py).
"""

import logging
import os
import socket
import sys
import time

from canyonos_core.reconciler import replicas, state

logger = logging.getLogger(__name__)

TARGET_ENV = "CANYONOS_TARGET"

# Longer than a pass should take: one EC2 replica launch can wait about 12 minutes.
RECONCILER_STALL_SECONDS = 900


class CanyonOrchestrator:
    """Docker and EC2: the Global Controller starts the replicas' Redis and collectors,
    and its reconciler process keeps each agent at its desired count."""

    def __init__(self, gc):
        self.gc = gc

    def remove_stale_containers(self):
        """Remove Redis and metrics containers a previous run left behind."""
        self.gc._remove_stale_containers()

    def start_support_services(self):
        """Start what the replicas need before the config is published: one Redis per
        machine, then one machine-metrics collector per machine."""
        self.gc._launch_redis_containers()
        self.gc._launch_metrics_collectors()

    def register_background_processes(self, supervisor):
        """Register the reconciler with the Global Controller's process supervisor."""
        supervisor.register(
            "reconciler",
            [
                sys.executable,
                "-m",
                "canyonos_core.reconciler",
                "--workspace",
                os.path.abspath(self.gc.workspace),
            ],
        )

    def restart_stalled_reconciler(self, supervisor):
        """Restart the reconciler when it has not started a pass in RECONCILER_STALL_SECONDS."""
        beat = float(self.gc.redis.get(state.HEARTBEAT_KEY) or 0)
        if (
            time.time() - max(beat, self.gc._reconciler_since)
            > RECONCILER_STALL_SECONDS
        ):
            logger.warning(
                "The reconciler has not started a pass in %ds; restarting it.",
                RECONCILER_STALL_SECONDS,
            )
            supervisor.restart("reconciler")
            self.gc._reconciler_since = time.time()

    def undo_support_services(self):
        """Undo `start_support_services` after initialization failed."""
        self.gc._stop_metrics_collectors()
        try:
            redis_failures = self.gc._stop_redis_containers()
            if redis_failures:
                logger.warning(
                    "Redis cleanup after initialization failure was incomplete: %s",
                    "; ".join(redis_failures),
                )
        except Exception as cleanup_error:
            logger.warning(
                "Failed to clean up Redis after initialization failure: %s",
                cleanup_error,
            )

    def mark_images_ready(self):
        """Let the reconciler launch replicas, once this deploy's images are built, and
        wake it to do so."""
        state.set_images_ready(self.gc.redis)
        self.gc._request_reconcile(state.WAKE_ALL)

    def restart_on_failure(self):
        """Have Docker start this Global Controller's container again when it crashes. Set
        once the deploy is live, so a deploy that fails to start is not retried forever."""
        # Docker names a container's host after its ID.
        container = socket.gethostname()
        result = self.gc._run_cmd(
            ["docker", "update", "--restart", "on-failure", container], "localhost"
        )
        if result.returncode != 0:
            logger.warning(
                "Docker will not restart this Global Controller if it crashes: %s",
                result.stderr.strip(),
            )

    def set_replicas(self, agent_name, count):
        """Make `count` the agent's desired replica count; the reconciler converges."""
        desired = state.set_desired(self.gc.redis, agent_name, count)
        self.gc._request_reconcile(agent_name)
        return desired

    def replace_replica(self, agent_name, replica_id):
        """Destroy one replica; a new one starts in its place since the desired count stays."""
        state.request_replace(self.gc.redis, replica_id)
        self.gc._request_reconcile(agent_name)
        return replica_id

    def apply_configured_replicas(self, counts):
        """Reset each agent in `counts`, {agent: count}, to its configured replica count."""
        for agent_name, count in counts.items():
            self.gc._set_replicas(agent_name, count)

    def forget_removed_agents(self, removed):
        """After a config reload: forget removed agents and converge everything."""
        for name in removed:
            self.gc.redis.delete(state.desired_key(name))
        self.gc._request_reconcile(state.WAKE_ALL)

    def can_reach(self, url):
        """Whether this process can reach `url`, an address the config names: on Docker
        and EC2, any."""
        return True

    def poll_machine_metrics(self):
        """Persist each machine's collector sample for telemetry."""
        self.gc._poll_machine_metrics()

    def machine_redis_for_replica(self, replica):
        """The Redis a replica reports its status and metrics to: its machine's."""
        return self.gc.machine_redis_for_replica(replica)

    def replica_log_tail(self, replica, lines):
        """The last lines of the replica container's output, read on its machine."""
        return replicas.log_tail(self.gc._run_cmd, replica, lines)

    def remove_all_replicas(self):
        """At teardown, have the reconciler remove every replica. True once none are
        left."""
        return self.gc._remove_all_replicas()

    def stop_support_services(self, clean):
        """After the supervised processes stopped: clear the teardown flag and remove
        the collectors, and Redis too when `clean` (every replica is gone and nothing
        failed). Returns what it could not remove."""
        failures = []
        # The reconciler did the removing, so it had to outlive `remove_all_replicas`;
        # clearing the flag before it died would have it refill everything just removed.
        try:
            state.clear_stopping(self.gc.redis)
        except Exception as e:
            failures.append(f"stopping flag: {e}")
        self.gc._stop_metrics_collectors()
        # Replica records live in Redis; removing it with replicas left would orphan them.
        if clean and not failures:
            failures += self.gc._stop_redis_containers() or []
        else:
            failures.append("redis: kept for the next startup to reconcile")
        return failures


def orchestrator_for(gc):
    """The orchestrator for this process, from CANYONOS_TARGET (unset: the reconciler)."""
    target = os.environ.get(TARGET_ENV, "")
    if target == "":
        return CanyonOrchestrator(gc)
    if target == "kubernetes":
        from canyonos_core.kubernetes.orchestrator import KubernetesOrchestrator

        return KubernetesOrchestrator(gc)
    raise ValueError(
        f"Unknown {TARGET_ENV} {target!r}: use kubernetes, or leave it unset for "
        "Docker and EC2."
    )
