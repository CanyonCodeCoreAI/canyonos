# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Start, list, check and terminate the workflow group's pool of machines. The steps here
are common to every provider; the commands specific to one provider live in providers/.
Touches only machine records, providers and each machine's Redis and metrics collector;
the replicas on the machines are the replica provisioner's."""

import logging
import threading
import time
import uuid
from collections.abc import Iterator
from functools import partial

from canyonos_core.controller.controller_context import _is_local_host
from canyonos_core.controller.utils.container_names import COLLECTOR_IMAGE
from canyonos_core.controller.orchestrator import runtime
from canyonos_core.reconciler import providers, replicas, state
from canyonos_core.reconciler.parallel import run_in_parallel
from canyonos_shared.redis_keys import machine_record_key, replica_record_key
from canyonos_shared.redis_address import DEFAULT_REDIS_PORT

logger = logging.getLogger(__name__)

# How long replicas wait for a starting machine; a start usually takes 1 to 2 minutes.
START_WAIT_SECONDS = 180


def _machine_type(provider_name, machine):
    """The machine type of a machine spec or record, under the key its provider's section
    gives it, whether a pool's or a machine per replica's. A provider without machine
    types uses its own name."""
    schema = providers.schema(provider_name)
    return machine.get(
        schema.MACHINE_TYPES or schema.MACHINE_PER_REPLICA, provider_name
    )


