# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The orchestrators on Docker and EC2, and on venv (see controller/orchestrator.py for
what an orchestrator owes the Global Controller)."""

import logging
import os
import sys
import threading
import time

from canyonos_core.controller.controller_context import default_redis_port
from canyonos_core.controller.orchestrator import runtime
from canyonos_core.controller.utils.container_names import redis_container_name
from canyonos_core.machine_metrics_poller.poller import MachineMetricsPoller
from canyonos_core.reconciler import reconciler, replicas, state

logger = logging.getLogger(__name__)

# Longer than a pass should take: one EC2 replica launch can wait about 12 minutes.
RECONCILER_STALL_SECONDS = 900


class CanyonOrchestrator:
    """Docker and EC2: the Global Controller starts the replicas' Redis and collectors,
    and its reconciler process keeps each agent at its desired count."""

    # The Global Controller writes the CanyonOS API's database itself, so a finished
    # request can be cleaned up when the collector is out (_clean_undelivered).
    telemetry_only_through_collector = False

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
        """Undo `start_support_services` after initialization failed: remove the Redis it
        started, keeping its data, and leave one it reused, with the last run's data."""
        self.gc._stop_metrics_collectors()
        try:
            redis_failures = self._stop_redis(launched_only=True)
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

    def set_replicas(self, agent_name, count):
        """Make `count` the agent's desired replica count; the reconciler converges."""
        desired = state.set_desired(self.gc.redis, agent_name, count)
        self.gc._request_reconcile(agent_name)
        return desired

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
        return runtime().log_tail(self.gc._run_cmd, replica, lines)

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
            failures += self._stop_redis()
        else:
            failures.append("redis: kept for the next startup to reconcile")
        return failures

    def _stop_redis(self, launched_only=False):
        """Remove this controller's Redis; returns what it could not remove."""
        return self.gc._stop_redis_containers(launched_only=launched_only) or []


class VenvOrchestrator(CanyonOrchestrator):
    """venv: Redis and one replica per workflow run as processes on this machine, the
    reconciler and the collector as threads here."""

    def remove_stale_containers(self):
        """A dead process is already gone."""

    def start_support_services(self):
        port = self.gc.config.get("redis", {}).get("port", default_redis_port())
        replicas.start_redis_process(port)
        self.gc._adopt_local_redis(redis_container_name("localhost"), port)
        collector = MachineMetricsPoller(
            self.gc.redis,
            replicas.machine_metrics_key("localhost"),
            self.gc.config.get("poll_interval", 5),
        )
        threading.Thread(target=collector.run, daemon=True).start()

    def register_background_processes(self, supervisor):
        workspace = os.path.abspath(self.gc.workspace)
        self._reconciler = threading.Thread(
            target=reconciler.Reconciler(workspace).run, daemon=True
        )
        self._reconciler.start()

    def restart_stalled_reconciler(self, supervisor):
        """A thread can't be killed, so a stalled one stays."""

    def set_replicas(self, agent_name, count):
        return super().set_replicas(agent_name, min(count, 1))

    def stop_support_services(self, clean):
        # It must end before the teardown flag clears, or it refills what it just removed.
        reconciler._running = False
        self._reconciler.join()
        return super().stop_support_services(clean)

    def _stop_redis(self, launched_only=False):
        replicas.stop_process(redis_container_name("localhost"))
        return []
