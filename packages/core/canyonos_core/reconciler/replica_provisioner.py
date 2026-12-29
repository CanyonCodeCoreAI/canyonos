# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Launch, drain and remove agent replicas on the machines the machine provisioner keeps
up. Touches only replica records, routing and containers."""

import contextlib
import fcntl
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial

from canyonos_core.controller.controller_context import (
    _is_local_host,
    list_replicas,
)
from canyonos_core.controller.orchestrator import runtime
from canyonos_core.controller.utils import replica_identity
from canyonos_core.controller.utils.container_log import dump_container_log
from canyonos_core.controller.utils.container_names import (
    CONTAINER_PORT,
    ForeignContainerError,
    container_name,
    image_name,
)
from canyonos_core.reconciler import placement, state
from canyonos_core.reconciler.parallel import run_in_parallel
from canyonos_core.reconciler.providers.shared_utils.image_transfer import (
    transfer_image,
)
from canyonos_core.reconciler.replicas import DRAIN_TIMEOUT_SECONDS
from canyonos_core.reconciler.routing import publish_routing_snapshot
from canyonos_core.scaling import contract
from canyonos_shared.config_defaults import DEFAULT_CPU, DEFAULT_MEMORY_MB
from canyonos_shared.port_utils import (
    PORTS_LOCK_FILE,
    claim_ports,
    claimed_ports,
    is_port_free,
)
from canyonos_shared.redis_keys import (
    agent_replicas_key,
    controller_draining_key,
    controller_metrics_key,
    controller_status_key,
    replica_hourly_cost_key,
    replica_record_key,
)

PORT_CLAIM_LOCK_SECONDS = 10
# How long a removed replica's hourly cost stays, for pricing the spans of calls it ran.
REPLICA_COST_TTL_SECONDS = 24 * 3600
logger = logging.getLogger(__name__)


@contextlib.contextmanager
def _ports_lock():
    """Hold this machine's port lock, the one the CLI picks its ports under."""
    path = os.path.expanduser(PORTS_LOCK_FILE)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