class MachineProvisioner(object):
    """Keeps the pool of machines the config declares running, from deploy to stop."""

    def __init__(self, controller):
        self.controller = controller
        # Launch ids of the machines whose start is still running in the background.
        self._starting = set()

    @property
    def redis(self):
        """The Global Controller's Redis client."""
        return self.controller.redis

    def _declared(
        self, agent_specs
    ) -> Iterator[tuple[str, providers.ReconcilerProvider, dict, int, list]]:
        """Yield (provider name, provider, machine spec, count, started records) per
        declared machine spec. A machine-per-replica provider declares one per replica
        of each agent, with its `agent_name`."""
        records = [
            self.redis.hgetall(key)
            for key in self.redis.scan_keys(machine_record_key("*"))
        ]
        for provider_name in dict.fromkeys(
            agent_spec["provider"] for agent_spec in agent_specs
        ):
            schema = providers.SCHEMAS[provider_name]
            section = self.controller.config.get(schema.SECTION) or {}
            shared = {
                key: section[key] for key in schema.MACHINE_KEYS if key in section
            }
            if schema.MACHINE_PER_REPLICA:
                by_agent = section[schema.MACHINE_PER_REPLICA]
                kinds = [
                    (
                        {
                            **shared,
                            schema.MACHINE_PER_REPLICA: str(
                                by_agent[agent_spec["name"]]
                            ),
                            "agent_name": agent_spec["name"],
                        },
                        int(agent_spec.get("replicas", 1)),
                    )
                    for agent_spec in agent_specs
                    if agent_spec["provider"] == provider_name
                ]
            elif schema.MACHINE_TYPES:
                kinds = [
                    ({**shared, schema.MACHINE_TYPES: machine_type}, count)
                    for machine_type, count in section[schema.MACHINE_TYPES].items()
                ]
            else:
                # A provider without machine types has one machine: this one.
                kinds = [(shared, 1)]
            for machine_spec, count in kinds:
                started = [
                    record
                    for record in records
                    if record.get("provider") == provider_name
                    and all(record.get(k) == v for k, v in machine_spec.items())
                ]
                yield (
                    provider_name,
                    providers.get(provider_name),
                    machine_spec,
                    count,
                    started,
                )

    def start_missing(self, agent_specs):
        """Start each declared machine that has no record yet, in the background. Its
        record is saved before it starts and counts toward the declared number until
        it is terminated."""
        missing = []
        for provider_name, provider, machine_spec, count, started in self._declared(
            agent_specs
        ):
            if count > len(started):
                capacity = provider.machine_capacity(machine_spec)
                fields = {
                    "provider": provider_name,
                    "hourly_cost": str(provider.hourly_cost(machine_spec)),
                    **machine_spec,
                    **{k: str(v) for k, v in (capacity or {}).items()},
                }
                machine_type = _machine_type(provider_name, machine_spec)
                missing += [(provider, machine_spec, fields, machine_type)] * (
                    count - len(started)
                )

        # Saved only after every type is sized and priced, so a failed lookup starts nothing.
        for provider, machine_spec, fields, machine_type in missing:
            launch_id = uuid.uuid4().hex
            self.redis.hset_multiple(
                machine_record_key(launch_id),
                {**fields, "launch_id": launch_id, "launched_at": str(time.time())},
            )
            self._starting.add(launch_id)
            threading.Thread(
                target=self._start_machine,
                args=(provider, machine_spec, launch_id, machine_type),
                name=f"start-machine-{launch_id}",
                daemon=True,
            ).start()

    def _start_machine(
        self,
        provider: providers.ReconcilerProvider,
        machine_spec,
        launch_id,
        machine_type,
    ):
        """Start one machine and its Redis and metrics collector, saving what the
        provider returns to its record. A failed start's error is kept by machine type
        until all of that type are up; find_dead replaces one left without a host."""
        key = machine_record_key(launch_id)
        try:
            machine = provider.start_machine(machine_spec, launch_id)
            self.redis.hset_multiple(
                key, {field: str(value) for field, value in machine.items() if value}
            )
            machine.update(provider.wait_for_machine(machine))
            # Before private_host is saved, so a machine whose Redis never starts is replaced.
            replicas.start_redis(
                self.controller, machine["private_host"], machine.get("user")
            )
            self._start_metrics_collector(machine_spec, machine)
            self.redis.hset_multiple(
                key, {field: str(value) for field, value in machine.items() if value}
            )
            records = [
                self.redis.hgetall(record_key)
                for record_key in self.redis.scan_keys(machine_record_key("*"))
            ]
            # Only once every machine of this type is up, so another one's error stays.
            if all(
                record.get("private_host")
                for record in records
                if _machine_type(record["provider"], record) == machine_type
            ):
                self.redis.hdel(state.MACHINE_ERRORS_KEY, machine_type)
        except Exception as e:  # noqa: BLE001
            logger.warning("Failed to start machine %s: %r", launch_id, e)
            self.redis.hset(state.MACHINE_ERRORS_KEY, machine_type, str(e))
        finally:
            self._starting.discard(launch_id)

    def any_starting(self):
        """True while a machine this process started has yet to come up or fail."""
        return bool(self._starting)

    def machines_for_replicas(self):
        """The machines replicas can be placed on: those up, and those started less
        than START_WAIT_SECONDS ago, whose replicas wait for them. A None capacity
        means no limit."""
        # Copied first, so a start ending while the records are read isn't taken as failed.
        starting = set(self._starting)
        machines = []
        for key in self.redis.scan_keys(machine_record_key("*")):
            record = self.redis.hgetall(key)
            up = bool(record.get("private_host"))
            # One that never came up waits for find_dead to replace it.
            if not up and (
                record["launch_id"] not in starting
                or time.time() - float(record["launched_at"]) > START_WAIT_SECONDS
            ):
                continue
            machines.append(
                {
                    "launch_id": record["launch_id"],
                    "provider": record["provider"],
                    "record": record,
                    "hourly_cost": float(record["hourly_cost"]),
                    "capacity": (
                        {"cpu": float(record["cpu"]), "memory": int(record["memory"])}
                        if "cpu" in record
                        else None
                    ),
                    "up": up,
                }
            )
        return machines

    def _start_metrics_collector(self, machine_spec, machine):
        """Start the machine's metrics collector from the official release image; this
        machine's collector is the Global Controller's."""
        host = machine["private_host"]
        if _is_local_host(host):
            return
        if not COLLECTOR_IMAGE:
            logger.warning(
                "CANYONOS_COLLECTOR_IMAGE is unset, so machine %s gets no metrics "
                "collector; its machine metrics will be missing.",
                host,
            )
            return
        # Only a machine started for a GPU agent; a pool machine may have no GPU runtime.
        agent_name = machine_spec.get("agent_name")
        wants_gpu = any(
            agent_spec.get("resources", {}).get("gpu")
            for agent_spec in self.controller.agent_specs
            if agent_spec.get("name") == agent_name
        )
        replicas.start_metrics_collector(
            self.controller,
            host,
            machine.get("user"),
            COLLECTOR_IMAGE,
            self.controller.redis_ports.get(host, DEFAULT_REDIS_PORT),
            wants_gpu,
        )

    def find_surplus(self, agent_specs):
        """Launch ids of machines the config no longer declares or past their type's
        count, dropping first those never up, then those without replicas, then the
        newest. Empty until every kept machine is up."""
        occupied = {
            self.redis.hget(key, "machine")
            for key in self.redis.scan_keys(replica_record_key("*"))
        }
        kept = set()
        for *_, count, started in self._declared(agent_specs):
            started.sort(
                key=lambda record: (
                    not record.get("private_host"),
                    record["launch_id"] not in occupied,
                    float(record["launched_at"]),
                )
            )
            if not all(record.get("private_host") for record in started[:count]):
                return []
            kept.update(record["launch_id"] for record in started[:count])
        surplus = []
        for key in self.redis.scan_keys(machine_record_key("*")):
            launch_id = key.removeprefix(machine_record_key(""))
            if launch_id not in kept:
                logger.info("Machine %s is no longer in the config; draining it", key)
                surplus.append(launch_id)
        return surplus

    def find_dead(self):
        """The launch ids of the machines that never came up, and of the running ones their
        provider says are gone. The running ones are all checked at once; one whose check
        fails counts as alive until the next call. One still starting is neither."""
        # Copied first, so a start ending while the records are read isn't taken as failed.
        starting = set(self._starting)
        dead = []
        checks = {}
        for key in self.redis.scan_keys(machine_record_key("*")):
            machine = self.redis.hgetall(key)
            if machine["launch_id"] in starting:
                continue
            if not machine.get("private_host"):
                logger.warning("Machine %s never came up; replacing it", key)
                dead.append(machine["launch_id"])
            else:
                checks[machine["launch_id"], machine["private_host"]] = partial(
                    providers.get(machine["provider"]).machine_alive, machine
                )

        for (launch_id, host), alive, error in run_in_parallel(checks):
            if error:
                logger.warning("Could not check machine %s: %s", host, error)
            elif not alive:
                logger.warning(
                    "Machine %s is gone; relaunching its replicas elsewhere", host
                )
                dead.append(launch_id)
        return dead

    def restart_dead_redis(self):
        """Start Redis again on every other machine that is up and no longer runs it.
        Used by each full reconcile pass."""
        restarts = {
            machine["record"]["private_host"]: partial(
                replicas.start_redis,
                self.controller,
                machine["record"]["private_host"],
                machine["record"].get("user"),
            )
            for machine in self.machines_for_replicas()
            if machine["up"]
        }
        for host, _, error in run_in_parallel(restarts):
            if error:
                logger.warning("Could not restart Redis on %s: %s", host, error)

    def restart_dead_collectors(self):
        """Start the metrics collector again on every machine that is up and no longer
        runs one. Used by each full reconcile pass."""
        run_in_parallel(
            {
                # The record holds the machine spec it was started from.
                machine["record"]["private_host"]: partial(
                    self._start_metrics_collector, machine["record"], machine["record"]
                )
                for machine in self.machines_for_replicas()
                if machine["up"]
            }
        )
        # The Global Controller starts its own machine's collector only once, at startup.
        if runtime().RUNS_COLLECTOR_CONTAINER:
            replicas.start_local_metrics_collector(self.controller)

    def terminate(self, launch_ids=None, keep=()):
        """Terminate these machines, or at a stop every machine when launch_ids is None,
        except the ones in keep, and delete their records. A machine whose termination
        fails, or whose start is still running, keeps its record for the next call. At a
        stop, the last machine goes after the others and is terminated as the last."""
        # Its start would write the record back after the delete.
        starting = set(self._starting)
        machines = {}
        for key in self.redis.scan_keys(machine_record_key("*")):
            machine = self.redis.hgetall(key)
            launch_id = machine.get("launch_id")
            if (
                launch_id in keep
                or launch_id in starting
                or (launch_ids is not None and launch_id not in launch_ids)
            ):
                continue
            machines[key] = machine

        if launch_ids is not None or not machines:
            self._terminate_at_once(machines)
            return
        key, machine = machines.popitem()
        self._terminate_at_once(machines)
        self._terminate_at_once(
            {key: machine},
            last=set(self.redis.scan_keys(machine_record_key("*"))) == {key},
        )

    def _terminate_at_once(self, machines, last=False):
        """Terminate the machines, given by their records' keys, all at once, and delete
        the records of those that went."""
        jobs = {
            key: partial(
                providers.get(machine["provider"]).terminate_machine, machine, last
            )
            for key, machine in machines.items()
        }
        for key, _, error in run_in_parallel(jobs):
            if error:
                logger.warning("Could not terminate machine %s: %s", key, error)
                continue
            self.redis.delete(key)
