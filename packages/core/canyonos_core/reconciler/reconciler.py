# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The reconciler process: starts and removes replicas until each agent runs the count
recorded in Redis."""

import argparse
import json
import logging
import os
import signal
import socket
import sys
import time
from functools import partial

import redis

from canyonos_core.controller.controller_context import (
    ControllerContext,
    list_replicas,
)
from canyonos_core.controller.orchestrator import runtime
from canyonos_core.controller.utils.container_log import dump_container_log
from canyonos_core.controller.utils.redis_client import (
    record_replica_failure,
    replica_failures_key,
)
from canyonos_core.reconciler import state
from canyonos_core.reconciler.machine_provisioner import MachineProvisioner
from canyonos_core.reconciler.parallel import run_in_parallel
from canyonos_core.reconciler.redis_rotation import RedisPasswordRotation
from canyonos_core.reconciler.replica_provisioner import ReplicaProvisioner
from canyonos_core.reconciler.replicas import DRAIN_TIMEOUT_SECONDS
from canyonos_core.reconciler.routing import publish_up_agents
from canyonos_shared.redis_keys import (
    controller_metrics_key,
    controller_status_key,
    replica_record_key,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Wake-queue block: bounds how long shutdown waits, not the sweep cadence.
WAKE_TIMEOUT_SECONDS = 1

TCP_PROBE_TIMEOUT_SECONDS = 2

_running = True


def stop():
    """End `Reconciler.run` in this process after the pass it is in: for a signal, or
    when venv, which runs it as a thread, stops."""
    global _running
    _running = False


def _handle_shutdown(signum, frame):
    stop()


class Reconciler(object):
    """Converges observed replicas onto the desired replica counts in Redis."""

    def __init__(self, workspace, sweep_interval=None):
        self.context = ControllerContext(workspace)
        self.context.attach_local_machine_redis()
        self.machine_provisioner = MachineProvisioner(self.context)
        self.replica_provisioner = ReplicaProvisioner(self.context)
        self.redis_password_rotation = RedisPasswordRotation(
            self.context, self.machine_provisioner
        )
        self.sweep_interval = sweep_interval or self.context.poll_interval

        # A replica reports on GlobalController's poll cadence; allow a couple of misses.
        self.stale_after = 3 * self.context.poll_interval

        # A replica that has never reported yet is still starting, not unhealthy.
        self.startup_grace = max(30, 3 * self.context.poll_interval)

        self._seen_healthy = set()  # replica_id, once it has answered and reported
        # Address -> when this reconciler first saw that replica's heartbeat stale.
        self._stale_since = {}

        # Agent -> (replicas to run, machines to keep) while it has replicas on old code.
        self._rollouts = {}

    def _reconcile(self, agent_names=None):
        """Converge the named agents, or every configured agent when agent_names is None,
        and publish which agents have a replica up."""
        self.context.redis.set(state.HEARTBEAT_KEY, time.time())
        if self.context.refresh_agent_specs_from_redis():
            logger.info(
                "Adopted %d published agent spec(s).", len(self.context.agent_specs)
            )
        try:
            # Replicas first: if this stops halfway, the machine is still recorded and found again.
            dead = self.machine_provisioner.find_dead()
            if dead:
                # Their relaunches start fresh, with the startup grace a new replica gets.
                self._seen_healthy.difference_update(
                    self.replica_provisioner.forget_replicas_on(dead)
                )
        except Exception as e:  # noqa: BLE001
            dead = []
            logger.warning("Could not check for dead machines: %s", e)
        # desired_agent_specs falls back to the configured count, so a fill would undo the stop.
        if state.is_stopping(self.context.redis):
            self._terminate_machines()
            self._publish_up_agents()
            return
        if dead:
            try:
                self.machine_provisioner.terminate(dead)
            except Exception as e:  # noqa: BLE001
                logger.warning("Could not terminate dead machines: %s", e)
        if agent_names is None:
            try:
                self.machine_provisioner.restart_dead_redis()
                self.machine_provisioner.restart_dead_collectors()
            except Exception as e:  # noqa: BLE001
                logger.warning("Could not restart dead Redis or collectors: %s", e)
            # Before the removals: a replacement it asks for is drained in this pass.
            try:
                self.redis_password_rotation.advance()
            except Exception as e:
                logger.warning("Could not advance the Redis password rotation: %s", e)

        names = (
            agent_names
            if agent_names is not None
            else list(self.context.agent_specs_by_name)
        )
        checked = False
        for name in names:
            try:
                checked |= self._remove_unwanted(name)
            except Exception as e:  # noqa: BLE001
                logger.warning("Failed to remove unwanted replicas of %s: %s", name, e)
        if agent_names is None:
            try:
                self._remove_replicas_of_removed_agents()
            except Exception as e:  # noqa: BLE001
                logger.warning("Failed to remove replicas of removed agents: %s", e)

        try:
            self.replica_provisioner.remove_unfinished()
        except Exception as e:  # noqa: BLE001
            logger.warning("Failed to remove unfinished launches: %s", e)
        # Before provisioning, which can take minutes on EC2: liveness must not wait on it.
        self._publish_up_agents()

        # A named agent that could not be checked has nothing to fill into.
        if agent_names is not None and not checked:
            return
        try:
            desired_specs = state.desired_agent_specs(
                self.context.redis, self.context.agent_specs
            )
            # The whole spec list: ensure_replicas republishes routing from what it is handed.
            agent_specs = [
                {**spec, "replicas": self._rollouts[spec["name"]][0]}
                if spec["name"] in self._rollouts
                else spec
                for spec in desired_specs
            ]
            machine_specs = [
                {**spec, "replicas": self._rollouts[spec["name"]][1]}
                if spec["name"] in self._rollouts
                else spec
                for spec in desired_specs
            ]
            self.machine_provisioner.start_missing(agent_specs)
            # After start_missing, which records the machines replacing them.
            surplus = self.machine_provisioner.find_surplus(machine_specs)
            if surplus:
                self._terminate_machines(surplus)
            machines = [
                machine
                for machine in self.machine_provisioner.machines_for_replicas()
                if machine["launch_id"] not in surplus
            ]
            # Replicas wait for this deploy's images; marking them built wakes this loop.
            if state.images_ready(self.context.redis):
                self.replica_provisioner.ensure_replicas(
                    agent_specs, machines, only=agent_names
                )
        except Exception as e:  # noqa: BLE001
            logger.warning("Failed to provision missing replicas: %s", e)

    def _remove_unwanted(self, agent_name):
        """Remove an agent's unhealthy replicas and drain its surplus ones. One draining
        itself, on SIGTERM, is marked draining, so it is replaced at once. Moves it onto
        new code one replica at a time: one extra runs, and an old one drains once every
        new one is up. Returns False when the agent is unknown."""
        agent_spec = self.context.agent_specs_by_name.get(agent_name)
        if agent_spec is None:
            logger.warning(
                "Wake signal for unknown agent %s; it is not in %s",
                agent_name,
                self.context.workspace,
            )
            return False

        redis_client = self.context.redis
        desired = state.get_desired(redis_client, agent_name, agent_spec["replicas"])
        code_version = agent_spec["code_version"]

        replicas = list_replicas(redis_client, agent_name)
        for replica in replicas:
            # Routing republishes fan out to machine_redis, so every machine needs a client first.
            self.context.machine_redis_for_replica(replica)
        for replica in replicas:
            # Every drain started here writes draining_at first, so this one is its own.
            if "draining_at" not in replica and self._reports_draining(replica):
                logger.info(
                    "Replica %s is draining itself; routing around it, starting its "
                    "replacement and removing it once it exits",
                    replica["replica_id"],
                )
                self.replica_provisioner.mark_draining_itself(replica)

        live = sorted(
            (replica for replica in replicas if "draining_at" not in replica),
            key=lambda replica: float(replica["created_at"]),
        )
        # Old: started from other code than the last build's, or with an old Redis password.
        passwords_before = state.old_redis_passwords_before(redis_client)

        def is_old(replica):
            return replica.get("code_version", "") != code_version or (
                passwords_before is not None
                and float(replica.get("created_at") or 0) < passwords_before
            )

        old = [r for r in live if is_old(r)]
        wanted = desired + 1 if old and desired else desired
        kept_old = old[:desired]
        new = [r for r in live if r not in old][: wanted - len(kept_old)]
        surplus = {r["replica_id"] for r in live if r not in kept_old + new}
        # Once the extra one runs and every new one is up: an old one not up, else the oldest.
        if (
            kept_old
            and len(kept_old) + len(new) == wanted
            and all(map(self._is_up, new))
        ):
            pick = next((r for r in kept_old if not self._is_up(r)), kept_old[0])
            replace = pick["replica_id"]
        else:
            replace = None
        if desired and any(map(is_old, replicas)):
            # One extra while an old one stays live; no machine with a replica on it is trimmed.
            target = desired + (len(kept_old) > (replace is not None))
            kept = len(kept_old) + len(new) - (replace is not None)
            self._rollouts[agent_name] = (
                target,
                len(replicas) + max(0, target - kept),
            )
        else:
            self._rollouts.pop(agent_name, None)
        for replica in replicas:
            replica_id = replica["replica_id"]
            reason = self._removal_reason(
                replica, replica_id, desired, surplus, replace
            )
            if reason in ("unhealthy", "stopped"):
                self._remove_without_draining(replica_id, replica, reason)
            elif reason is not None:
                self._drain_replica(replica_id, replica, reason)
        return True

    def _removal_reason(self, replica, replica_id, desired, surplus, replace):
        # Once started, a drain runs to the end even if the replica is wanted again.
        if "draining_at" in replica:
            return "drain in progress"
        if replica_id == replace:
            return "replaced by a new replica"
        if replica_id in surplus:
            return f"surplus to desired count {desired}"
        if not self._is_healthy(replica, replica_id):
            return self._down_reason(replica)
        return None

    def _down_reason(self, replica):
        """Why a replica that no longer answers is removed: "stopped" when it reports
        that it stopped itself, a clean exit, else "unhealthy"."""
        return "stopped" if self._status(replica) == "stopped" else "unhealthy"

    def _remove_without_draining(self, replica_id, replica, reason):
        """Remove a replica without draining, first copying an unhealthy one's last output
        into this log. One still exiting on its own (_is_exiting) is left until it has
        exited. Returns True once removed."""
        if self._is_exiting(replica):
            logger.info(
                "Replica %s stopped itself; removing it once it exits", replica_id
            )
            return False
        logger.info("Removing replica %s (%s)", replica_id, reason)
        self._stale_since.pop(replica.get("address"), None)
        if reason == "unhealthy":
            dump_container_log(
                replica, reason, partial(runtime().log_tail, self.context.run_cmd)
            )
            self._record_failure(replica, replica_id)
        self._seen_healthy.discard(replica_id)
        self.replica_provisioner.remove_replica(replica_id, drain=False)
        return True

    def _record_failure(self, replica, replica_id):
        """Add an unhealthy replica's failure to its agent's list in this Redis, which
        the CanyonOS API reads: the reason the replica recorded in its machine's Redis,
        else that it stopped reporting. Best effort."""
        agent_name = replica["agent_name"]
        machine_redis = self.context.machine_redis_for_replica(replica)
        try:
            own = [
                entry
                for raw in machine_redis.lrange(replica_failures_key(agent_name))
                if (entry := json.loads(raw)).get("replica_id") == replica_id
            ]
            # Its machine's Redis is this one: the replica's own entry is already here.
            if own and machine_redis is self.context.redis:
                return
            record_replica_failure(
                self.context.redis.client,
                agent_name,
                replica_id,
                own[0]["reason"] if own else "The replica stopped reporting its health",
                at=own[0]["at"] if own else None,
            )
        except (redis.RedisError, ValueError, KeyError) as e:
            logger.warning("Could not record why replica %s failed: %s", replica_id, e)

    def _remove_replicas_of_removed_agents(self):
        """Drain replicas of agents that are no longer in the published specs."""
        for replica in list_replicas(self.context.redis):
            if replica["agent_name"] in self.context.agent_specs_by_name:
                continue
            self.context.machine_redis_for_replica(replica)
            self._drain_replica(
                replica["replica_id"],
                replica,
                "agent removed from config",
            )

    def _terminate_machines(self, launch_ids=None):
        """Terminate these machines, or every machine when launch_ids is None, one step per
        pass: drain the replicas on them, all at once, then terminate each machine once none
        is left."""
        drains = {}
        for replica in list_replicas(self.context.redis):
            if launch_ids is not None and replica["machine"] not in launch_ids:
                continue
            replica_id = replica["replica_id"]
            self.context.machine_redis_for_replica(replica)
            drains[replica_id] = partial(
                self._drain_replica, replica_id, replica, "its machine is terminating"
            )
        for replica_id, _, error in run_in_parallel(drains):
            if error:
                logger.warning(
                    "Failed to remove %s off its machine: %s", replica_id, error
                )
        try:
            self.replica_provisioner.remove_unfinished()
            # A machine goes only once every replica on it, unfinished launches too, is gone.
            occupied = {
                self.context.redis.hget(key, "machine")
                for key in self.context.redis.scan_keys(replica_record_key("*"))
            }
            self.machine_provisioner.terminate(launch_ids, keep=occupied)
        except Exception as e:  # noqa: BLE001
            logger.warning("Failed to terminate machines: %s", e)

    def _drain_replica(self, replica_id, replica, reason):
        """Take one step towards removing a replica, draining it first unless it is
        unhealthy, a toy group's or draining itself; one that stopped or drains itself
        goes only once it has exited. Returns True once removed."""
        if "draining_itself" in replica:
            return self._remove_once_exited(replica_id, replica)
        if self.context.config["deploy_mode"] == "toy":
            return self._remove_without_draining(replica_id, replica, reason)
        # One that stopped answering has no requests left to finish.
        if not self._is_healthy(replica, replica_id):
            return self._remove_without_draining(
                replica_id, replica, self._down_reason(replica)
            )

        if "draining_at" not in replica:
            logger.info("Draining replica %s (%s)", replica_id, reason)
        if not self.replica_provisioner.remove_replica(replica_id):
            return False
        logger.info("Removed replica %s (drained)", replica_id)
        self._seen_healthy.discard(replica_id)
        self._stale_since.pop(replica.get("address"), None)
        return True

    def _remove_once_exited(self, replica_id, replica):
        """Remove a replica draining itself once its container has exited, or
        DRAIN_TIMEOUT_SECONDS after it was marked. Returns True once removed."""
        draining_for = time.time() - float(replica["draining_at"])
        if draining_for < DRAIN_TIMEOUT_SECONDS and runtime().is_running(
            self.context, replica
        ):
            return False
        return self._remove_without_draining(
            replica_id, replica, self._down_reason(replica)
        )

    def _is_healthy(self, replica, replica_id):
        """Return True if the replica answers on its port and reports fresh metrics, or
        has not reported yet but may still be starting."""
        if self._port_is_open(replica) and self._reports_are_fresh(replica):
            # A replica writes its status together with its first heartbeat.
            if self._status(replica):
                self._seen_healthy.add(replica_id)
            return True
        if replica_id not in self._seen_healthy and self._may_still_be_booting(replica):
            return True
        return False

    def _port_is_open(self, replica):
        """Whether something is listening at the replica's address, the one the Global
        Controller calls: by name on the workflow group's network, or at another machine's IP."""
        host, _, port = replica.get("address", "").rpartition(":")
        if not host or not port:
            return False
        try:
            with socket.create_connection(
                (host, int(port)), timeout=TCP_PROBE_TIMEOUT_SECONDS
            ):
                return True
        except (OSError, ValueError):
            return False

    def _reports_are_fresh(self, replica):
        """Whether the replica's metrics heartbeat is recent, or was first seen stale less
        than stale_after ago by this reconciler's clock; after a Redis outage every
        heartbeat is old until its replica writes the next one."""
        machine_redis = self.context.machine_redis_for_replica(replica)
        # The agent writes this key from its own env, under its address.
        key = controller_metrics_key(replica["address"])
        try:
            metrics = machine_redis.hgetall(key)
        except Exception as e:
            logger.warning("Failed to read metrics for %s: %s", key, e)
            return True  # a Redis blip is not evidence the replica is unhealthy

        address = replica.get("address")
        try:
            fresh = time.time() - float(metrics["observed_at"]) <= self.stale_after
        except (KeyError, TypeError, ValueError):
            fresh = False
        if fresh:
            self._stale_since.pop(address, None)
            return True
        stale_since = self._stale_since.setdefault(address, time.monotonic())
        return time.monotonic() - stale_since < self.stale_after

    def _publish_up_agents(self):
        """Publish to each machine's Redis every agent with a replica up: not draining
        and reporting `healthy` with a fresh heartbeat. Covers every agent, not only
        those reconciled this pass."""
        try:
            up = set()
            for replica in list_replicas(self.context.redis):
                agent_spec = self.context.agent_specs_by_name.get(replica["agent_name"])
                if agent_spec and "draining_at" not in replica and self._is_up(replica):
                    up |= {
                        spec["name"]
                        for spec in [agent_spec, *agent_spec.get("agents", [])]
                    }
            publish_up_agents(up, self.context.redis, self.context.machine_redis)
        except Exception as e:  # noqa: BLE001
            logger.warning("Failed to publish the agents up: %s", e)

    def _is_up(self, replica):
        return self._status(replica) == "healthy" and self._reports_are_fresh(replica)

    def _is_exiting(self, replica):
        """Whether the replica stopped itself and its container is still exiting, as after
        a drain's `docker stop`. Only while its heartbeat is fresh, so one stuck exiting is
        still removed."""
        return (
            self._status(replica) == "stopped"
            and self._reports_are_fresh(replica)
            and runtime().is_running(self.context, replica)
        )

    def _reports_draining(self, replica):
        """Whether the replica's heartbeat says it is draining, whoever started the drain:
        this reconciler, or the replica itself on SIGTERM. False if it can't be read."""
        machine_redis = self.context.machine_redis_for_replica(replica)
        key = controller_metrics_key(replica["address"])
        try:
            return machine_redis.hget(key, "canyonos.agent.draining") == "1"
        except Exception as e:  # noqa: BLE001
            logger.warning("Failed to read whether %s is draining: %s", key, e)
            return False

    def _status(self, replica):
        """The status the replica reports, or None if it can't be read."""
        machine_redis = self.context.machine_redis_for_replica(replica)
        try:
            return machine_redis.get(controller_status_key(replica["address"]))
        except Exception as e:
            logger.warning("Failed to read the status of %s: %s", replica["address"], e)
            return None

    def _may_still_be_booting(self, replica):
        created_at = replica.get("created_at")
        if not created_at:
            return False
        try:
            return time.time() - float(created_at) <= self.startup_grace
        except (TypeError, ValueError):
            return False

    def run(self):
        """Reconcile at startup, then whenever the Global Controller signals a change,
        and on a fixed interval, until stopped."""
        logger.info(
            "Reconciler started for %d agent(s), sweeping every %ds.",
            len(self.context.agent_specs_by_name),
            self.sweep_interval,
        )
        # A reused Redis may hold an earlier deploy's launch and machine errors.
        self.context.redis.delete(state.LAUNCH_ERRORS_KEY, state.MACHINE_ERRORS_KEY)
        self._reconcile()
        last_sweep = time.monotonic()

        while _running:
            try:
                signals = state.wait_for_wake_signals(
                    self.context.redis, timeout=WAKE_TIMEOUT_SECONDS
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("Failed to read the wake queue: %s", e)
                time.sleep(WAKE_TIMEOUT_SECONDS)
                continue

            if state.WAKE_ALL in signals:
                # A config reload wakes all; new replicas need the reloaded config.
                self.context.refresh_config()
                try:
                    self._reconcile()
                except Exception as e:  # noqa: BLE001
                    logger.warning("Failed to reconcile all agents: %s", e)
                last_sweep = time.monotonic()
            elif signals:
                try:
                    self._reconcile(sorted(signals))
                except Exception as e:  # noqa: BLE001
                    logger.warning("Failed to reconcile %s: %s", sorted(signals), e)

            if time.monotonic() - last_sweep >= self.sweep_interval:
                try:
                    self._reconcile()
                except Exception as e:  # noqa: BLE001
                    logger.warning("Failed to sweep all agents: %s", e)
                last_sweep = time.monotonic()

        logger.info("Reconciler exiting.")


def main(argv=None):
    """Start the reconciler for the given workflow group; it keeps each agent running its
    desired number of replicas. Returns 1 if the workflow group's folder is missing."""
    signal.signal(signal.SIGTERM, _handle_shutdown)
    signal.signal(signal.SIGINT, _handle_shutdown)

    parser = argparse.ArgumentParser(description="CanyonOS reconciliation loop.")
    parser.add_argument(
        "-w", "--workspace", required=True, help="Path to the workflow group's folder."
    )
    args = parser.parse_args(argv)

    if not os.path.isdir(args.workspace):
        logger.critical("Workflow group folder not found at %s", args.workspace)
        return 1

    Reconciler(args.workspace).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