class ReplicaProvisioner(object):
    """Makes the running replicas match the specs it is handed."""

    def __init__(self, controller):
        self.controller = controller
        self._agent_specs = None

    @property
    def redis(self):
        """The Global Controller's Redis client."""
        return self.controller.redis

    def ensure_replicas(self, agent_specs, machines, only=None):
        """Start missing replicas of the agents in only (all when None) on the least loaded
        of these machines, and republish routing for every agent. A replica placed on a
        machine still starting waits for it, and launches on a pass once it is up."""
        self._agent_specs = agent_specs
        records = []
        existing = []
        wanted = []

        for agent_spec in self._agent_specs:
            agent_name = agent_spec["name"]
            if only is not None and agent_name not in only:
                continue
            counted = 0
            for key in self.redis.scan_keys(replica_record_key(f"{agent_name}-*")):
                replica = self.redis.hgetall(key)
                # The pattern also matches an agent whose name goes on after a "-".
                if replica.get("agent_name") != agent_name:
                    continue
                # On its way out, so a new replica starts in its place right away.
                if "draining_at" in replica:
                    continue
                # An unfinished launch whose removal failed; remove_unfinished retries it.
                if not replica.get("address"):
                    counted += 1
                    continue
                replica_id = replica["replica_id"]
                if runtime().is_running(self.controller, replica):
                    existing.append((agent_name, replica_id, replica))
                    counted += 1
                    continue
                logger.warning(
                    "Replacing %s: its container %s is not running",
                    replica_id,
                    replica["container_name"],
                )
                dump_container_log(
                    replica,
                    "not running",
                    partial(runtime().log_tail, self.controller.run_cmd),
                )
                try:
                    runtime().remove_container(self.controller, replica)
                except Exception as e:
                    # A machine that cannot be reached holds its place until stop, not every launch.
                    logger.warning("Could not remove %s: %s", replica_id, e)
                    counted += 1
                    continue
                self._delete_controller_keys(replica)
                self._delete_replica_record(replica_id, replica)
            wanted += [agent_spec] * (int(agent_spec.get("replicas", 1)) - counted)

        used = {}
        for key in self.redis.scan_keys(replica_record_key("*")):
            record = self.redis.hgetall(key)
            if record.get("machine"):
                cpu, memory, count = used.get(record["machine"], (0.0, 0, 0))
                used[record["machine"]] = (
                    cpu + float(record["cpu"]),
                    memory + int(record["memory"]),
                    count + 1,
                )
        for machine in machines:
            cpu, memory, count = used.get(machine["launch_id"], (0.0, 0, 0))
            machine["used"] = {"cpu": cpu, "memory": memory, "replicas": count}
            machine["replicas"] = []

        for agent_spec in wanted:
            resources = agent_spec.get("resources") or {}
            replica_uid = replica_identity.new_uid()
            new_replica = {
                "agent_spec": agent_spec,
                "replica_id": replica_identity.replica_id(
                    agent_spec["name"], replica_uid
                ),
                "replica_uid": replica_uid,
                "cpu": float(resources.get("cpu") or DEFAULT_CPU),
                "memory": int(resources.get("memory") or DEFAULT_MEMORY_MB),
            }
            # Skipped, not launched over a live replica; the next pass draws a new ID.
            if self.redis.hgetall(replica_record_key(new_replica["replica_id"])):
                logger.error(
                    "Very Unlucky, 8 hex char collision on %s, try again!",
                    new_replica["replica_id"],
                )
                continue
            machine = placement.place(machines, agent_spec["provider"], new_replica)
            if machine is None:
                logger.warning("No machine for %s", new_replica["replica_id"])
                continue
            # Its place still counts, so the rest spread over the whole pool as it boots.
            if not machine["up"]:
                continue
            self.redis.hset_multiple(
                replica_record_key(new_replica["replica_id"]),
                {
                    "agent_name": agent_spec["name"],
                    "provider": agent_spec["provider"],
                    "replica_id": new_replica["replica_id"],
                    "replica_uid": new_replica["replica_uid"],
                    "machine": machine["launch_id"],
                    "cpu": str(new_replica["cpu"]),
                    "memory": str(new_replica["memory"]),
                    "code_version": agent_spec["code_version"],
                },
            )

        provisioned = []
        failures = []
        # Each image goes to each machine once; the replicas that need it wait for it.
        sent = {}
        launches = {}
        with ThreadPoolExecutor() as sender:
            for machine in machines:
                if not machine["up"]:
                    continue
                host = machine["record"]["private_host"]
                for new_replica in machine["replicas"]:
                    image = image_name(new_replica["agent_spec"]["name"])
                    if (host, image) not in sent and not _is_local_host(host):
                        sent[host, image] = sender.submit(
                            transfer_image,
                            self.controller,
                            image,
                            host,
                            machine["record"].get("user"),
                        )
                    # A replica pays for its CPU share of the machine.
                    share = (
                        new_replica["cpu"] / machine["capacity"]["cpu"]
                        if machine["capacity"]
                        else 1
                    )
                    launches[new_replica["replica_id"]] = partial(
                        self._launch_replica,
                        machine["record"],
                        new_replica,
                        machine["hourly_cost"] * share,
                        sent.get((host, image)),
                    )
            for replica_id, replica, error in run_in_parallel(launches):
                if error:
                    logger.warning("Failed to provision %s: %r", replica_id, error)
                    self.redis.hset(
                        state.LAUNCH_ERRORS_KEY,
                        replica_id.rsplit("-", 1)[0],
                        str(error),
                    )
                    failures.append(error)
                    continue
                self.redis.hdel(state.LAUNCH_ERRORS_KEY, replica["agent_name"])
                provisioned.append((replica["agent_name"], replica_id, replica))

        for agent_name, replica_id, replica in existing + provisioned:
            self._add_replica_to_agent(agent_name, replica_id)
            records.append(replica)

        self.controller.remove_unused_redis_clients(list_replicas(self.redis))
        publish_routing_snapshot(
            self._agent_specs, self.redis, self.controller.machine_redis
        )
        if failures:
            # All launches have ended, so this removes failed ones, not ones in progress.
            try:
                self.remove_unfinished()
            except Exception as e:  # noqa: BLE001
                logger.warning("Failed to remove unfinished launches: %s", e)
            raise failures[0]
        return records

    def _launch_replica(self, machine, new_replica, hourly_cost, image_sent):
        """Launch one replica's container on its machine, once the image being sent there
        has arrived, and save its record. A failed launch leaves its record unfinished, for
        remove_unfinished to remove."""
        if image_sent:
            image_sent.result()
        agent_name = new_replica["agent_spec"]["name"]
        replica_id = new_replica["replica_id"]
        key = replica_record_key(replica_id)
        replica_runtime = runtime()
        if replica_runtime.publishes_port(machine):
            host_port, *gateway_ports = self._claim_host_ports(
                machine["private_host"],
                key,
                replica_runtime.CLAIMED_PORT_FIELDS,
                replica_runtime.FIRST_CLAIMED_PORT,
            )
        else:
            host_port, gateway_ports = CONTAINER_PORT, []
        # Saved before the container exists, so a failed launch can still remove it.
        saved = {
            "private_host": machine["private_host"],
            "container_name": container_name(replica_id),
            "user": machine.get("user"),
        }
        self.redis.hset_multiple(
            key, {field: value for field, value in saved.items() if value}
        )

        try:
            replica = replica_runtime.launch(
                self.controller,
                machine,
                new_replica["agent_spec"],
                host_port,
                replica_id,
                new_replica["replica_uid"],
                *gateway_ports,
            )
        except ForeignContainerError:
            # Another group's container; remove_unfinished would delete it as ours.
            self._delete_replica_record(replica_id, {"agent_name": agent_name})
            raise
        self._write_replica(replica, hourly_cost)
        return replica

    def _write_replica(self, replica, hourly_cost):
        """Save a new replica's record to Redis, plus the key that prices its compute."""
        replica_id = replica["replica_id"]
        mapping = {
            "agent_name": replica["agent_name"],
            "provider": replica["provider"],
            "replica_id": replica_id,
            "replica_uid": replica["replica_uid"],
            "private_host": replica["private_host"],
            "public_host": replica["public_host"],
            "host_port": str(replica["host_port"]),
            "container_port": str(replica["container_port"]),
            "published_address": replica["published_address"],
            "address": replica["address"],
            "redis_host": replica["redis_host"],
            "redis_port": str(replica["redis_port"]),
            "container_name": replica["container_name"],
            # Lets the reconciler tell a starting replica from one that stopped answering.
            "created_at": str(time.time()),
        }
        if replica.get("user"):
            mapping["user"] = str(replica["user"])

        self.controller.machine_redis_for_replica(replica).set(
            replica_hourly_cost_key(replica_id), hourly_cost
        )
        # Last: address marks the launch finished, so a failed write above leaves it unfinished.
        self.redis.hset_multiple(replica_record_key(replica_id), mapping)

    def _add_replica_to_agent(self, agent_name, replica_id):
        self.redis.sadd(agent_replicas_key(agent_name), replica_id)

    def remove_replica(self, replica_id, drain=True):
        """Remove a replica's container and record, republish routing, return True.
        With drain, first stop its new requests and return False until it reports
        idle or DRAIN_TIMEOUT_SECONDS pass. Its machine is kept."""
        key = replica_record_key(replica_id)
        replica = self.redis.hgetall(key)
        if not replica:
            return True
        if drain and not self._drain(key, replica):
            return False

        runtime().remove_container(self.controller, replica)
        # After the container is gone, so it cannot write them again.
        self._delete_controller_keys(replica)
        self._delete_replica_record(replica_id, replica)
        self.controller.remove_unused_redis_clients(list_replicas(self.redis))
        self._publish_routing()
        return True

    def mark_draining_itself(self, replica):
        """Record, in Redis and on `replica`, that a replica drains on its own, as on
        SIGTERM (`docker stop`), and republish the routing table without it. Like a
        drain started here, its `draining_at` leaves it out of routing and of its
        agent's count, so a replacement starts; `draining_itself` says it exits on its
        own once its drain ends, so it is removed only then."""
        marks = {"draining_at": str(time.time()), "draining_itself": "1"}
        self.redis.hset_multiple(replica_record_key(replica["replica_id"]), marks)
        replica.update(marks)
        self._publish_routing()

    def _publish_routing(self):
        publish_routing_snapshot(
            self.controller.agent_specs
            if self._agent_specs is None
            else self._agent_specs,
            self.redis,
            self.controller.machine_redis,
        )

    def _drain(self, key, replica):
        """Mark the replica draining and tell it when it will be removed; True once it
        reports idle or DRAIN_TIMEOUT_SECONDS have passed."""
        draining_at = replica.get("draining_at")
        if draining_at is None:
            draining_at = str(time.time())
            self.redis.hset(key, "draining_at", draining_at)
        # The removal time, written every pass so a failed write is retried.
        self.controller.machine_redis_for_replica(replica).set(
            controller_draining_key(replica["address"]),
            str(float(draining_at) + DRAIN_TIMEOUT_SECONDS),
        )
        return (
            self._is_idle(replica)
            or time.time() - float(draining_at) >= DRAIN_TIMEOUT_SECONDS
        )

    def _is_idle(self, replica):
        """Whether the replica has seen its drain flag and has nothing queued, running,
        still bound to it, or still to send on."""
        metrics = self.controller.machine_redis_for_replica(replica).hgetall(
            controller_metrics_key(replica["address"])
        )
        return (
            metrics.get("canyonos.agent.draining") == "1"
            and metrics.get("canyonos.agent.queue.length") == "0"
            and metrics.get("open_requests") == "0"
            and metrics.get("pending_requests") == "0"
            # Served counts calls started here, completed those finished: equal means none running.
            and metrics.get("canyonos.agent.requests")
            == metrics.get("canyonos.agent.requests.completed")
        )

    def _delete_controller_keys(self, replica):
        """Delete the status, metrics and drain flag the removed replica wrote about
        itself, and let its hourly cost expire in a day; best effort."""
        address = replica["address"]
        try:
            machine_redis = (
                self.controller.machine_redis.get(replica.get("private_host"))
                or self.redis
            )
            machine_redis.delete(
                controller_status_key(address),
                controller_metrics_key(address),
                controller_draining_key(address),
            )
            machine_redis.expire(
                replica_hourly_cost_key(replica["replica_id"]), REPLICA_COST_TTL_SECONDS
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "Could not clear the keys of %s: %s", replica.get("container_name"), e
            )

    def _delete_replica_record(self, replica_id, replica):
        self.redis.delete(
            replica_record_key(replica_id), contract.replica_key(replica_id)
        )
        self.redis.srem(agent_replicas_key(replica["agent_name"]), replica_id)

    def remove_unfinished(self):
        """Remove every launch that never finished: its container, if it started one, then
        its record; its machine is kept until stop. A record whose removal fails is kept for
        the next call, and the failure is saved as its agent's launch error. Call only while
        nothing is launching, since a launch in progress looks the same."""
        for key in self.redis.scan_keys(replica_record_key("*")):
            record = self.redis.hgetall(key)
            if not record or record.get("address"):
                continue
            try:
                runtime().remove_container(self.controller, record)
            except Exception as e:
                replica_id = key.removeprefix(replica_record_key(""))
                agent_name = replica_id.rsplit("-", 1)[0]
                error = (
                    f"the unfinished launch {replica_id} could not be removed, so no "
                    f"replica replaces it until it is: {e}"
                )
                # Retried every pass, so log only a new error.
                if self.redis.hget(state.LAUNCH_ERRORS_KEY, agent_name) != error:
                    logger.warning(
                        "Could not remove the unfinished launch %s: %s", key, e
                    )
                    self.redis.hset(state.LAUNCH_ERRORS_KEY, agent_name, error)
                continue
            self.redis.delete(key)
            logger.info(
                "Removed %s: its launch never finished, or a version without "
                "address saved it",
                key,
            )

    def forget_replicas_on(self, launch_ids):
        """Drop the records of every replica on these dead machines and republish routing
        without them at once, so no caller keeps sending to them. Returns the ids of the
        replicas dropped."""
        removed = []
        for key in self.redis.scan_keys(replica_record_key("*")):
            replica = self.redis.hgetall(key)
            if replica.get("machine") in launch_ids:
                replica_id = key.removeprefix(replica_record_key(""))
                self._delete_replica_record(replica_id, replica)
                removed.append(replica_id)
        self.controller.remove_unused_redis_clients(list_replicas(self.redis))
        publish_routing_snapshot(
            self.controller.agent_specs
            if self._agent_specs is None
            else self._agent_specs,
            self.redis,
            self.controller.machine_redis,
        )
        return removed

    def _claim_host_ports(self, host, key, fields, first_port):
        """Claim the lowest free port from `first_port` on a machine for each of one
        replica's `fields`, record the claims in Redis under those fields, and return the
        ports in their order."""
        # Held across scan and write so two reconcilers can't claim the same port.
        with self.redis.lock(f"port_claim_lock:{host}", PORT_CLAIM_LOCK_SECONDS):
            # Raw scan: port claims from this pass must count as used too.
            records = (
                self.redis.hgetall(record_key)
                for record_key in self.redis.scan_keys(replica_record_key("*"))
            )
            used = {
                int(replica[field])
                for replica in records
                if replica.get("private_host") == host
                for field in fields
                if replica.get(field)
            }
            port = first_port
            ports = []
            # Other workflow groups' processes on this machine hold or claim ports too.
            local = _is_local_host(host)
            with _ports_lock() if local else contextlib.nullcontext():
                if local:
                    used |= claimed_ports().keys()
                for _ in fields:
                    while port in used or (local and not is_port_free(port)):
                        port += 1
                    used.add(port)
                    ports.append(port)
                if local:
                    claim_ports(ports)

            self.redis.hset_multiple(
                key,
                {"private_host": host, **dict(zip(fields, map(str, ports)))},
            )
        return ports
