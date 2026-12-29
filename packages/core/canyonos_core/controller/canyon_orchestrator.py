# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The orchestrators on Docker and EC2, and on venv (see controller/orchestrator.py for
what an orchestrator owes the Global Controller)."""

import logging
import os
import sys
import threading
import time

import redis
from redis.exceptions import AuthenticationError

from canyonos_core.controller.controller_context import _redis_connect_host
from canyonos_core.controller.orchestrator import runtime
from canyonos_core.controller.utils import internal_ca, redis_upgrade, redis_users
from canyonos_core.controller.utils.container_names import (
    DOCKER_PROJECT_ENV,
    docker_group,
    docker_group_label_args,
    metrics_container_name,
    redis_container_name,
)
from canyonos_core.controller.utils.redis_client import (
    RedisClient,
    connection_options,
)
from canyonos_core.controller.utils.redis_container import (
    REDIS_IMAGE,
    redis_run_args,
    redis_server_command,
    remove_redis_volume,
)
from canyonos_core.controller.utils.redis_utils import _wait_for_redis
from canyonos_core.deploy_progress import REDIS_READY, REMOVING_STALE
from canyonos_core.endpoint import ADDRESS_KEY, WEBHOOKS_KEY
from canyonos_core.machine_metrics_poller.poller import MachineMetricsPoller
from canyonos_core.reconciler import reconciler, replicas, state
from canyonos_core.reconciler.providers.shared_utils.resource_limits import (
    resource_limit_args,
)
from canyonos_shared.port_utils import is_port_conflict
from canyonos_shared.redis_keys import (
    machine_metrics_key,
    machine_record_key,
    replica_record_key,
)
from canyonos_shared.redis_address import default_redis_port

logger = logging.getLogger(__name__)

# Longer than a pass should take: one EC2 replica launch can wait about 12 minutes.
RECONCILER_STALL_SECONDS = 900

STOP_TIMEOUT_SECONDS = replicas.DRAIN_TIMEOUT_SECONDS + 60

# How a Redis this Global Controller would adopt answers its probe (`_probe_redis`).
REDIS_ANSWERS = "answers"
REDIS_REFUSES_PASSWORD = "refuses the password"
REDIS_SILENT = "silent"


class CanyonOrchestrator:
    """Docker and EC2: the Global Controller starts the replicas' Redis and collectors,
    and its reconciler process keeps each agent at its desired count."""

    # The Global Controller also writes telemetry to the CanyonOS API's database itself.
    telemetry_only_through_collector = False

    def __init__(self, gc):
        self.gc = gc
        self._redis_containers = {}  # host -> container_name
        # Hosts whose Redis this process started, not reused; a failed startup removes these.
        self._launched_redis = set()

    def remove_stale_containers(self):
        """Remove this machine's Redis and metrics containers left stopped by previous runs."""
        logger.info(REMOVING_STALE)
        for container_name in (
            redis_container_name("localhost"),
            metrics_container_name("localhost"),
        ):
            inspect = self.gc.run_cmd(
                ["docker", "inspect", "-f", "{{.State.Running}}", container_name],
                "localhost",
            )
            if inspect.returncode == 0 and inspect.stdout.strip() == "true":
                continue  # already running -- reused, not stale
            self.gc.run_cmd(["docker", "rm", "-f", "-v", container_name], "localhost")

        logger.info("Stale container removal complete.")

    def start_support_services(self):
        """Start what the replicas need before the config is published: one Redis per
        machine, then one machine-metrics collector per machine."""
        self._launch_redis_containers()
        self.gc.launch_metrics_collectors()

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
        if self.gc.seconds_since_reconciler_reported() > RECONCILER_STALL_SECONDS:
            logger.warning(
                "The reconciler has not started a pass in %ds; restarting it.",
                RECONCILER_STALL_SECONDS,
            )
            supervisor.restart("reconciler")
            self.gc.note_reconciler_started()

    def undo_support_services(self):
        """Undo `start_support_services` after initialization failed: remove the Redis it
        started, keeping its data, and leave one it reused, with the last run's data."""
        self.gc.stop_metrics_collectors()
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
        self.gc.request_reconcile(agent_name)
        return desired

    def apply_configured_replicas(self, counts):
        """Reset each agent in `counts`, {agent: count}, to its configured replica count."""
        for agent_name, count in counts.items():
            self.gc.set_replicas(agent_name, count)

    def forget_removed_agents(self, removed):
        """After a config reload: forget removed agents and converge everything."""
        for name in removed:
            self.gc.redis.delete(state.desired_key(name))
        self.gc.request_reconcile(state.WAKE_ALL)

    def can_reach(self, url):
        """Whether this process can reach `url`, an address the config names: on Docker
        and EC2, any."""
        return True

    def poll_machine_metrics(self):
        """Persist each machine's collector sample for telemetry."""
        self.gc.poll_machine_metrics()

    def machine_redis_for_replica(self, replica):
        """The Redis a replica reports its status and metrics to: its machine's."""
        return self.gc.machine_redis_for_replica(replica)

    def replica_log_tail(self, replica, lines):
        """The last lines of the replica container's output, read on its machine."""
        return runtime().log_tail(self.gc.run_cmd, replica, lines)

    def remove_all_replicas(self):
        """At teardown, have the reconciler remove every replica and then terminate every
        machine, then forget the endpoint's address. True once none are left."""
        state.set_stopping(self.gc.redis)
        state.request_reconcile(self.gc.redis)
        deadline = time.monotonic() + STOP_TIMEOUT_SECONDS

        while True:
            try:
                # Unfinished launches too; machines go only once every replica has.
                remaining = self.gc.redis.scan_keys(
                    replica_record_key("*")
                ) + self.gc.redis.scan_keys(machine_record_key("*"))
            except Exception as e:
                logger.warning("Failed to read records while stopping: %s", e)
                return False
            if not remaining:
                self.gc.redis.delete(ADDRESS_KEY, WEBHOOKS_KEY)
                logger.info("All agent replicas and machines removed.")
                return True
            if time.monotonic() >= deadline:
                logger.warning(
                    "Records still in Redis after %ds: %s; the next startup's "
                    "reconcile removes whichever replicas are unhealthy or unfinished, "
                    "and the next stop terminates the machines.",
                    STOP_TIMEOUT_SECONDS,
                    ", ".join(sorted(remaining)),
                )
                return False
            time.sleep(0.2)
            state.set_stopping(self.gc.redis)

    def stop_support_services(self, clean):
        """After the supervised processes stopped: clear the teardown flag and remove
        the collectors, and Redis too when `clean` (every replica is gone and nothing
        failed). Returns what it could not remove."""
        failures = []
        # Only now, or the running reconciler would refill every replica just removed.
        try:
            state.clear_stopping(self.gc.redis)
        except Exception as e:
            failures.append(f"stopping flag: {e}")
        self.gc.stop_metrics_collectors()
        # Replica records live in Redis; removing it with replicas left would orphan them.
        if clean and not failures:
            failures += self._stop_redis()
        else:
            failures.append("redis: kept for the next startup to reconcile")
        return failures

    def _stop_redis(self, launched_only=False):
        """Stop and remove the Redis containers this process started or reused, and their
        data; returns what it could not remove. With `launched_only`, for a startup that
        failed: only those it started, and their data volumes stay."""
        failures = []
        for host, container_name in list(self._redis_containers.items()):
            if launched_only and host not in self._launched_redis:
                continue
            errors = []
            # -v: the image's VOLUME /data leaves an anonymous volume no Redis reuses.
            for action, flags in (("stop", []), ("rm", ["-v"])):
                try:
                    result = self.gc.run_cmd(
                        ["docker", action, *flags, container_name], host
                    )
                    if (
                        result.returncode != 0
                        and "no such container" not in (result.stderr or "").lower()
                    ):
                        errors.append(
                            f"docker {action} exited with code {result.returncode}: {(result.stderr or '').strip()}"
                        )
                except Exception as e:  # noqa: BLE001
                    errors.append(f"docker {action}: {e}")
            if not errors and not launched_only:
                # Its data goes with it: the next deploy starts from an empty Redis.
                try:
                    failure = remove_redis_volume(
                        host, lambda c, host=host: self.gc.run_cmd(c, host)
                    )
                except Exception as e:
                    failure = f"docker volume rm: {e}"
                if failure:
                    errors.append(failure)
            if errors:
                detail = f"Redis {container_name} on {host}: " + "; ".join(errors)
                failures.append(detail)
                logger.warning("Failed to fully stop %s", detail)
            else:
                self._redis_containers.pop(host, None)
                self._launched_redis.discard(host)
                self.gc.machine_redis.pop(host, None)
                logger.info("Stopped Redis %s on %s", container_name, host)
        return failures

    def _launch_redis_containers(self):
        """Launch this machine's Redis container, reusing one that's already healthy.
        A machine in the pool gets its Redis when the reconciler starts it. A Redis from
        an older CanyonOS is replaced and its keys moved, or put back on failure."""
        old = self._take_down_old_redis()
        try:
            self._launch_redis_container()
        except SystemExit:
            if old:
                self._stop_redis(launched_only=True)
                self._put_back_old_redis(*old[:2])
            raise
        if old:
            self._move_old_redis_keys(*old)

    def _take_down_old_redis(self):
        """When an older CanyonOS started this machine's Redis, read its keys, then stop
        it and keep it under another name until its keys are in the new Redis.
        Returns (container name, kept name, keys), or None for any other Redis."""
        host = "localhost"
        container_name = redis_container_name(host)

        def run(cmd):
            return self.gc.run_cmd(cmd, host)

        if not self._redis_container_running(container_name, host):
            return None
        old = redis_upgrade.old_redis(container_name, run)
        if old is None:
            return None
        workflow_group = os.environ.get(DOCKER_PROJECT_ENV, "<workflow group>")
        cannot_move = (
            f"Redis container {container_name} was started by an older CanyonOS, and "
            "CanyonOS could not move its data to a new Redis: {}. It still runs as "
            f"before. `canyonos stop {workflow_group}` removes it, and its data is "
            "lost."
        )
        logger.warning(
            "Redis container %s was started by an older CanyonOS. Moving its data "
            "to a new Redis.",
            container_name,
        )
        try:
            source = redis_upgrade.client(old, _redis_connect_host(host))
            keys = redis_upgrade.read_keys(source)
        except Exception as e:
            logger.critical(cannot_move.format(e))
            sys.exit(1)
        kept_name = f"{container_name}-before-upgrade"
        # Stopped, it frees its name and port for the new Redis and writes nothing more.
        for cmd in (
            ["docker", "stop", "-t", "60", container_name],
            ["docker", "rename", container_name, kept_name],
        ):
            result = run(cmd)
            if result.returncode != 0:
                run(["docker", "start", container_name])
                logger.critical(cannot_move.format(result.stderr.strip()))
                sys.exit(1)
        return container_name, kept_name, keys

    def _put_back_old_redis(self, container_name, kept_name):
        """Start again the Redis _take_down_old_redis stopped, under its own name."""
        for cmd in (
            ["docker", "rename", kept_name, container_name],
            ["docker", "start", container_name],
        ):
            result = self.gc.run_cmd(cmd, "localhost")
            if result.returncode != 0:
                logger.critical(
                    "Could not start again Redis container %s, which an older "
                    "CanyonOS started; its data is in the stopped container %s: %s",
                    container_name,
                    kept_name,
                    result.stderr.strip(),
                )
                return
        logger.critical(
            "Redis container %s was started by an older CanyonOS. It runs again as "
            "before, with its data.",
            container_name,
        )

    def _move_old_redis_keys(self, container_name, kept_name, keys):
        """Write the keys of the old Redis to the new one, then remove the old one. On a
        failure, remove the new Redis and put the old one back."""
        host = "localhost"
        target = redis.Redis(
            host=_redis_connect_host(host),
            port=self.gc.redis_ports[host],
            **connection_options(),
        )
        try:
            redis_upgrade.write_keys(target, keys)
        except Exception as e:
            logger.critical(
                "Could not move the data of Redis container %s, which an older "
                "CanyonOS started, to the new Redis: %s",
                container_name,
                e,
            )
            self._stop_redis()
            self._put_back_old_redis(container_name, kept_name)
            sys.exit(1)
        logger.info(
            "Moved %d keys from the Redis an older CanyonOS started to the new Redis.",
            len(keys),
        )
        # The old collector signs in with the old Redis password.
        self.gc.run_cmd(["docker", "rm", "-f", metrics_container_name(host)], host)
        result = self.gc.run_cmd(["docker", "rm", "-v", kept_name], host)
        if result.returncode != 0:
            logger.warning(
                "Could not remove the old Redis container %s: %s. Remove it with "
                "`docker rm -v %s`.",
                kept_name,
                result.stderr.strip(),
                kept_name,
            )

    def _launch_redis_container(self):
        """Launch this machine's Redis container, reusing one that's already healthy."""
        host = "localhost"
        redis_port = self.gc.config.get("redis", {}).get("port", default_redis_port())
        container_name = redis_container_name(host)
        connect_host = _redis_connect_host(host)
        # Agents on other machines keep each request's budget here.
        private_ip = replicas.private_ip_for_other_machines(self.gc)

        running = self._redis_container_running(container_name, host)
        # Else an unrelated Redis on that port could answer the ping and be adopted.
        if running and not self._redis_container_serves_port(
            container_name, host, redis_port
        ):
            logger.critical(
                "Redis container %s on %s is not serving port %d. Remove it "
                "with `docker rm -f %s`, or change `redis.port` in "
                "workflow_group.yaml.",
                container_name,
                host,
                redis_port,
                container_name,
            )
            sys.exit(1)

        if running:
            answer = self._probe_redis(host, connect_host, redis_port)
            if answer == REDIS_REFUSES_PASSWORD:
                workflow_group = os.environ.get(DOCKER_PROJECT_ENV, "<workflow group>")
                logger.critical(
                    "Redis container %s on %s holds another password than this "
                    "workflow group's. Run `canyonos stop %s` to remove the old Redis, then "
                    "deploy again.",
                    container_name,
                    host,
                    workflow_group,
                )
                sys.exit(1)
            if answer == REDIS_SILENT:
                logger.critical(
                    "Redis container %s on %s is running but not answering on "
                    "port %d. Remove it with `docker rm -f %s` and redeploy.",
                    container_name,
                    host,
                    redis_port,
                    container_name,
                )
                sys.exit(1)
            ports = self.gc.run_cmd(
                ["docker", "port", container_name, f"{redis_port}/tcp"], host
            )
            if private_ip and f"{private_ip}:{redis_port}" not in ports.stdout:
                workflow_group = os.environ.get(DOCKER_PROJECT_ENV, "<workflow group>")
                logger.critical(
                    "Redis container %s on %s is not published on %s, so agents on "
                    "other machines can't reach their requests' budgets. Run "
                    "`canyonos stop %s` to remove the old Redis, then deploy again.",
                    container_name,
                    host,
                    private_ip,
                    workflow_group,
                )
                sys.exit(1)
            logger.info(
                "Reusing existing Redis container %s on %s", container_name, host
            )
        else:
            # Same port inside, for agents reaching it by container name.
            cmd = [
                "docker",
                "run",
                "-d",
                *docker_group_label_args(),
                "--name",
                container_name,
                "--network",
                docker_group(),
                *resource_limit_args(),
                "-p",
                f"127.0.0.1:{redis_port}:{redis_port}",
                *(
                    ["-p", f"{private_ip}:{redis_port}:{redis_port}"]
                    if private_ip
                    else []
                ),
            ]
            try:
                cmd += redis_run_args(host, lambda c: self.gc.run_cmd(c, host))
                with (
                    internal_ca.certificate_env_file_args(
                        [
                            container_name,
                            connect_host,
                            *([private_ip] if private_ip else []),
                        ]
                    ) as certificate_args,
                    redis_users.acl_env_file_args() as user_args,
                ):
                    result = self.gc.run_cmd(
                        [
                            *cmd,
                            *certificate_args,
                            *user_args,
                            REDIS_IMAGE,
                            *redis_server_command(
                                redis_port, tls=internal_ca.available()
                            ),
                        ],
                        host,
                    )
            except FileNotFoundError:
                logger.critical(
                    "Docker is not installed or not in PATH. Cannot launch Redis."
                )
                self._stop_redis()
                sys.exit(1)
            except Exception as e:
                logger.critical("Failed to launch Redis on %s: %s", host, e)
                self._stop_redis()
                sys.exit(1)

            if result.returncode != 0:
                if is_port_conflict(result.stderr):
                    self.gc.run_cmd(["docker", "rm", "-f", "-v", container_name], host)
                    if "port" in (self.gc.config.get("redis") or {}):
                        advice = (
                            "Free it, or change `redis.port` in workflow_group.yaml "
                            "or delete it so CanyonOS picks a free port."
                        )
                    else:
                        # The CLI picked a free port; something else took it since.
                        advice = "Deploy again, and CanyonOS picks another."
                    logger.critical(
                        "Redis port %d on %s is already in use. %s",
                        redis_port,
                        host,
                        advice,
                    )
                else:
                    logger.critical(
                        "Failed to launch Redis on %s: %s",
                        host,
                        result.stderr.strip(),
                    )
                self._stop_redis()
                sys.exit(1)

            logger.info(
                "Launched Redis container %s on %s:%d",
                container_name,
                host,
                redis_port,
            )
            self._launched_redis.add(host)
        self._adopt_local_redis(container_name, redis_port)

    def _redis_container_running(self, container_name, host):
        """Whether a Redis container by this name exists and is running."""
        inspect = self.gc.run_cmd(
            ["docker", "inspect", "-f", "{{.State.Running}}", container_name],
            host,
        )
        return inspect.returncode == 0 and inspect.stdout.strip() == "true"

    def _redis_container_serves_port(self, container_name, host, redis_port):
        """Whether the Redis container is serving this port."""
        result = self.gc.run_cmd(
            ["docker", "port", container_name, f"{redis_port}/tcp"], host
        )
        return result.returncode == 0

    def _probe_redis(self, host, connect_host, redis_port):
        """How a Redis already running on this machine answers the workflow group's password
        within 5 seconds: `REDIS_ANSWERS`, `REDIS_REFUSES_PASSWORD`, or `REDIS_SILENT`
        when it never answers."""
        try:
            probe = RedisClient(host=connect_host, port=redis_port)
            _wait_for_redis(probe, host, redis_port, timeout=5, interval=1)
        except TimeoutError as e:
            if isinstance(e.__cause__, AuthenticationError):
                return REDIS_REFUSES_PASSWORD
            return REDIS_SILENT
        return REDIS_ANSWERS

    def _adopt_local_redis(self, container_name, redis_port):
        """Make this machine's Redis, `container_name` on `redis_port`, the Global
        Controller's primary one once it answers; exits the process if it never does.
        Used for the Redis container and, on venv, the Redis process."""
        host = "localhost"
        connect_host = _redis_connect_host(host)
        # Launched or reused, such as by a restarted Global Controller, a stop removes it.
        self._redis_containers[host] = container_name
        self.gc.redis_ports[host] = redis_port

        redis_client = RedisClient(host=connect_host, port=redis_port)
        try:
            _wait_for_redis(redis_client, host, redis_port)
        except TimeoutError as e:
            logger.critical("%s", e)
            sys.exit(1)
        self.gc.machine_redis[host] = redis_client
        self.gc.redis = redis_client

        logger.info(
            REDIS_READY,
            len(self.gc.machine_redis),
            len(self._redis_containers),
        )


class VenvOrchestrator(CanyonOrchestrator):
    """venv: Redis and one replica per workflow run as processes on this machine, the
    reconciler and the collector as threads here."""

    def remove_stale_containers(self):
        """A dead process is already gone."""

    def start_support_services(self):
        port = self.gc.config.get("redis", {}).get("port", default_redis_port())
        replicas.start_redis_process(port)
        self._adopt_local_redis(redis_container_name("localhost"), port)
        collector = MachineMetricsPoller(
            self.gc.redis,
            machine_metrics_key("localhost"),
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
        reconciler.stop()
        self._reconciler.join()
        return super().stop_support_services(clean)

    def _stop_redis(self, launched_only=False):
        replicas.stop_process(redis_container_name("localhost"))
        return []
