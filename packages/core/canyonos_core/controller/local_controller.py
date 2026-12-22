# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The Local Controller: runs inside each agent replica's container, takes requests from
the queue, and runs them on the agent or forwards them to another controller."""
# Local Controller
# Starts the gRPC frontend server and polls the request queue for incoming requests.
# Routes requests to the correct agent — either locally or by forwarding to another controller.

import argparse
import ctypes
import json
import logging
import os
import queue
import random
import secrets
import signal
import sys
import threading
import time
import uuid
import importlib.util
from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from urllib.parse import unquote, urlsplit

import grpc
import redis

from canyonos_core.llm_gateway import bedrock_paths, budget, llms, pricing
from canyonos_core.llm_gateway.budget import MAX_COST_MODEL_HEADER, RESERVATION_HEADER
from canyonos_core.llm_gateway.hooks import (
    GATEWAY_PORT,
    PROXY_PORT,
    REQUEST_ID_HEADER,
    _guess_model,
)

try:
    from canyonos_core.controller import gateway_headers, governance
    from canyonos_core.controller.health import start_health_server, stop_health_server
    from canyonos_core.controller.local_controller_frontend import (
        STARTED_AT_METADATA,
        start_server,
    )
    from canyonos_core.controller.utils.gpu_metrics import read_gpu_percent
    from canyonos_core.controller.utils.redis_client import (
        OUTAGE_WAIT_SECONDS,
        REQUEST_ENDED_FIELD,
        REQUEST_ENDED_REPLY,
        RedisClient,
        RESULT_DROPPED_MESSAGE,
        RESULTS_DROPPED_METRIC,
        VALUE_TOO_LARGE,
        count_dropped,
        is_impatient,
        mark_impatient,
        record_replica_failure,
        write_unless_locked,
    )
    from canyonos_core.controller.utils import replica_identity, request_end
    from canyonos_core.controller.utils.grpc_options import (
        call_with_retry,
        open_channel,
    )
    from canyonos_core.controller.utils.log_handler import LogHandler
    from canyonos_core.controller.utils.log_entry import (
        build_failure_entry,
        log_commands,
    )
    from canyonos_core.controller.utils.worker_controller import WorkerLimit
except ImportError:
    import canyonos_governance as governance
    import gateway_headers
    from canyonos_health import start_health_server, stop_health_server
    from gpu_metrics import read_gpu_percent
    from local_controller_frontend import STARTED_AT_METADATA, start_server
    from log_handler import LogHandler
    from redis_client import (
        OUTAGE_WAIT_SECONDS,
        REQUEST_ENDED_FIELD,
        REQUEST_ENDED_REPLY,
        RedisClient,
        RESULT_DROPPED_MESSAGE,
        RESULTS_DROPPED_METRIC,
        VALUE_TOO_LARGE,
        count_dropped,
        is_impatient,
        mark_impatient,
        record_replica_failure,
        write_unless_locked,
    )
    import canyonos_replica_identity as replica_identity
    import canyonos_request_end as request_end
    from grpc_options import call_with_retry, open_channel
    from log_entry import build_failure_entry, log_commands
    from worker_controller import WorkerLimit

try:
    import canyonos_core.controller.canyonos_context as canyonos_context
except ImportError:
    import canyonos_context

canyonos_context.install()

import local_controller_pb2
import local_controller_pb2_grpc

try:
    from canyonos_core.controller.future import (
        AgentCallError,
        Future,
        convert_result,
        forget_calls_of,
        notify_result,
        wait_for_result,
    )
    from canyonos_core.controller import lazy_values
    from canyonos_core.controller.utils import human_input
except ImportError:
    from future import (
        AgentCallError,
        Future,
        convert_result,
        forget_calls_of,
        notify_result,
        wait_for_result,
    )
    import canyonos_lazy as lazy_values
    import human_input
from canyonos_shared.endpoint import PERSON_AGENT_NAME
from canyonos_shared.failure_codes import (
    INVALID_ARGUMENT,
    MALFORMED_REQUEST,
    NO_AGENT_LOADED,
    NO_RUNNING_REPLICA,
    REPLICA_REMOVED_ERROR,
    REQUEST_FINISHED,
    RESULT_NOT_DELIVERED,
    SEND_FAILED,
    UNKNOWN_METHOD,
)
from canyonos_shared.routing import (
    ROUTING_ADDRESSES_KEY,
    ROUTING_REPLICAS_KEY,
    ROUTING_STATEFUL_KEY,
)

human_input.install()


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
# Not `logger`, whose lines the LogHandler leaves out, so these reach the agent's logs.
budget_logger = logging.getLogger(f"{__name__}.budget")

# CanyonOS's own modules, whose frames are cut from the traceback logged for an agent's failure.
CANYONOS_FILES = {
    __file__,
    canyonos_context.__file__,
    gateway_headers.__file__,
    human_input.__file__,
    lazy_values.__file__,
    sys.modules[Future.__module__].__file__,
}

# Redis errors that pass with time: an outage, a restart's load, a full memory or a
# failover. _retry_redis waits these out.
_PASSING_REDIS_ERRORS = (
    redis.ConnectionError,
    redis.TimeoutError,
    redis.exceptions.OutOfMemoryError,
    redis.exceptions.ReadOnlyError,
    redis.exceptions.MasterDownError,
    redis.exceptions.TryAgainError,
)

# Each budget question is published here, in the main machine's Redis, as it is asked,
# for the CanyonOS API.
REQUEST_EVENTS_CHANNEL = "request:events"
EXECUTOR_SHUTDOWN_TIMEOUT_SECONDS = 5
CGROUP = Path("/sys/fs/cgroup")
# Set only on a venv replica; Docker images have no psutil, so it is imported only then.
MEMORY_LIMIT_MB = os.environ.get("CANYONOS_MEMORY_LIMIT_MB")
if MEMORY_LIMIT_MB:
    import psutil


def _phys_footprint(pid):
    """The memory macOS charges to process `pid`, compressed pages included; 0 once it has exited."""
    info = (ctypes.c_uint64 * 12)()
    ctypes.CDLL("/usr/lib/libSystem.dylib").proc_pid_rusage(pid, 0, info)
    return info[9]


# A replica only queues a request forwarded to it, so one slower than this to
# accept it is stuck.
FORWARD_TIMEOUT_SECONDS = 2
# How long routing skips a replica after forwarding a request to it failed; the
# reconciler replaces it meanwhile.
REPLICA_DOWN_SECONDS = 30
FORWARD_RETRIES = 8
HEARTBEAT_MISSED_LIMIT = request_end.HEARTBEAT_MISSED_LIMIT
# A replica whose heartbeat loop has not finished a pass for this long is stuck, so it
# fails its liveness check and is restarted. A pass that ends in a Redis error still
# counts as finished, so a Redis outage alone restarts nothing.
HEARTBEAT_STUCK_SECONDS = 60
# How long one send of a result to its caller may take. The caller stores it in its own
# Redis, which may wait out an outage of up to OUTAGE_WAIT_SECONDS first.
RESULT_SEND_TIMEOUT_SECONDS = OUTAGE_WAIT_SECONDS + 30
# Threads that fail calls for the heartbeat loop (lost replicas, a drain's leftovers),
# so a slow caller or Redis never holds up the heartbeat.
FAILURE_SENDERS = 4
# How long a channel to a restarted replica stays open for the calls still on it.
RETIRED_CHANNEL_CLOSE_SECONDS = 60
# How much longer than its workflow's max running time a call waits on another call's
# result, so the Global Controller ends the request first. Time the request spends
# waiting on a person does not count (wait_for_result's `running_time`).
RESULT_WAIT_MARGIN_SECONDS = 300
ENDPOINT_LOG_SOURCE = "Endpoint"
# Every outbound call goes through the gateway, so a gateway that keeps dying fails the replica.
MAX_GATEWAY_RESTARTS = 3
# A gateway that ran this long before exiting was not dying in a loop: its restarts start over.
GATEWAY_STABLE_SECONDS = 600
# Put on the request queue once a drain started by drain_until is over; run() then stops.
_DRAINED = object()


def shutdown_grace_seconds():
    """How long this replica has from SIGTERM until it is killed: what whatever runs it
    sets in CANYONOS_SHUTDOWN_GRACE_SECONDS (the reconciler as `docker run
    --stop-timeout`, the operator from the pod's grace period), else Docker's 10 s."""
    return float(os.environ.get("CANYONOS_SHUTDOWN_GRACE_SECONDS", 10))


def log_source_name(agent_name):
    """Return the source name a replica's logs report: its agent, or `Endpoint` for the
    endpoint's controller, which has no agent."""
    return agent_name or ENDPOINT_LOG_SOURCE


def _future_refs(data):
    """The Futures among a request's arguments, each as its path from the argument
    name down and its declared return type. A request from a caller that predates
    nested Futures lists only top-level argument names, with no type."""
    refs = data.get("future_refs")
    if refs is None:
        refs = [{"path": [key]} for key in data.get("future_args", [])]
    return refs


def _at_path(value, path):
    """The value at `path` inside the arguments: a name, then keys and indexes."""
    for step in path:
        value = value[step]
    return value


def _arg_label(path):
    """An argument's place as a person reads it: `tests`, or `pr['tests'][0]`."""
    return str(path[0]) + "".join(f"[{step!r}]" for step in path[1:])


def _resolved(value, timeout):
    """Wait on every Future in `value`, at any depth of dicts, lists and tuples, for up
    to `timeout` seconds of running time each, and return a copy with each one replaced
    by its result, as its declared type."""
    if isinstance(value, Future):
        return value.resolved(timeout=timeout, running_time=True)
    if isinstance(value, dict):
        return {k: _resolved(v, timeout) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(_resolved(v, timeout) for v in value)
    return value


class ResultDropped(AgentCallError):
    """A call finished after cleanup locked its request, so its result was not stored."""

    def __init__(self):
        super().__init__(RESULT_DROPPED_MESSAGE)


def _store_refusal_text(what, error):
    """Why Redis did not store the call's `what` (input, result), for its caller."""
    text = str(error)
    if text.startswith(VALUE_TOO_LARGE):
        return f"The call's {what} is too large to store. {text[len(VALUE_TOO_LARGE) :].strip()}"
    return f"Redis did not store the call's {what}. {text}"


class ResultNotStored(AgentCallError):
    """Redis refused or missed a call's result past its outage wait. The call itself
    worked, so this is not counted as the agent's failure."""

    def __init__(self, error):
        super().__init__(_store_refusal_text("result", error))


def _log_budget_answer(reply, agent, more, limit, spent):
    """Log the person's yes (`more` for `agent`) or no (`agent` stopped over its `limit`)
    to going on past a budget, with what was `spent`, into the agent's logs."""
    if reply["approve"]:
        budget_logger.info(
            "Budget: the person who sent the request approved %s for %s (%s)",
            more,
            agent,
            spent,
        )
    else:
        budget_logger.info(
            "Budget: the person who sent the request stopped %s: over its %s (%s)",
            agent,
            limit,
            spent,
        )


class LocalController(object):
    """Manages the gRPC frontend and processes incoming requests from the queue."""

    def __init__(self, port=50051):
        self.port = port
        self.agent_host = os.environ.get("CANYONOS_AGENT_HOST", "localhost")
        self.agent_name = os.environ.get("CANYONOS_AGENT_NAME")
        # The file of each agent this replica runs, by name; several in toy mode.
        self.agent_files = json.loads(os.environ.get("CANYONOS_AGENTS", "{}"))
        # The endpoint's controller runs no agent: it only forwards calls.
        runs_agent = bool(self.agent_files)

        # Public port is how the routing table and other machines know us;
        # internally the gRPC server binds to `port` (50051 inside Docker).
        self.public_port = os.environ.get("CANYONOS_AGENT_PORT", str(port))

        self._my_address = f"{self.agent_host}:{self.public_port}"

        # Connect to Redis. Readiness is published only after a configured
        # agent has loaded successfully.
        redis_host = os.environ.get("CANYONOS_REDIS_HOST", "localhost")
        redis_port = int(os.environ.get("CANYONOS_REDIS_PORT", 6379))
        self.redis = RedisClient(host=redis_host, port=redis_port, patient=True)
        # The main machine's Redis, which the CanyonOS API reads: a root call's outcome
        # and the questions a request waits on go there. It is this replica's own Redis,
        # except on another machine, where CANYONOS_BUDGET_REDIS names it.
        main_address = os.environ.get("CANYONOS_BUDGET_REDIS")
        if main_address:
            main_host, _, main_port = main_address.rpartition(":")
            self.main_redis = RedisClient(
                host=main_host, port=int(main_port), patient=True
            )
        else:
            self.main_redis = self.redis
        self._budget = budget.Budget(
            redis_host,
            redis_port,
            os.environ.get("CANYONOS_BUDGET_REDIS"),
            patient=True,
        )
        self._metrics_interval = float(os.environ.get("CANYONOS_POLL_INTERVAL", 5))
        # Before the server serves, so no call arrives ahead of its admission check.
        try:
            self._rules = governance.load(self.redis.client)
        except Exception as e:
            logger.warning(
                "Could not load the governance rules, admitting every call: %s", e
            )
            self._rules = governance.Rules({}, {}, {}, frozenset())
        pricing.load_published_prices(self.redis.client)
        # After human_input.install: httpx loads click, which keeps the input() it imports with.
        gateway_headers.install(
            canyonos_context.get_current_future_id,
            canyonos_context.get_current_function,
            canyonos_context.get_current_agent,
            canyonos_context.get_request_id,
            self._enforce_spend_cap_and_max_cost,
            self._free_reservation,
            get_run=canyonos_context.get_run,
        )

        # The server admits calls from here on, so what failing a refused one touches
        # (its failure entry, the fan-out to its consumers) exists before it starts;
        # the replica id is read further down.
        self.replica_id = None
        # self._forwarded is how a replica remembers which replica is running each call it handed off, so it can fail those calls if that replica disappears.
        self._forwarded = {}
        # The start time of the process that took each call in _forwarded, by future_id
        # (None from a replica too old to send it); a call not here is still being sent.
        self._taken_started_at = {}
        # The start time of the process last seen at each address, to tell a restart.
        self._started_at_seen = {}
        # Addresses of forwards whose replica left routing_table:replicas, as of the last tick.
        self._gone = set()
        # Which forwards' replicas left routing_table:replicas for good.
        self._gone_from_routing = request_end.GoneFromRouting()
        # Cache for gRPC stubs to remote controllers
        self._remote_channels = {}  # address -> grpc.Channel
        self._remote_stubs = {}  # address -> LocalControllerStub
        # Result callbacks on executor and gRPC threads create stubs too, not just
        # the loop that forwards requests.
        self._remote_stubs_lock = threading.Lock()
        # This process's start time, in its heartbeat and in its answer to every
        # forward. Set before the server serves, so even the first forward carries it.
        self._started_at = str(time.time())
        # The servicer fans a result out to this machine's consumers as soon as it
        # arrives via WriteResult (see _fan_out_to_consumers).
        self.server, self.servicer = start_server(
            port,
            on_result=self._fan_out_to_consumers,
            on_request_done=self._root_ended,
            admit=self._admit,
            my_address=self._my_address,
            started_at=self._started_at,
        )
        self.request_queue = self.servicer.request_queue

        self._load_routing()
        self._status_key = f"controller:{self.agent_host}:{self.public_port}:status"

        # Agent LLM calls go through the gateway, so it starts before ready.
        self._gateway_restarts = 0
        self._gateway_started_at = time.monotonic()
        self._redis_address = (redis_host, redis_port)
        if runs_agent:
            try:
                self._gateway_process = self._start_llm_gateway(redis_host, redis_port)
            except Exception:
                # The status key has no TTL, so a stale "healthy" would outlive
                # this container.
                self.redis.set(self._status_key, "failed")
                try:
                    record_replica_failure(
                        self.redis.client,
                        self.agent_name,
                        replica_identity.from_environment(),
                        "The LLM gateway did not start",
                    )
                except redis.RedisError as e:
                    logger.warning("Could not record why this replica failed: %s", e)
                self.server.stop(0)
                raise

        # Stamps completed requests and logs with the replica that ran them, by the ID
        # its record has: whatever launches the replica gives it its agent and UID.
        self.replica_id = replica_identity.from_environment()

        # workflow_config.yaml's `logs:` flag, on by default -- set `logs: false` to opt out. Only
        # gates the rich `logs` detail below -- never the cheap `error`/`failed` fields, always written.
        self.logs_enabled = (
            os.environ.get("CANYONOS_LOGS_ENABLED", "true").lower() == "true"
        )
        self._log_handler = None
        if self.logs_enabled:
            self._log_handler = LogHandler(
                self.redis,
                replica_id=self.replica_id,
                agent_name=log_source_name(self.agent_name),
                address=self._my_address,
            )
            # CanyonOS's own per-call lines go to stdout only, not into the agent's logs.
            self._log_handler.addFilter(
                lambda record: record.name not in (logger.name, Future.__module__)
            )
            logging.getLogger().addHandler(self._log_handler)

        # Periodically publish replica metrics, on the same cadence
        # GlobalController polls with (via CANYONOS_POLL_INTERVAL).
        self._metrics_key = f"controller:{self.agent_host}:{self.public_port}:metrics"
        self.servicer.metrics_key = self._metrics_key
        # Written by the reconciler when it starts draining this replica.
        self._draining_key = f"controller:{self.agent_host}:{self.public_port}:draining"
        self._draining = False
        # Set by drain_until (on SIGTERM): the removal time, used as the reconciler's key is.
        self._shutdown_at = None
        self._failed_leftovers = False
        # Calls the drain failed back to their callers; nothing they do later is reported.
        self._cut_off = set()
        # Forwards sent on, not yet taken by their target. A queued request is counted
        # by the queue itself (unfinished_tasks) until run() has processed it.
        self._unsent = 0
        self._unsent_lock = threading.Lock()
        # One transaction, so a reader never sees "initializing" without a heartbeat to judge it by.
        # Cumulative request counters are always increasing, never reset. It is the consumers job to get the delta between polls to get the specific metrics.
        now = str(time.time())
        # This replica's status, the one source of its health (see health()):
        # initializing -> healthy -> failed or stopped. Redis gets a copy.
        self._status = "initializing"
        self.redis.set_with_hash(
            self._status_key,
            self._status,
            self._metrics_key,
            {
                "started_at": self._started_at,
                "observed_at": now,
                "canyonos.agent.requests": 0,
                "canyonos.agent.failures": 0,
                "canyonos.agent.requests.completed": 0,
                RESULTS_DROPPED_METRIC: 0,
                "queue_time_ms_total": 0,
                "execution_ms_total": 0,
            },
        )
        self._metrics_stop_event = threading.Event()
        # Runs the failures the heartbeat loop decides on (_fail_in_background).
        self._failure_sender = ThreadPoolExecutor(
            max_workers=FAILURE_SENDERS, thread_name_prefix="fail-calls"
        )
        # When the heartbeat loop last finished a pass, for the liveness check.
        self._loop_passed_at = time.monotonic()
        # Since when this replica has reached Redis without a break, for judging other
        # replicas' heartbeats (_fail_calls_to_lost_replicas). None while it cannot.
        self._redis_reachable_since = None
        self._metrics_thread = threading.Thread(target=self._metrics_loop, daemon=True)
        self._status_lock = threading.Lock()
        # Before the agent loads, so a slow constructor reads as starting, not as a
        # refused connection. Off unless CANYONOS_HEALTH_PORT is set.
        self._health_server = start_health_server(self._health_checks())

        # Thread pool for executing agent methods concurrently.
        # This prevents deadlocks when an agent method creates nested Futures
        # that need to be routed through the same controller's request queue.
        max_workers = int(os.environ.get("CANYONOS_MAX_WORKERS", 512))
        self._executor = ThreadPoolExecutor(max_workers=max_workers)
        self._executor_futures = {}
        self._executor_futures_lock = threading.Lock()
        # address -> time.monotonic() until which new picks skip it
        self._down_until = {}
        self._max_workers = max_workers
        self._agent_queue = deque()
        # Set once the agent has loaded, so its startup memory counts as base, not as calls.
        self._worker_limit = None
        # The container's CPU time used and when, at the previous _cpu_percent call.
        self._cpu_read = None

        # Heartbeat through the agent load, so a slow constructor is not mistaken for a dead replica.
        self._metrics_thread.start()

        # Machine-level metrics come from a per-machine collector GlobalController
        # launches, since a container can't see the host (esp. the GPU). This keeps only
        # in-process metrics: queue length, counters, and health heartbeat.

        # After the gateway, which an agent constructor may call.
        self.agents = self._load_agents()
        if self.agents is None:
            self._metrics_stop_event.set()
            self._metrics_thread.join(timeout=2)
            self.mark_failed("The agent failed to load")
            self.server.stop(0)
            stop_health_server(self._health_server)
            # Otherwise the gateway keeps the container alive, answering every
            # request with "No agent loaded" long after the cause has scrolled by.
            self._gateway_process.kill()
            raise RuntimeError(f"Failed to load configured agent {self.agent_name}.")

        if runs_agent:
            # macOS has no libc.so.6, and a venv replica needs no trimming.
            self._malloc_trim = (
                (lambda _: None)
                if MEMORY_LIMIT_MB
                else ctypes.CDLL("libc.so.6").malloc_trim
            )
            # Trim first so memory freed while the agent loaded doesn't count as base.
            self._malloc_trim(0)
            container_memory = self._container_memory()
            swap_max = CGROUP / "memory.swap.max"
            # Docker sets a swap limit even on a machine without swap, so the machine must have some too.
            has_swap = (
                psutil.swap_memory().total > 0
                if MEMORY_LIMIT_MB
                else swap_max.exists()
                and swap_max.read_text().strip() != "0"
                and next(
                    int(line.split()[1])
                    for line in Path("/proc/meminfo").read_text().splitlines()
                    if line.startswith("SwapTotal:")
                )
                > 0
            )
            self._worker_limit = WorkerLimit(
                max_workers,
                int(container_memory["canyonos.agent.memory.used"]),
                int(container_memory["canyonos.agent.memory.limit"]),
                has_swap,
            )

        self.mark_ready()

        logger.info(
            "Local controller initialized at %s (max_workers=%d); reported healthy "
            "to Redis.",
            self._my_address,
            max_workers,
        )

    def mark_ready(self):
        """Set this replica's status in Redis to `healthy`, which the Global Controller
        waits for before routing to it."""
        self._set_status("healthy")

    def mark_failed(self, reason):
        """Set this replica's status to `failed`, so the Global Controller no longer
        counts it as healthy, and add `reason` to its agent's replica failures, which the
        CanyonOS API reports. Best effort in Redis, as it starts a teardown."""
        self._set_status("failed", best_effort=True)
        try:
            record_replica_failure(
                self.redis.client, self.agent_name, self.replica_id, reason
            )
        except redis.RedisError as e:
            logger.warning("Could not record why this replica failed: %s", e)

    def mark_stopped(self):
        self._set_status("stopped", best_effort=True)

    def _set_status(self, status, best_effort=False):
        """Hold `status` (health() reads it) and copy it to Redis. `best_effort` is for
        teardown: a Redis error is logged, not raised, so the error that started the
        teardown and the rest of the cleanup still happen. The heartbeat then goes
        stale, which the Global Controller reads as a replica that is gone."""
        with self._status_lock:
            self._status = status
            try:
                self.redis.set(self._status_key, status)
            except redis.RedisError as e:
                if not best_effort:
                    raise
                logger.warning("Could not record status %r in Redis: %s", status, e)

    def health(self):
        """This replica's health, the one source for both reports: (status, alive,
        reason). The status goes to Redis, where the Global Controller and reconciler
        read it on Docker and EC2; _health_checks serves the same to Kubernetes probes.
        Alive means its own threads and the LLM gateway still run. Nothing here reads
        Redis: a Redis outage must not make every replica look dead at once."""
        if not self._metrics_thread.is_alive():
            return self._status, False, "metrics thread stopped"
        stuck = time.monotonic() - self._loop_passed_at
        if stuck > max(HEARTBEAT_STUCK_SECONDS, 3 * self._metrics_interval):
            return self._status, False, f"heartbeat loop stuck for {int(stuck)}s"
        gateway = getattr(self, "_gateway_process", None)
        if gateway is not None and gateway.poll() is not None:
            return (
                self._status,
                False,
                f"LLM gateway exited with code {gateway.returncode}",
            )
        return self._status, True, "alive"

    def _health_checks(self):
        """health() as the HTTP checks Kubernetes probes: started (the agent loaded),
        ready (it should get traffic) and alive (it should not be restarted)."""

        def started():
            status = self.health()[0]
            return status != "initializing", status

        def ready():
            status = self.health()[0]
            return status == "healthy", status

        def alive():
            return self.health()[1:]

        return {"/startupz": started, "/readyz": ready, "/livez": alive}

    def _start_llm_gateway(self, redis_host, redis_port):
        """Start the LLM gateway as a subprocess in this container (127.0.0.1:GATEWAY_PORT).

        Fatal: the runtime force-injects env vars that point every Bedrock/Anthropic
        SDK call at this gateway and every other HTTP(S) call at its proxy
        (`docker run -e` beats `--env-file`, so nothing can opt back out), which
        sends every OpenAI-format call here. If it fails to start, every
        LLM call in this container would silently fail or hang, not just lose
        telemetry -- so raise instead of limping on with no gateway listening.
        """
        import socket
        import subprocess
        import urllib.request

        # An orphaned gateway on GATEWAY_PORT would answer the /healthz probe below and mask
        # one of ours that never bound, so prove its ports free before spawning.
        for port in (GATEWAY_PORT, PROXY_PORT):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as port_probe:
                port_probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    port_probe.bind(("127.0.0.1", port))
                except OSError as e:
                    logger.error("127.0.0.1:%d is already in use: %s", port, e)
                    raise RuntimeError(
                        f"127.0.0.1:{port} is already in use, so the LLM gateway cannot "
                        "bind it; agent LLM calls are routed through it unconditionally "
                        "and would otherwise fail silently."
                    ) from e

        gateway_env = os.environ.copy()
        # The gateway's own calls to providers must not loop back through its proxy.
        gateway_env.pop("HTTP_PROXY", None)
        gateway_env.pop("HTTPS_PROXY", None)
        gateway_env.update(
            {
                "GATEWAY_HOST": "127.0.0.1",
                "GATEWAY_PORT": str(GATEWAY_PORT),
                "CANYONOS_REDIS_HOST": redis_host,
                "CANYONOS_REDIS_PORT": str(redis_port),
            }
        )
        # The image gives the gateway its own venv so its packages never share versions with the agent's.
        gateway_python = os.environ.get(
            "CANYONOS_GATEWAY_PYTHON", "/opt/canyonos-gateway/bin/python"
        )
        if not os.path.exists(gateway_python):
            gateway_python = sys.executable
        try:
            gateway_process = subprocess.Popen(
                [gateway_python, "-m", "canyonos_core.llm_gateway"],
                env=gateway_env,
            )
        except Exception as e:
            logger.error("Failed to start LLM gateway: %s", e)
            raise RuntimeError(
                "LLM gateway failed to start; agent LLM calls are routed through it "
                "unconditionally and would otherwise fail silently."
            ) from e

        # Popen only raises if the process can't be spawned -- it returns a healthy
        # handle even if the gateway starts and dies immediately, so poll /healthz.
        deadline = time.time() + 60
        last_error = None
        while time.time() < deadline:
            if gateway_process.poll() is not None:
                raise RuntimeError(
                    f"LLM gateway exited immediately (code {gateway_process.returncode}); "
                    "agent LLM calls are routed through it unconditionally and would "
                    "otherwise fail silently."
                )
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{GATEWAY_PORT}/healthz", timeout=0.5
                ):
                    break
            except OSError as e:
                last_error = e
            time.sleep(0.2)
        else:
            gateway_process.kill()
            raise RuntimeError(
                f"LLM gateway did not become healthy on 127.0.0.1:{GATEWAY_PORT} within 60s "
                f"(last health check: {last_error}); "
                "agent LLM calls are routed through it unconditionally and would "
                "otherwise fail silently."
            )

        logger.info(
            "Started LLM gateway on 127.0.0.1:%d (PID: %d)",
            GATEWAY_PORT,
            gateway_process.pid,
        )
        return gateway_process

    def _collect_metrics(self):
        """Snapshot the in-process replica metrics LocalController owns.

        Machine-level metrics (cpu/gpu/disk/memory/uptime) are sampled by the separate
        per-machine collector container (see GlobalController._launch_metrics_collectors);
        only in-process state a sibling process can't observe stays here.

        canyonos.agent.requests is deliberately absent here -- it's incremented directly on
        the metrics hash (see _execute_locally) and drained by GlobalController after
        it reads it, not self-reset on this heartbeat's own timer. Self-resetting it
        here would silently drop counts for any interval GlobalController's poll
        loop falls behind on.
        """
        return {
            "canyonos.agent.up": "1",
            "canyonos.agent.queue.length": str(len(self._agent_queue)),
            "canyonos.agent.concurrency.limit": str(self._max_workers),
            "canyonos.agent.draining": str(int(self._draining)),
            "open_requests": str(len(self.servicer.open_requests)),
            "pending_requests": str(self.request_queue.unfinished_tasks + self._unsent),
            "observed_at": str(time.time()),
            **self._container_memory(),
        }

    def _container_memory(self):
        """Read this replica's memory use and limit, for the metrics heartbeat. On Docker,
        use leaves out file cache the kernel can reclaim and includes swap; on venv, it is
        this process's and its children's resident memory and swap on Linux, footprint on macOS."""
        if MEMORY_LIMIT_MB:
            process = psutil.Process()
            processes = [process, *process.children(recursive=True)]
            return {
                # Resident memory falls below the startup reading when macOS compresses idle pages.
                "canyonos.agent.memory.used": str(
                    sum(_phys_footprint(p.pid) for p in processes)
                    if psutil.MACOS
                    else sum(
                        m.rss + m.swap
                        for m in (p.memory_full_info() for p in processes)
                    )
                ),
                "canyonos.agent.memory.limit": str(int(MEMORY_LIMIT_MB) * 1024 * 1024),
            }
        memory_stat = dict(
            line.split() for line in (CGROUP / "memory.stat").read_text().splitlines()
        )
        memory_used = int((CGROUP / "memory.current").read_text())
        swap_used_path = CGROUP / "memory.swap.current"
        if swap_used_path.exists():
            # A page back from swap that kept its slot is charged to both memory and swap; count it once.
            memory_used += int(swap_used_path.read_text()) - int(
                memory_stat.get("swapcached", 0)
            )
        return {
            "canyonos.agent.memory.used": str(
                memory_used - int(memory_stat["inactive_file"])
            ),
            "canyonos.agent.memory.limit": (CGROUP / "memory.max").read_text().strip(),
        }

    def _cpu_percent(self):
        """Read how much of its CPU limit this replica used since the previous call, as a
        percent, for the call limit; 0 on the first call."""
        if MEMORY_LIMIT_MB:
            process = psutil.Process()
            cpu_times = [
                p.cpu_times() for p in [process, *process.children(recursive=True)]
            ]
            cpu_used_usec = 1e6 * sum(t.user + t.system for t in cpu_times)
            cpu_limit = float(os.environ["CANYONOS_CPU_LIMIT"])
        else:
            quota, period = map(int, (CGROUP / "cpu.max").read_text().split())
            cpu_used_usec = int((CGROUP / "cpu.stat").read_text().split()[1])
            cpu_limit = quota / period
        cpu_read = (cpu_used_usec, time.monotonic())
        previous, self._cpu_read = self._cpu_read, cpu_read
        if previous is None:
            return 0.0
        cpu_seconds = (cpu_read[0] - previous[0]) / 1e6
        return cpu_seconds / (cpu_read[1] - previous[1]) / cpu_limit * 100

    def _watch_llm_gateway(self):
        """Restart the LLM gateway if it has exited. After MAX_GATEWAY_RESTARTS restarts in a
        row, fail this replica and stop serving and heartbeating instead, so the reconciler
        replaces it. A gateway that ran GATEWAY_STABLE_SECONDS before exiting starts the
        count over, so occasional exits never add up to a failed replica."""
        # Only a replica that runs an agent starts a gateway.
        if not self.agent_files:
            return
        if self._gateway_process.poll() is None:
            return
        code = self._gateway_process.returncode
        if time.monotonic() - self._gateway_started_at >= GATEWAY_STABLE_SECONDS:
            self._gateway_restarts = 0
        if self._gateway_restarts >= MAX_GATEWAY_RESTARTS:
            logger.error(
                "LLM gateway exited (code %s) after %d restarts; failing this replica",
                code,
                self._gateway_restarts,
            )
            self.mark_failed(
                f"The LLM gateway exited {self._gateway_restarts + 1} times "
                f"(last exit code {code})"
            )
            self.server.stop(0)
            self._metrics_stop_event.set()
            return
        self._gateway_restarts += 1
        logger.warning(
            "LLM gateway exited (code %s); restarting it (%d of %d)",
            code,
            self._gateway_restarts,
            MAX_GATEWAY_RESTARTS,
        )
        self._gateway_process = self._start_llm_gateway(*self._redis_address)
        self._gateway_started_at = time.monotonic()

    def _metrics_loop(self):
        """Background thread: periodically publish replica metrics, refresh status, and
        lower how many calls this replica runs at once to what fits in its memory,
        holding it while its CPU is full. Never waits out a Redis outage: each pass
        ends at the first command that cannot reach Redis."""
        mark_impatient()
        while not self._metrics_stop_event.is_set():
            # First and on its own, so a failure later in the tick never leaves stale rules.
            self._refresh_rules()
            llms.refresh_llms(self.redis.client)
            pricing.load_published_prices(self.redis.client)
            try:
                self._watch_llm_gateway()
                # Read before collecting, so a heartbeat saying draining comes after refusals began.
                remove_at = self._shutdown_at or self.redis.get(self._draining_key)
                self._draining = remove_at is not None
                # A stateful replica keeps taking calls; open_requests holds its drain instead.
                self.servicer.refusing = (
                    self._draining and not self._stateful & self.agent_files.keys()
                )
                self.servicer.draining = self._draining
                # Two heartbeats before removal, so every caller gets an error, not silence.
                if (
                    self._draining
                    and not self._failed_leftovers
                    and time.time() >= float(remove_at) - 2 * self._metrics_interval
                ):
                    self._failed_leftovers = True
                    self._fail_unfinished()
                self._release_cleaned_requests()
                metrics = self._collect_metrics()
                # started_at on every heartbeat: a Redis that lost the hash, or the
                # operator's cleanup of a gone pod's keys, must not leave it without one.
                self.redis.hset_multiple(
                    self._metrics_key, {**metrics, "started_at": self._started_at}
                )
                if self._redis_reachable_since is None:
                    self._redis_reachable_since = time.time()
                with self._status_lock:
                    if self._status == "healthy":
                        self.redis.set(self._status_key, "healthy")
                self._load_routing()
                self._fail_calls_to_lost_replicas()
                if self._worker_limit is not None:
                    # After the memory read: what glibc still holds for other threads belongs in the peak.
                    self._malloc_trim(0)
                    self.set_max_workers(
                        self._worker_limit.update(
                            len(self._executor_futures),
                            len(self._agent_queue),
                            int(metrics["canyonos.agent.memory.used"]),
                            self._cpu_percent(),
                        )
                    )
            except Exception as e:
                if isinstance(e, (redis.ConnectionError, redis.TimeoutError)):
                    self._redis_reachable_since = None
                logger.warning("Metrics loop encountered an error: %s", e)
            self._loop_passed_at = time.monotonic()
            # Outside the try, so an unreachable Redis cannot keep a stopping replica alive.
            if self._shutdown_at is not None and (
                self._is_idle() or time.time() >= self._shutdown_at
            ):
                self.request_queue.put(_DRAINED)
                return
            self._metrics_stop_event.wait(self._metrics_interval)

    def _release_cleaned_requests(self):
        """Forget the open requests the Global Controller's cleanup has locked in this
        machine's Redis: they are done, so a draining stateful replica stops waiting on
        them."""
        open_requests = list(self.servicer.open_requests)
        if not open_requests:
            return
        locks = self.redis.client.mget(
            [f"request:{request_id}:locked" for request_id in open_requests]
        )
        self.servicer.open_requests.difference_update(
            request_id
            for request_id, lock in zip(open_requests, locks)
            if lock is not None
        )

    def _is_idle(self):
        """The reconciler's idle check (ReplicaProvisioner._is_idle) on this replica's
        own heartbeat, so its own drain ends when the reconciler's would. Running calls
        are read in-process: the served and completed counters live in Redis."""
        metrics = self._collect_metrics()
        with self._executor_futures_lock:
            running = bool(self._executor_futures)
        return (
            metrics["canyonos.agent.draining"] == "1"
            and metrics["canyonos.agent.queue.length"] == "0"
            and metrics["open_requests"] == "0"
            and metrics["pending_requests"] == "0"
            and not running
        )

    def drain_until(self, remove_at):
        """Drain as when the reconciler removes this replica, with `remove_at` as the
        removal time; run() stops the controller once the replica is idle or that time
        comes. SIGTERM starts it; a later call keeps the first time."""
        if self._shutdown_at is None:
            logger.info(
                "Draining for up to %.0f s, then stopping.", remove_at - time.time()
            )
            self._shutdown_at = remove_at

    def _load_agents(self):
        """Load and instantiate every agent in CANYONOS_AGENTS; return them by name, or
        None as soon as one fails."""
        agents = {}
        for agent_name, agent_file in self.agent_files.items():
            # So LLM calls made at import or in __init__ carry the agent's name.
            canyonos_context.set_current_agent(agent_name)
            agents[agent_name] = self._load_agent(agent_name, agent_file)
            if agents[agent_name] is None:
                return None
        return agents

    def _load_agent(self, agent_name, agent_file):
        """Dynamically load and instantiate the agent class."""
        # Use a dotted module name (e.g. "agents.aml_agent", not "agents/aml_agent")
        # so importlib derives __package__ correctly and package-relative imports
        # inside nested entrypoints (e.g. `from .prompts import PROMPT`) resolve.
        agent_module_name = (
            agent_file.replace(".py", "").replace(os.sep, ".").replace("/", ".")
        )

        # We assume the agent file is in the same directory as the local controller (e.g. copied by Docker)
        # or in the current working directory.
        agent_path = os.path.abspath(str(agent_file))

        if not os.path.exists(agent_path):
            logger.error(f"Agent file not found at {agent_path}")
            return None

        try:
            # Agent code is rewritten as it loads so a Future waits only where a line
            # uses its value; see lazy_values.
            lazy_values.install(os.path.dirname(agent_path))
            spec = importlib.util.spec_from_file_location(
                agent_module_name,
                agent_path,
                loader=lazy_values.loader_for(agent_module_name, agent_path),
            )
            if spec is None or getattr(spec, "loader", None) is None:
                logger.error(
                    f"Cannot find spec or loader for module {agent_module_name} at {agent_path}"
                )
                return None
            loader = spec.loader
            assert loader is not None

            module = importlib.util.module_from_spec(spec)
            sys.modules[agent_module_name] = module
            loader.exec_module(module)

            # The agent is named `<workflow>.<class>`; its module defines the class.
            agent_class = getattr(module, agent_name.rsplit(".", 1)[-1])
            agent_instance = agent_class()
            logger.info(f"Successfully loaded and instantiated agent: {agent_name}")
            return agent_instance
        except Exception as e:
            # The traceback is what names the import that actually failed.
            logger.exception(
                f"Failed to load agent {agent_name} from {agent_file}: {type(e).__name__}: {e}"
            )
            return None

    # ------------------------------------------------------------------ #
    #  Policy evaluation                                                   #
    # ------------------------------------------------------------------ #

    def _refresh_rules(self):
        """Replace the governance snapshot, keeping the previous one when Redis can't
        give a readable one."""
        try:
            self._rules = governance.load(self.redis.client, previous=self._rules)
        except Exception as e:
            logger.warning("Keeping the previous governance rules: %s", e)

    def _request_context(self, data):
        """The request's `_context`: carried in the baggage, as the CanyonOS API and
        every forward send it, else as stored in this Redis."""
        context = data.get("baggage", {}).get("context")
        if context is not None:
            return context
        request_id = data.get("request_id")
        context_json = (
            self.redis.get(f"request:{request_id}:context") if request_id else None
        )
        return json.loads(context_json) if context_json else {}

    def _enforce_spend_cap_and_max_cost(self, headers, url, body):
        """Before an LLM call, ask the person who made the request whether to go on past the
        agent's pausing spend rule (once per request), and when the call to `url` with
        `body` might take the request past its max cost, stop, ask, or switch the call's
        model as its workflow's on_max_cost says. Returns why the call is refused; None
        sends it, with its new model and the id of what it reserved of the max cost in `headers`.
        A call that needs its budget checked is refused while Redis, which holds the
        budget, stays unreachable past its outage wait, or returns an error: sending it
        would spend unchecked."""
        try:
            return self._spend_cap_and_max_cost_refusal(headers, url, body)
        except redis.AuthenticationError as e:
            logger.warning("Refusing an LLM call whose budget can't be checked: %s", e)
            return (
                "canyonos denied: this call's budget can't be checked. The workflow "
                "group's Redis refused this agent's login."
            )
        except (redis.ConnectionError, redis.TimeoutError) as e:
            logger.warning("Refusing an LLM call whose budget can't be checked: %s", e)
            return (
                "canyonos denied: this call's budget can't be checked because the "
                "workflow group's Redis is not answering. Try again shortly."
            )
        except redis.RedisError as e:
            # Full, loading, or refusing a command: the budget still can't be checked.
            logger.warning("Refusing an LLM call whose budget can't be checked: %s", e)
            return (
                "canyonos denied: this call's budget can't be checked. The workflow "
                "group's Redis returned an error."
            )

    def _spend_cap_and_max_cost_refusal(self, headers, url, body):
        """_enforce_spend_cap_and_max_cost, without handling a Redis outage."""
        agent = canyonos_context.get_current_agent()
        request_id = canyonos_context.get_request_id()
        rule = governance.tripped_rule(self._rules, agent)
        if request_id and rule and rule["action"]["kind"] == "pause":
            approved = self._budget.spend_approved(request_id)
            if approved is None:
                cap, spent = rule["above_usd"], self._rules.spend.get(agent, 0.0)
                reply = human_input.ask_approval(
                    {
                        "reason": "spend_cap",
                        "agent": agent,
                        "cap_usd": cap,
                        "spent_usd": spent,
                    }
                )
                _log_budget_answer(
                    reply,
                    agent,
                    "more spending",
                    "spend cap",
                    f"spent ${spent:.2f} of ${cap:.2f}",
                )
                approved = reply["approve"]
                self._budget.set_spend_approved(request_id, approved)
            if not approved:
                return (
                    f"{agent} is over its spend cap, and the person who made the request "
                    "said not to keep spending."
                )
        requested = canyonos_context.get_max_cost()
        if requested is None:
            return None
        parts = urlsplit(url)
        bedrock_subpath = unquote(parts.path).removeprefix("/bedrock/")
        model_id = _guess_model(body) or bedrock_paths.model_and_op(bedrock_subpath)[0]
        # Like the proxy: a call that names no model is not a model call.
        if not model_id:
            return None
        call_id = uuid.uuid4().hex
        check = self._budget.reserve(request_id, call_id, model_id, url, body)
        if check is None:
            return None
        headers[RESERVATION_HEADER] = call_id
        if check.switched_to:
            headers[MAX_COST_MODEL_HEADER] = check.switched_to
            return None
        if not check.priced:
            return (
                f"canyonos denied: this request has a max cost, but CanyonOS has no "
                f"price for {model_id}, so it can't count what the request costs"
            )
        if check.over:
            max_cost, cost = check.over
            on_max_cost = budget.on_max_cost(self.redis, agent.split(".", 1)[0])
            spent = f"spent ${cost:.4f} of ${max_cost:.4f}"
            if on_max_cost["action"] == "stop":
                budget_logger.info(
                    "Budget: stopped %s: over its max cost (%s)", agent, spent
                )
                return f"{agent}'s request reached its max cost of ${max_cost:g}"
            if on_max_cost["action"] == "switch_model":
                model = on_max_cost["model"]
                headers[MAX_COST_MODEL_HEADER] = model
                if self._budget.switch_model(request_id, model):
                    budget_logger.info(
                        "Budget: switched %s to %s: over its max cost (%s)",
                        agent,
                        model,
                        spent,
                    )
                return None
            requested = on_max_cost.get("approve_amount", requested)
            reply = human_input.ask_approval(
                {
                    "reason": "max_cost",
                    "agent": agent,
                    "max_cost": max_cost,
                    "cost": cost,
                    "requested": requested,
                }
            )
            _log_budget_answer(
                reply,
                agent,
                f"${requested:.4f} more",
                "max cost",
                spent,
            )
            if not reply["approve"]:
                return (
                    f"{agent}'s request is over its max cost, and the person who made "
                    "the request said not to go on."
                )
            # Room for what was spent and reserved meanwhile, this call and `requested` more.
            self._budget.raise_and_reserve(
                request_id, call_id, check.worst_case, requested
            )
        return None

    def _free_reservation(self, headers):
        """Free what a call that failed to send, with `headers`, reserved of its request's
        max cost; the gateway, which never saw it, can't."""
        call_id = headers.get(RESERVATION_HEADER)
        if call_id:
            self._budget.free(headers[REQUEST_ID_HEADER], call_id)

    def _admit(self, data):
        """Refuse a call before it is queued when governance says so, failing its
        future; None lets it through."""
        agent_name, function = data.get("service"), data.get("function")
        future_id = data.get("future_id")
        if not agent_name or not function or not future_id:
            # Left to _process_request, which reports it as MalformedRequest.
            return None
        # A root call's input is checked against its workflow's max input size. The
        # CanyonOS API checks it first; this covers any other sender.
        too_large = (
            governance.input_refusal(
                self.redis.client, agent_name, data.get("args") or {}
            )
            if not data.get("parent")
            else None
        )
        if too_large is not None:
            # Only the size and the reason are kept, not the input itself.
            write_unless_locked(
                self.redis.client,
                data.get("request_id"),
                ("HDEL", f"future:{future_id}", "args"),
            )
        refusal = too_large or governance.refuse_call(
            self._rules,
            agent_name,
            function,
            self._request_context(data),
            redis=self.redis.client,
        )
        if refusal is None:
            return None
        # The name leads the text, so a caller that only passes the error on, up to
        # the request's /status, still says which rule refused it.
        refusal = governance.Refusal(
            refusal.error_name, f"{refusal.error_name}: {refusal.message}"
        )
        logger.warning(refusal.message)
        self._mark_future_failed(
            future_id,
            data.get("request_id"),
            refusal.message,
            data.get("origin"),
            error_name=refusal.error_name,
        )
        return refusal

    # ------------------------------------------------------------------ #
    #  Address resolution (affinity / load balancing)                       #
    # ------------------------------------------------------------------ #

    def _load_routing(self):
        """Copy the routing table from Redis into memory, where requests read it."""
        self._routing = {
            agent_name: json.loads(addresses)
            for agent_name, addresses in self.redis.hgetall(
                ROUTING_ADDRESSES_KEY
            ).items()
        }
        self._stateful = {
            agent_name
            for agent_name, flag in self.redis.hgetall(ROUTING_STATEFUL_KEY).items()
            if flag == "true"
        }

    def _resolve_address(self, agent_name, request_id):
        """Pick the correct address for an agent.

        - **Stateful agents**: check for an existing affinity binding in
          Redis (``affinity:<request_id>:<agent>``).  If none exists,
          pick a random replica and persist the binding so all subsequent
          calls within the same request land on the same replica.
        - **Stateless agents**: pick a random replica from the address
          list on every call.

        Returns:
            The chosen address string, or ``None`` if the agent is not
            in the routing table.
        """
        addresses = self._routing.get(agent_name)
        if addresses is None:
            # Published since the last refresh, e.g. agents provisioned after this
            # controller started.
            self._load_routing()
            addresses = self._routing.get(agent_name)
        if not addresses:
            return None
        now = time.monotonic()
        # Every replica is still a candidate when all are marked down, so the call
        # has somewhere to go.
        available_addresses = [
            e for e in addresses if self._down_until.get(e, 0) <= now
        ] or addresses

        # Check if this agent is stateful
        is_stateful = agent_name in self._stateful

        if is_stateful and request_id:
            affinity_key = f"affinity:{request_id}"
            existing = self.redis.hget(affinity_key, agent_name)
            if existing:
                logger.debug(
                    "Affinity hit: %s -> %s (request %s)",
                    agent_name,
                    existing,
                    request_id,
                )
                return existing
            # No existing binding — pick randomly and persist to Hash
            chosen = random.choice(available_addresses)
            write_unless_locked(
                self.redis.client,
                request_id,
                ("HSET", affinity_key, agent_name, chosen),
            )
            logger.info(
                "Affinity set: %s -> %s (request %s)", agent_name, chosen, request_id
            )
            return chosen
        else:
            # Stateless: pick randomly
            return random.choice(available_addresses)

    # ------------------------------------------------------------------ #
    #  Request processing                                                  #
    # ------------------------------------------------------------------ #

    def run(self):
        """Take requests off the queue and process them, sleeping while it is empty,
        until interrupted or a drain started by drain_until is over; then stop."""
        logger.info("Local controller started, waiting for requests...")
        try:
            while True:
                # Blocks until a request is queued.
                raw = self.request_queue.get()
                if raw is _DRAINED:
                    break
                data = None
                try:
                    data = json.loads(raw)
                    self._process_request(data)
                except json.JSONDecodeError:
                    logger.error("Invalid JSON in request: %s", raw)
                except Exception as e:
                    logger.error("Error processing request: %s", e)
                    if isinstance(data, dict):
                        self._mark_future_failed(
                            data.get("future_id"),
                            data.get("request_id"),
                            e,
                            data.get("origin"),
                        )
                finally:
                    # Pending from its put until here, so a drain never sees a request
                    # in no one's hands; a forward is counted in _unsent before this.
                    self.request_queue.task_done()
        except KeyboardInterrupt:
            pass
        self.stop()

    def _mark_future_failed(
        self,
        future_id,
        request_id,
        error,
        origin=None,
        error_name=None,
        log_entry=True,
        final=None,
    ):
        """Persist a terminal failure locally and, when needed, notify the origin.
        `finished_at` goes in the same write as the failure. `final` holds the final
        numbers of a call that ran, stored in that write too."""
        if not future_id:
            return
        # A failure passed on from a called agent keeps that agent's wording.
        prefixed = isinstance(error, BaseException) and not isinstance(
            error, AgentCallError
        )
        message = str(error)
        if prefixed:
            message = f"{type(error).__name__}: {message}"

        def record_failure():
            """Store the failure, and return the message it was stored with."""
            record = self.redis.hgetall(f"future:{future_id}")
            stored_message = message
            if prefixed:
                stored_message = (
                    f"{record.get('service')}.{record.get('method')} failed: {message}"
                )
            failure = {
                "error": stored_message,
                "failed": 1,
                # A call that already ended keeps its end time.
                "finished_at": record.get("finished_at") or time.time_ns(),
                **(final or {}),
            }
            if error_name:
                failure["error_name"] = error_name
            # logs_enabled only gates this richer entry -- the error/failed fields and
            # the fan-out/relay below must never be made conditional on it.
            logs = []
            if log_entry and getattr(self, "logs_enabled", True):
                entry = build_failure_entry(
                    error,
                    replica_id=self.replica_id,
                    agent_name=log_source_name(self.agent_name),
                    address=self._my_address,
                    error_name=error_name,
                )
                logs = log_commands(future_id, entry)
            # One write, so a reader never sees the failure without its log. A request
            # the Global Controller ended keeps the reason it gave, checked in the same step.
            written = write_unless_locked(
                self.redis.client,
                request_id,
                *logs,
                ("HSET", f"future:{future_id}", failure),
                unless_ended=f"future:{future_id}",
            )
            if written == REQUEST_ENDED_REPLY:
                ended = self.redis.hget(f"future:{future_id}", "error")
                return ended or stored_message, True, record
            return stored_message, written is not None, record

        def after_failure(stored_message, written, record):
            if not written and not isinstance(error, ResultDropped):
                logger.warning(
                    "Request %s already finished, so the failure of future %s was "
                    "dropped: %s",
                    request_id,
                    future_id,
                    stored_message,
                )
                # Not retried, so a retry cannot count it twice.
                self._quietly(
                    lambda: count_dropped(
                        self.redis.client, self._metrics_key, request_id, future_id
                    ),
                    "count a dropped failure",
                )
            # A root call, one with no parent, rejected before it started still
            # needs its request cleaned up.
            if record.get("request_id") and not record.get("parent"):
                self._retry_redis(
                    lambda: self.redis.sadd("request:completed", record["request_id"]),
                    f"the end of future {future_id}",
                )

        # The caller learns of the failure only from this write or the messages
        # below, so a Redis that refuses it or is out gets OUTAGE_WAIT_SECONDS.
        record = {}
        try:
            stored = self._retry_redis(
                record_failure, f"the failure of future {future_id}"
            )
            message, _, record = stored
            after_failure(*stored)
        except Exception as e:
            # Never let the failure-recording path itself raise -- callers rely on this being a safe sink.
            logger.error("Failed to record failure for future %s: %s", future_id, e)
        if record.get("request_id") and not record.get("parent"):
            self._root_ended(future_id, record["request_id"])

        try:
            # Unblock any consumers waiting on this future so a failed dependency surfaces as an error.
            self._fan_out_to_consumers(
                future_id, request_id, failed=1, error_message=message
            )
        except Exception as e:
            logger.error(
                "Failed to send the failure of future %s to its consumers: %s",
                future_id,
                e,
            )

        # Needs no Redis, so a caller on another machine learns of the failure even
        # when this Redis is out.
        if origin and origin != self._my_address:
            try:
                self._send_result_callback(
                    origin,
                    future_id,
                    request_id,
                    failed=1,
                    error_message=message,
                )
            except Exception as e:
                logger.error(
                    "Failed to send the failure of future %s to %s: %s",
                    future_id,
                    origin,
                    e,
                )

    def _quietly(self, action, what):
        """Run `action` and return its result; log an error and return None if it
        raises, so bookkeeping never stops a caller from hearing about its call."""
        try:
            return action()
        except Exception as e:
            logger.error("Could not %s: %s", what, e)
            return None

    def _retry_redis(self, action, what):
        """Run `action`, retrying for up to OUTAGE_WAIT_SECONDS while Redis cannot be
        reached or refuses it for a while (full, loading, read-only); then raise the
        last error. Other errors, such as a refused login or permission, are raised at
        once. A thread marked impatient, such as the metrics loop, tries once."""
        started = time.monotonic()
        delay = 0.5
        while True:
            try:
                return action()
            except _PASSING_REDIS_ERRORS as error:
                if (
                    isinstance(error, redis.AuthenticationError)
                    or is_impatient()
                    or time.monotonic() - started >= OUTAGE_WAIT_SECONDS
                ):
                    raise
                if delay == 0.5:
                    logger.warning(
                        "Redis did not store %s, retrying for up to %d s: %s",
                        what,
                        OUTAGE_WAIT_SECONDS,
                        error,
                    )
                time.sleep(delay)
                delay = min(delay * 2, 5)

    def _fail_waiting_questions(self, request_id):
        """Fail every question a finished request still waits on, so each agent that
        asked stops waiting and the request can be cleaned up. The questions are listed
        in the main Redis, and each failure goes to the replica that asked."""
        for future_id, address in request_end.take_waiting_questions(
            self.main_redis, request_id
        ):
            if address and address != self._my_address:
                self._send_failure_note(
                    address,
                    future_id,
                    request_id,
                    request_end.QUESTION_NOT_ANSWERED,
                    REQUEST_FINISHED,
                )
                continue
            # Asked here, or listed before questions named their replica.
            self._mark_future_failed(
                future_id,
                request_id,
                request_end.QUESTION_NOT_ANSWERED,
                error_name=REQUEST_FINISHED,
            )

    def _send_failure_note(self, address, future_id, request_id, message, error_name):
        """Tell the replica at `address`, in the background, that `future_id`, a call
        it waits on, failed with `message`. Its own record of the call is on its
        machine, so only the failure is sent. A replica that left for good gets none."""
        if address in self._gone:
            logger.info(
                "Not telling %s that future %s failed: the replica is gone.",
                address,
                future_id,
            )
            return
        self._failure_sender.submit(
            self._write_failure_note,
            address,
            future_id,
            request_id,
            message,
            error_name,
        )

    def _write_failure_note(self, address, future_id, request_id, message, error_name):
        """Send the failure _send_failure_note describes, each try within
        RESULT_SEND_TIMEOUT_SECONDS."""
        note = json.dumps(
            {
                "future_id": future_id,
                "request_id": request_id or "",
                "failed": 1,
                "error": message,
                "error_name": error_name,
                "finished_at": time.time_ns(),
            }
        )
        stub = self._get_remote_stub(address)
        try:
            call_with_retry(
                lambda: stub.WriteResult(
                    local_controller_pb2.JsonResponse(response=note),
                    timeout=RESULT_SEND_TIMEOUT_SECONDS,
                ),
                address,
            )
        except Exception as e:
            logger.error(
                "Could not tell %s that future %s failed: %s", address, future_id, e
            )

    def _waiting_question(self, future_id, args, parent):
        """The entry a question to the person gets in its request's waiting list, which
        the CanyonOS API lists and answers from: what it asks, when, until when the
        asker waits, the agent that asked, and the address of this replica, where its
        answer goes."""
        asked_at = time.time_ns() // 1_000_000
        waiting = {
            "future_id": future_id,
            "question": args["question"],
            "asked_at": asked_at,
            "address": self._my_address,
        }
        # The agent running the call the question came from, on this replica.
        asker = parent and self.redis.hget(f"future:{parent}", "service")
        if asker:
            waiting["agent"] = asker
        if args.get("timeout_seconds") is not None:
            waiting["expires_at"] = asked_at + args["timeout_seconds"] * 1000
        return waiting

    def _listed_question(self, request_id, future_id):
        """The entries of `request_id`'s waiting list for question `future_id`, as
        listed: more than one when the CanyonOS API put one back after a re-run had
        already listed it again."""
        entries = []
        for raw in self.main_redis.client.lrange(
            f"request:{request_id}:waiting", 0, -1
        ):
            raw = raw.decode("utf-8") if isinstance(raw, bytes) else raw
            try:
                if json.loads(raw).get("future_id") == future_id:
                    entries.append(raw)
            except (TypeError, ValueError, AttributeError):
                continue
        return entries

    def _hold_question(
        self,
        future_id,
        request_id,
        parent,
        function,
        args,
        created_at,
        consumer,
        rerun=False,
    ):
        """Keep a question an agent on this replica asks the person. Its record and
        the consumer its answer goes to, `consumer`, are in this replica's Redis. The
        question is listed in the main Redis, where the CanyonOS API reads and answers
        it. With `rerun`, a call running again after its replica was lost asks a
        question its earlier run asked: the listed one is taken over, so its answer
        comes here, and it keeps when it was asked and until when it waits."""
        # The asker's own record, so telemetry ties the answer written here to its request.
        record = {
            "id": future_id,
            "request_id": request_id,
            "parent": parent,
            "service": PERSON_AGENT_NAME,
            "method": function,
            "args": json.dumps(args),
            "created_at": created_at,
        }
        waiting = self._waiting_question(future_id, args, parent)
        earlier = self._listed_question(request_id, future_id) if rerun else []
        if earlier:
            first = json.loads(earlier[0])
            waiting["asked_at"] = first.get("asked_at", waiting["asked_at"])
            if first.get("expires_at") is not None:
                waiting["expires_at"] = first["expires_at"]
            logger.info(
                "Taking over question %s of request %s from %s",
                future_id,
                request_id,
                first.get("address"),
            )
        # The consumer goes in before the question is listed, so its answer or failure
        # always reaches the asker. A finished request takes no question.
        if (
            write_unless_locked(
                self.redis.client,
                request_id,
                ("HSET", f"future:{future_id}", record),
                ("SADD", f"request:{request_id}:futures", future_id),
                ("SADD", f"future:{future_id}:consumers", consumer),
            )
            is None
        ):
            return
        waiting_key = f"request:{request_id}:waiting"
        # One write, so no answer arrives between taking the old entry off and listing
        # this one. An answer that took the old entry first goes to its address.
        if (
            write_unless_locked(
                self.main_redis.client,
                request_id,
                *(("LREM", waiting_key, 0, raw) for raw in earlier),
                ("LPUSH", waiting_key, json.dumps(waiting)),
            )
            is None
        ):
            return
        if human_input.is_budget_question(waiting) and not earlier:
            event = {
                "request_id": request_id,
                "status": "waiting_for_approval",
                "question": human_input.question_view(waiting),
            }
            self.main_redis.client.publish(REQUEST_EVENTS_CHANNEL, json.dumps(event))
        # A question can arrive after its request finished; checking after listing it closes the race.
        root = self.main_redis.hgetall(
            f"future:{self.main_redis.get(f'request:{request_id}:future')}"
        )
        if root.get("result") or str(root.get("failed")) == "1":
            self._fail_waiting_questions(request_id)

    def _note_root_taken(self, future_id, request_id):
        """Record on a root call's record in the main Redis that this replica took it,
        with the start time of this process, so the Global Controller fails the call
        if this replica is lost before it finishes (request_end.why_lost)."""
        self._quietly(
            lambda: write_unless_locked(
                self.main_redis.client,
                request_id,
                (
                    "HSET",
                    f"future:{future_id}",
                    {
                        request_end.TAKEN_BY_FIELD: self._my_address,
                        request_end.TAKEN_STARTED_AT_FIELD: self._started_at,
                    },
                ),
            ),
            f"record that this replica took future {future_id}",
        )

    def _note_taken(self, future_id, request_id, parent, reruns):
        """Record on call `future_id`'s record in this machine's Redis that this
        replica took it, for a child call, and how many times it ran again, `reruns`.
        A run of its parent after the first follows the call here while this replica
        runs (_follow_running_call), and a drain that times out leaves it to run again
        only within its workflow's max_reruns (_may_run_again)."""
        fields = {}
        if parent:
            fields[request_end.TAKEN_BY_FIELD] = self._my_address
            fields[request_end.TAKEN_STARTED_AT_FIELD] = self._started_at or ""
        if reruns:
            fields["reruns"] = int(reruns)
        if not request_id or not fields:
            return
        self._quietly(
            lambda: write_unless_locked(
                self.redis.client, request_id, ("HSET", f"future:{future_id}", fields)
            ),
            f"record that this replica took future {future_id}",
        )

    def _follow_running_call(self, data):
        """Handle a call an earlier run of its parent made, which that run's Local
        Controller sent to another replica and which is still open. Returns False when
        it is to be sent: no replica took it yet. True otherwise: it finished meanwhile,
        or this controller follows it on the replica that took it, as it does the calls
        it sends, and gets its result as a consumer. When that replica is lost, the
        next check runs it again within its workflow's max_reruns, or fails it
        (_fail_calls_to_lost_replicas)."""
        future_id = data.get("future_id")
        request_id = data.get("request_id")
        key = f"future:{future_id}"
        record = self.redis.hgetall(key)
        if record.get("result") is not None or str(record.get("failed")) == "1":
            # Finished meanwhile: its caller reads the outcome.
            return True
        address = record.get(request_end.TAKEN_BY_FIELD)
        if not address:
            return False
        if (
            write_unless_locked(
                self.redis.client,
                request_id,
                ("SADD", f"{key}:consumers", self._my_address),
            )
            is None
        ):
            return True
        self._forwarded[future_id] = address
        self._taken_started_at[future_id] = (
            record.get(request_end.TAKEN_STARTED_AT_FIELD) or None
        )
        logger.info(
            "Following %s.%s (future=%s), which %s took",
            data.get("service"),
            data.get("function"),
            future_id,
            address,
        )
        # It may have finished before this controller became a consumer.
        if self.redis.hget(key, "result") is not None:
            self._fan_out_to_consumers(future_id, request_id, relay=False)
        return True

    def _root_ended(self, future_id, request_id):
        """Finish a request whose root call ended on this replica. On another machine,
        copy the root call's record to the main Redis, where the CanyonOS API reads
        it, unless the Global Controller ended the request there first. Then fail the
        questions the request still waits on."""
        if not future_id or not request_id:
            return
        if self.main_redis is not self.redis:

            def copy():
                if self.main_redis.hget(f"future:{future_id}", REQUEST_ENDED_FIELD):
                    return
                record = self.redis.hgetall(f"future:{future_id}")
                if record:
                    write_unless_locked(
                        self.main_redis.client,
                        request_id,
                        ("SADD", f"request:{request_id}:futures", future_id),
                        ("HSET", f"future:{future_id}", record),
                    )

            self._quietly(
                lambda: self._retry_redis(copy, f"the outcome of request {request_id}"),
                f"store the outcome of request {request_id} in the main Redis",
            )
        self._quietly(
            lambda: self._fail_waiting_questions(request_id),
            f"close the questions of request {request_id}",
        )

    def _process_request(self, data):
        """
        Route a request to the correct controller.

        Looks up the agent in the routing table. If the address matches
        this controller, execute locally. Otherwise, forward via gRPC.
        """
        agent_name = data.get("service")
        function = data.get("function")
        args = data.get("args", {})
        parent = data.get("parent")
        future_id = data.get("future_id")
        origin = data.get("origin")  # address of the LC that originated this request
        request_id = data.get("request_id")  # set by the CanyonOS API
        created_at = data.get("created_at")  # origin's true submission time
        baggage = data.get("baggage", {})

        # Scope LogHandler's breadcrumb capture to this future during routing.
        canyonos_context.set_current_future_id(future_id or "")

        # 1. Unpack context from baggage (or fall back to local Redis)
        context = self._request_context(data)
        if request_id and baggage.get("context") is not None:
            # Cache received context locally for downstream stubs
            write_unless_locked(
                self.redis.client,
                request_id,
                ("SET", f"request:{request_id}:context", json.dumps(context)),
            )

        # 2. Unpack affinities from baggage into local Redis Hash
        affinities = baggage.get("affinities", {})
        if request_id and affinities:
            write_unless_locked(
                self.redis.client,
                request_id,
                ("HSET", f"affinity:{request_id}", affinities),
            )

        if not agent_name or not function or not future_id:
            logger.error("Malformed request, missing required fields: %s", data)
            self._mark_future_failed(
                future_id,
                request_id,
                "Malformed request: missing service, function, or future_id",
                origin,
                error_name=MALFORMED_REQUEST,
            )
            return

        # A call an earlier run of its parent made, sent again by the parent's run after
        # it (future.Future._reuse): one that still runs on a live replica is followed,
        # not run twice.
        if (
            data.get("rerun")
            and parent
            and not data.get("route_to")
            and agent_name != PERSON_AGENT_NAME
            and self._follow_running_call(data)
        ):
            return

        # Honor a route_to pinned by the forwarding controller instead of re-resolving;
        # re-resolving at every hop lets stateless requests ping-pong between replicas.
        route_to = data.get("route_to")
        if route_to:
            address = route_to
        elif agent_name == PERSON_AGENT_NAME:
            # A question to the person: the replica that asks it keeps it.
            address = self._my_address
        elif not parent and agent_name in self.agent_files:
            # A root call the CanyonOS API sent to a replica of its agent runs there, so
            # the replica the API picked is the one that takes it.
            address = self._my_address
            if request_id and agent_name in self._stateful:
                write_unless_locked(
                    self.redis.client,
                    request_id,
                    ("HSET", f"affinity:{request_id}", agent_name, address),
                )
        else:
            address = self._resolve_address(agent_name, request_id)
            if not address:
                logger.error(
                    "No address found for agent '%s' in routing table.", agent_name
                )
                self._mark_future_failed(
                    future_id,
                    request_id,
                    f"No running replica of {agent_name} right now; all are starting, "
                    "restarting or being removed.",
                    origin,
                    error_name=NO_RUNNING_REPLICA,
                )
                return

        future_refs = _future_refs(data)
        # Each Future argument's id, by where it sits: `tests`, or `pr['tests']` inside one.
        future_args = {
            _arg_label(ref["path"]): _at_path(args, ref["path"]) for ref in future_refs
        }
        # Only the first hop's Redis holds the producer's record; later hops trust this check.
        if not route_to:
            for key, arg_future_id in future_args.items():
                if self.redis.hget(f"future:{arg_future_id}", "request_id") != (
                    request_id or ""
                ):
                    self._mark_future_failed(
                        future_id,
                        request_id,
                        f"Argument '{key}' of {agent_name}.{function} comes from a different request.",
                        origin,
                        error_name=INVALID_ARGUMENT,
                    )
                    return

        if address == self._my_address:
            # No agent code runs for a question: the person answers it.
            if agent_name == PERSON_AGENT_NAME:
                self._hold_question(
                    future_id,
                    request_id,
                    parent,
                    function,
                    args,
                    created_at,
                    origin or self._my_address,
                    rerun=bool(data.get("rerun")),
                )
                return
            # Execute records a root call the CanyonOS API sent here when it takes it
            # (_take_root_call). One another replica passed on is recorded here.
            if not parent and request_id and route_to:
                self._note_root_taken(future_id, request_id)
            self._note_taken(future_id, request_id, parent, data.get("reruns"))
            # This request's later calls are bound here, so a drain waits for it to finish.
            if request_id and agent_name in self._stateful:
                self.servicer.open_requests.add(request_id)
            submitted_at = time.time()
            call_args = (
                agent_name,
                function,
                args,
                future_id,
                origin,
                request_id,
                submitted_at,
                parent,
                created_at,
                future_refs,
                context.get("max_cost"),
                data.get("rerun") or "",
            )
            with self._executor_futures_lock:
                # A call made by a call running here goes first: _drain starts it even at the limit.
                (
                    self._agent_queue.appendleft
                    if parent and not origin
                    else self._agent_queue.append
                )(((future_id, origin, agent_name, function, request_id), call_args))
            self._drain()
        else:
            # Register the target as a consumer for any Future args
            # so results get pushed to its Redis via WriteResult.
            for key, value in future_args.items():
                future_key = f"future:{value}"
                write_unless_locked(
                    self.redis.client,
                    request_id,
                    ("SADD", f"{future_key}:consumers", address),
                )
                logger.info(
                    "Registered %s as consumer of future %s (arg '%s')",
                    address,
                    value,
                    key,
                )

                # Push the result now if the producer resolved the future before
                # this consumer registered, since _fan_out_to_consumers couldn't
                # have seen it.
                existing_result = self.redis.hget(future_key, "result")
                if existing_result is not None:
                    logger.info(
                        "Future %s already resolved, pushing value %s to %s",
                        value,
                        existing_result,
                        address,
                    )
                    self._send_result_callback(
                        address, value, request_id, existing_result
                    )

            # Build comprehensive outward baggage so the receiver gets all context and routing descisions
            outbound_baggage = {"context": context} if context else {}
            if request_id:
                all_affs = self.redis.hgetall(f"affinity:{request_id}")
                if all_affs:
                    outbound_baggage["affinities"] = all_affs

            if outbound_baggage:
                data["baggage"] = outbound_baggage

            # Note: We now rely on baggage["affinities"] heavily instead of `target_endpoint`.
            # We explicitly place the destined address into the affinities bag.
            if request_id and "affinities" not in data.get("baggage", {}):
                data.setdefault("baggage", {})["affinities"] = {agent_name: address}
            elif request_id:
                data["baggage"]["affinities"][agent_name] = address

            logger.info(
                "Forwarding %s.%s (future=%s) to %s",
                agent_name,
                function,
                future_id,
                address,
            )
            self._forward_request(address, data)

    def _drain(self):
        """Start calls waiting to run on this replica's agent, keeping at most the current
        limit running at once, oldest first; runs when a call arrives or finishes. A call
        made by a call running here starts past the limit, since its parent waits on it."""
        while True:
            with self._executor_futures_lock:
                if not self._agent_queue:
                    return
                call_info, call_args = self._agent_queue[0]
                # call_args[7] is the parent; no origin means a call on this replica made it.
                if len(self._executor_futures) >= self._max_workers and not (
                    call_args[7] and not call_info[1]
                ):
                    return
                self._agent_queue.popleft()
                executor_future = self._executor.submit(
                    self._execute_locally, *call_args
                )
                self._executor_futures[executor_future] = call_info
            executor_future.add_done_callback(self._forget_executor_future)

    def set_max_workers(self, max_workers):
        """Change how many calls this replica's agent runs at once, without a restart.
        Raising it starts waiting calls right away; lowering it lets running calls
        finish and holds new ones back until fewer than the new limit are running."""
        with self._executor_futures_lock:
            self._max_workers = max_workers
        self._drain()

    def _result_timeout(self, agent_name):
        """How long a call to `agent_name` waits on another call's result, in running
        time: its workflow's max running time plus RESULT_WAIT_MARGIN_SECONDS."""
        return (
            governance.workflow_limit(
                self.redis.client,
                governance.MAX_RUNNING_SECONDS_KEY,
                agent_name.split(".", 1)[0],
                governance.DEFAULT_MAX_RUNNING_SECONDS,
            )
            + RESULT_WAIT_MARGIN_SECONDS
        )

    def _resolve_future_args(self, args, future_args, request_id, timeout):
        """
        Replace each Future in the args with its result, waiting for it
        (wait_for_result) up to `timeout` seconds of running time, as the type its
        function declares. `future_args` lists each one as a top-level argument name
        or as a reference from _future_refs, whose value at that path is the Future's
        id. Other args pass through.
        """
        resolved = dict(args)
        copied = set()
        for ref in future_args:
            if isinstance(ref, str):
                ref = {"path": [ref]}
            path, label = ref["path"], _arg_label(ref["path"])
            # Copy an argument before changing a Future inside it, never the caller's.
            if len(path) > 1 and path[0] not in copied:
                resolved[path[0]] = json.loads(json.dumps(resolved[path[0]]))
                copied.add(path[0])
            holder = _at_path(resolved, path[:-1])
            future_id = holder[path[-1]]
            logger.info(
                "Arg '%s' is Future %s, waiting for result...", label, future_id
            )
            try:
                text = wait_for_result(
                    self.redis, future_id, request_id, timeout, running_time=True
                )
            except TimeoutError:
                # Another machine's Redis has no record of a producer that ran elsewhere.
                producer = self.redis.hgetall(f"future:{future_id}")
                source = (
                    f" from {producer['service']}.{producer['method']}"
                    if producer
                    else ""
                )
                raise TimeoutError(
                    f"Timed out after {timeout}s of running time waiting for argument '{label}'{source}."
                ) from None
            holder[path[-1]] = convert_result(text, ref.get("returns"))
            logger.info("Future %s resolved for arg '%s'", future_id, label)
        return resolved

    def _execute_locally(
        self,
        agent_name,
        function,
        args,
        future_id,
        origin=None,
        request_id=None,
        submitted_at=None,
        parent=None,
        created_at=None,
        future_args=(),
        max_cost=None,
        rerun="",
    ):
        """Execute a request on the local agent and write the result to Redis. With
        `rerun`, the token of this run, the call runs again after its replica was lost,
        and reuses the calls its earlier run made (future.Future).

        A root call, one with no parent, waits on any Futures in the returned value,
        stores a non-dict result as {"value": ...}, and marks the request finished.
        """
        is_root = not parent
        wall_start = time.time()
        thread_cpu_start = time.thread_time()

        # Write a complete, self-contained execution record for this step entirely
        # to this machine's own Redis.
        initial_fields = {
            "id": future_id,
            "request_id": request_id or "",
            "parent": parent or "",
            "service": agent_name,
            "method": function,
            "args": json.dumps(args),
            "failed": 0,
            "error": "",
        }

        if created_at is not None:
            initial_fields["created_at"] = created_at
        if future_args:
            initial_fields["uses"] = json.dumps(
                [_at_path(args, ref["path"]) for ref in future_args]
            )
        commands = [("HSET", f"future:{future_id}", initial_fields)]
        if request_id:
            commands.append(("SADD", f"request:{request_id}:futures", future_id))
        try:
            written = self._retry_redis(
                lambda: write_unless_locked(self.redis.client, request_id, *commands),
                f"the start of future {future_id}",
            )
        except redis.RedisError as error:
            # Without this record the call can't run. Its caller gets the reason
            # instead of waiting until its timeout.
            logger.error(
                "Not running %s.%s (future=%s): %s",
                agent_name,
                function,
                future_id,
                error,
            )
            self._mark_future_failed(
                future_id,
                request_id,
                AgentCallError(_store_refusal_text("input", error)),
                origin,
                log_entry=False,
            )
            return
        if written is None:
            logger.warning(
                "Not running %s.%s (future=%s): request %s already finished",
                agent_name,
                function,
                future_id,
                request_id,
            )
            return
        if request_id:
            canyonos_context.set_request_id(request_id)
        canyonos_context.set_current_future_id(future_id)
        canyonos_context.set_current_function(function)
        canyonos_context.set_current_agent(agent_name)
        canyonos_context.set_current_metrics_key(self._metrics_key)
        canyonos_context.set_max_cost(max_cost)
        canyonos_context.set_rerun(rerun)
        agent = self.agents.get(agent_name)
        if agent is None:
            logger.error("No agent loaded, cannot execute %s.%s", agent_name, function)
            self._mark_future_failed(
                future_id,
                request_id,
                "No agent loaded",
                origin,
                error_name=NO_AGENT_LOADED,
            )
            return

        method = getattr(agent, function, None)
        if method is None:
            logger.error("Agent %s has no method '%s'", agent_name, function)
            self._mark_future_failed(
                future_id,
                request_id,
                f"Agent {agent_name} has no method '{function}'",
                origin,
                error_name=UNKNOWN_METHOD,
            )
            return

        self.redis.hincrby(self._metrics_key, "canyonos.agent.requests", 1)

        succeeded = False
        started = False
        serialized = None
        failure = None
        try:
            # Resolve any Future IDs in the args before executing
            result_timeout = self._result_timeout(agent_name)
            args = self._resolve_future_args(
                args, future_args, request_id, result_timeout
            )
            # Once its arguments resolved, so the reviewer sees what the call runs with.
            gate = governance.review_for(self._rules, agent_name)
            if request_id and gate is not None:
                logger.info(
                    "Asking %s to review %s.%s (future=%s)",
                    gate["reviewers"],
                    agent_name,
                    function,
                    future_id,
                )
                human_input.review(
                    agent_name,
                    function,
                    args,
                    gate["reviewers"],
                    gate["timeout_seconds"],
                )

            logger.info(
                "Executing %s.%s (future=%s) locally", agent_name, function, future_id
            )
            started = True
            returned = result = method(**args)
            if is_root:
                returned = result = _resolved(result, result_timeout)
                if not isinstance(result, dict):
                    result = {"value": result}

            # Serialize the result
            if isinstance(result, (dict, list)):
                try:
                    serialized = json.dumps(result)
                except TypeError as error:
                    # Only on failure: name the top-level key or index that can't be converted.
                    reason = f"{error}."
                    is_dict = isinstance(result, dict)
                    # A wrapped non-dict return has no key of its own to name.
                    if result is returned:
                        for key, value in (
                            result.items() if is_dict else enumerate(result)
                        ):
                            try:
                                json.dumps(value)
                            except TypeError as value_error:
                                place = f"key '{key}'" if is_dict else f"index {key}"
                                reason = f"{value_error} (at {place})."
                                break
                    raise TypeError(
                        f"its return value can't be converted to JSON: {reason}"
                    ) from None
            else:
                serialized = str(result)

            if future_id in self._cut_off:
                return
            # The Global Controller ended the request: its failure stays the outcome.
            if is_root and self.main_redis.hget(
                f"future:{future_id}", REQUEST_ENDED_FIELD
            ):
                logger.info(
                    "Not storing the result of %s.%s: request %s already ended",
                    agent_name,
                    function,
                    request_id,
                )
                return
            # Write result to local Redis. A Redis that is out or full gets
            # OUTAGE_WAIT_SECONDS, as a failure does. When the Global Controller ended
            # the request, its failure stays the outcome: checked in the same step.
            try:
                written = self._retry_redis(
                    lambda: write_unless_locked(
                        self.redis.client,
                        request_id,
                        # Its kept model responses served only a run after this one
                        # (llm_gateway/replay.py): with its result, none will come.
                        ("DEL", f"future:{future_id}:model"),
                        (
                            "HSET",
                            f"future:{future_id}",
                            "result",
                            serialized,
                            "failed",
                            0,
                        ),
                        unless_ended=f"future:{future_id}" if is_root else None,
                    ),
                    f"the result of future {future_id}",
                )
            except redis.RedisError as store_error:
                raise ResultNotStored(store_error) from None
            if written == REQUEST_ENDED_REPLY:
                logger.info(
                    "Not storing the result of %s.%s: request %s already ended",
                    agent_name,
                    function,
                    request_id,
                )
                return
            if written is None:
                # Cleanup locked the request while the call ran: nothing was stored.
                logger.warning(
                    "Dropped the result of %s.%s (future=%s): request %s already finished",
                    agent_name,
                    function,
                    future_id,
                    request_id,
                )
                self._quietly(
                    lambda: count_dropped(
                        self.redis.client, self._metrics_key, request_id, future_id
                    ),
                    "count a dropped result",
                )
                failure = ResultDropped()
            else:
                succeeded = True

                # Push the result to any consumers registered on this machine.
                self._fan_out_to_consumers(future_id, request_id, result=serialized)

                logger.info(
                    "Completed %s.%s (future=%s) -> %s",
                    agent_name,
                    function,
                    future_id,
                    serialized,
                )
        except Exception as e:
            logger.error("Failed to execute %s.%s: %s", agent_name, function, e)

            # Keep only the agent's own frames in the logged traceback.
            kept, tb = [], e.__traceback__
            while tb is not None:
                if tb.tb_frame.f_code.co_filename not in CANYONOS_FILES:
                    kept.append(tb)
                tb = tb.tb_next
            for earlier, later in zip(kept, kept[1:] + [None]):
                earlier.tb_next = later
            e.__traceback__ = kept[0] if kept else None
            failure = e
        finally:
            # Its call numbers matter only while it runs (future.call_id).
            forget_calls_of(future_id)
            wall_end = time.time_ns()
            wall_duration = max(wall_end / 1e9 - wall_start, 0.0)
            cpu_seconds = max(time.thread_time() - thread_cpu_start, 0.0)
            cpu_percent = (
                (cpu_seconds / wall_duration * 100.0) if wall_duration else 0.0
            )
            gpu_percent = read_gpu_percent()
            queue_time = (
                max(wall_start - submitted_at, 0.0)
                if submitted_at is not None
                else None
            )

            final = {
                "finished_at": wall_end,
                "cpu_resource": cpu_percent,
                "gpu_resource": gpu_percent,
                "agent": self.replica_id,
                **({"queue_time": queue_time} if queue_time is not None else {}),
            }
            if failure is None:
                self._quietly(
                    lambda: write_unless_locked(
                        self.redis.client,
                        request_id,
                        ("HSET", f"future:{future_id}", final),
                    ),
                    f"store the final numbers of future {future_id}",
                )
            elif isinstance(failure, human_input.ReviewRefused):
                # The reviewer's decision, not the agent's failure: the call never ran.
                self._mark_future_failed(
                    future_id,
                    request_id,
                    failure.message,
                    error_name=failure.error_name,
                    final=final,
                )
            elif isinstance(failure, ResultDropped):
                # Not the agent's failure. Its caller, if still waiting, gets the error.
                self._mark_future_failed(
                    future_id,
                    request_id,
                    failure,
                    error_name=REQUEST_FINISHED,
                    log_entry=False,
                    final=final,
                )
            else:
                # A call whose arguments never arrived, or that only passed on a called agent's failure, is not this agent's failure.
                own_failure = started and not isinstance(failure, AgentCallError)
                # One write, so telemetry never reads a failed call without its final numbers.
                self._mark_future_failed(
                    future_id, request_id, failure, log_entry=own_failure, final=final
                )
                if own_failure:
                    self._quietly(
                        lambda: self.redis.hincrby(
                            self._metrics_key, "canyonos.agent.failures", 1
                        ),
                        "count a failure",
                    )

            def count_call():
                self.redis.hincrby(
                    self._metrics_key, "canyonos.agent.requests.completed", 1
                )
                self.redis.hincrby(
                    self._metrics_key, "execution_ms_total", round(wall_duration * 1000)
                )
                if queue_time is not None:
                    self.redis.hincrby(
                        self._metrics_key,
                        "queue_time_ms_total",
                        round(queue_time * 1000),
                    )

            self._quietly(count_call, "store the call's metrics")

            # Send the completion callback only now that every final metric
            # has been written, so the snapshot sent to origin is complete.
            if origin and origin != self._my_address and future_id not in self._cut_off:
                if succeeded:
                    self._send_result_callback(
                        origin,
                        future_id,
                        request_id,
                        result=serialized,
                        failed=0,
                        error_message="",
                    )
                else:
                    error_message = self._quietly(
                        lambda: self.redis.hget(f"future:{future_id}", "error"),
                        f"read the error of future {future_id}",
                    )
                    self._send_result_callback(
                        origin,
                        future_id,
                        request_id,
                        failed=1,
                        error_message=error_message or str(failure),
                    )

            if is_root:
                self._quietly(
                    lambda: self._retry_redis(
                        lambda: self.redis.sadd("request:completed", request_id),
                        f"the end of request {request_id}",
                    ),
                    f"store the end of request {request_id}",
                )
                # A failure ended it in _mark_future_failed.
                if failure is None:
                    self._root_ended(future_id, request_id)

            canyonos_context.set_current_future_id(parent or "")

    # ------------------------------------------------------------------ #
    #  Request forwarding                                                  #
    # ------------------------------------------------------------------ #

    def _get_remote_stub(self, address):
        """Get or create a cached gRPC stub for a remote controller."""
        with self._remote_stubs_lock:
            if address not in self._remote_stubs:
                self._remote_channels[address] = open_channel(address)
                self._remote_stubs[address] = (
                    local_controller_pb2_grpc.LocalControllerStub(
                        self._remote_channels[address]
                    )
                )
                logger.info(
                    "Created gRPC connection to remote controller at %s", address
                )
            return self._remote_stubs[address]

    def _forward_request(self, address, data):
        """Send a request to a remote controller without waiting for its answer, so a
        slow or dead replica never holds up the next request."""
        # Tag the request with our address so the remote LC can call back
        data["origin"] = self._my_address
        # Pin the routing decision so the destination executes the request
        # instead of re-resolving it (which would let stateless requests
        # ping-pong between replicas).
        data["route_to"] = address
        self._forwarded[data.get("future_id")] = address
        self._taken_started_at.pop(data.get("future_id"), None)
        request = local_controller_pb2.JsonResponse(response=json.dumps(data))
        call = self._get_remote_stub(address).Execute.future(
            request, timeout=FORWARD_TIMEOUT_SECONDS
        )
        # Before the callback is added, since it may run at once and count it back down.
        self._count_unsent(1)
        call.add_done_callback(lambda done: self._on_forwarded(done, address, data))

    def _count_unsent(self, change):
        """Adjust the count of forwards this replica sent on that their target has not
        taken yet, which a drain waits for."""
        with self._unsent_lock:
            self._unsent += change

    def _resend(self, payload):
        """Put a forward back on the request queue once its backoff is over, unless its
        call settled meanwhile."""
        if json.loads(payload).get("future_id") in self._forwarded:
            self.request_queue.put(payload)
        self._count_unsent(-1)

    def _on_forwarded(self, call, address, data):
        """When the replica was unreachable or did not answer in time, mark it down and
        put the request back on the request queue; any other failure, or running out
        of retries, fails the request."""
        error = call.exception()
        if error is None:
            started_at = dict(call.trailing_metadata() or ()).get(STARTED_AT_METADATA)
            if started_at:
                self._note_started_at(address, started_at)
            if self._forwarded.get(data.get("future_id")) == address:
                self._taken_started_at[data.get("future_id")] = started_at
            self._count_unsent(-1)
            return
        retries = data.get("retries", 0) + 1
        no_answer = error.code() in (
            grpc.StatusCode.UNAVAILABLE,
            grpc.StatusCode.DEADLINE_EXCEEDED,
        )
        if not no_answer or retries > FORWARD_RETRIES:
            logger.error("Failed to forward request to %s: %s", address, error)
            reason = error.details()
            if no_answer:
                replicas = len(self._routing.get(data.get("service")) or [])
                reason = f"it didn't answer in time ({retries} tries across its {replicas} replica(s))"
            self._mark_future_failed(
                data.get("future_id"),
                data.get("request_id"),
                f"Could not send the call to {data.get('service')}.{data.get('function')}: {reason}",
                error_name=SEND_FAILED,
            )
            self._count_unsent(-1)
            return
        self._down_until[address] = time.monotonic() + REPLICA_DOWN_SECONDS
        if data.get("future_id") not in self._forwarded:
            # Settled meanwhile, by its result or as lost: nothing left to send.
            self._count_unsent(-1)
            return
        data["retries"] = retries
        if error.code() == grpc.StatusCode.UNAVAILABLE or address in self._gone:
            # Never reached, or its replica is gone, so routing picks again; a timed-out
            # one may have queued it, and its duplicate check drops a resend.
            data.pop("route_to")
        logger.warning(
            "Forwarding a request to %s failed (%s); queueing it again.",
            address,
            error.code().name,
        )
        # The first retry goes out at once; later ones back off so a replica being
        # replaced has time to come up.
        payload = json.dumps(data)
        if retries == 1:
            self.request_queue.put(payload)
            self._count_unsent(-1)
            return
        # Stays counted until _resend puts it back on the queue.
        retry = threading.Timer(
            min(0.5 * 2 ** (retries - 2), 8), self._resend, [payload]
        )
        retry.name = f"forward-retry-{data.get('future_id')}"
        retry.daemon = True
        retry.start()

    def _send_result_callback(
        self, origin, future_id, request_id, result=None, failed=0, error_message=""
    ):
        """Send the future's full Redis hash, with its request id, to the originating
        controller."""
        if not result:
            logger.warning(
                "Agent '%s' is sending an empty/None result for future %s to origin %s, result: %s",
                self.agent_name,
                future_id,
                origin,
                result,
            )

        stub = self._get_remote_stub(origin)
        # Without the record, the caller still gets the outcome.
        snapshot = (
            self._quietly(
                lambda: self.redis.hgetall(f"future:{future_id}"),
                f"read future {future_id}",
            )
            or {}
        )
        snapshot.update(
            {
                "future_id": future_id,
                "request_id": request_id or "",
                "failed": int(bool(failed)),
                "error": str(error_message or ""),
            }
        )
        # An absent result means not finished, so a failure must not send one.
        if result is not None:
            snapshot["result"] = result
        payload = json.dumps(snapshot)
        logger.info("Payload: Future %s,Sent %s ", future_id, payload)
        request = local_controller_pb2.JsonResponse(response=payload)
        try:
            call_with_retry(
                lambda: stub.WriteResult(request, timeout=RESULT_SEND_TIMEOUT_SECONDS),
                origin,
            )
            logger.info(
                "Sent result callback to %s for future %s, result %s",
                origin,
                future_id,
                result,
            )

        except Exception as e:
            logger.error("Failed to send result callback to %s: %s", origin, e)
            # Otherwise marking it failed sends to the same unreachable consumer again.
            self._quietly(
                lambda: self.redis.srem(f"future:{future_id}:consumers", origin),
                f"remove a consumer of future {future_id}",
            )
            # A failed call keeps its own error; only an undeliverable result becomes one.
            if not failed:
                reason = e.details() if isinstance(e, grpc.Call) else e
                error_message = (
                    f"Could not send the result of {snapshot.get('service')}."
                    f"{snapshot.get('method')} back to its caller: {reason}"
                )
                self._mark_future_failed(
                    future_id,
                    request_id,
                    error_message,
                    error_name=RESULT_NOT_DELIVERED,
                )
            # One plain try with a small note, since the full hash may be over gRPC's size limit.
            note = json.dumps(
                {
                    "future_id": future_id,
                    "request_id": request_id or "",
                    "failed": 1,
                    "error": error_message,
                }
            )
            try:
                stub.WriteResult(
                    local_controller_pb2.JsonResponse(response=note),
                    timeout=RESULT_SEND_TIMEOUT_SECONDS,
                )
            except Exception as note_error:
                logger.error(
                    "Could not tell %s that future %s failed: %s",
                    origin,
                    future_id,
                    note_error,
                )

    def _fail_calls_to_lost_replicas(self):
        """Fail every call a replica took and can no longer finish
        (request_end.why_lost), so its caller gets an error instead of waiting. A call
        that replica never took is left to _on_forwarded, which routes it again."""
        # Not routing_table:addresses, which drops a draining replica whose calls still finish.
        published = self.redis.hgetall(ROUTING_REPLICAS_KEY)
        if not published:
            # Nothing has published the table (every writer lists each agent, even one
            # with no replica): failing every call as gone would be the wrong answer.
            self._gone = set()
            self._gone_from_routing.reset()
            return
        known = {
            address
            for addresses in published.values()
            for address in json.loads(addresses)
        }
        forwarded = list(self._forwarded.items())
        with self._remote_stubs_lock:
            connected = set(self._remote_stubs)
        heartbeats = request_end.heartbeats(
            self.redis.client, {address for _, address in forwarded} | connected
        )
        for address, (started_at, _) in heartbeats.items():
            self._note_started_at(address, started_at)
        # A replica whose heartbeat is in another machine's Redis has none here and is
        # judged by the table alone.
        missing = {address for _, address in forwarded if address not in known}
        self._gone = self._gone_from_routing.update(
            missing,
            {address: heartbeats.get(address, (None, None))[1] for address in missing},
            {address: self._redis_reachable_since for address in missing},
            self._metrics_interval,
        )
        stale_before = time.time() - HEARTBEAT_MISSED_LIMIT * self._metrics_interval
        reachable_since = self._redis_reachable_since or time.time()
        for future_id, address in forwarded:
            if future_id not in self._taken_started_at:
                # Not taken yet: _on_forwarded routes it again.
                continue
            started_at, observed_at = heartbeats.get(address, (None, None))
            if observed_at is not None:
                # Time Redis was down doesn't count: no replica could report then.
                observed_at = max(observed_at, reachable_since)
            why = request_end.why_lost(
                address in self._gone,
                self._taken_started_at.get(future_id),
                (started_at, observed_at),
                stale_before,
            )
            if why is None:
                continue
            call = self.redis.hgetall(f"future:{future_id}")
            if self._rerun_lost_call(future_id, call, why, address):
                continue
            # Out of the forwards now, so the next pass does not fail it again.
            self._forwarded.pop(future_id, None)
            self._taken_started_at.pop(future_id, None)
            logger.warning("Failing %s: %s at %s.", future_id, why, address)
            self._fail_in_background(self._fail_lost_call, future_id, why)

    def _fail_lost_call(self, future_id, why):
        """Fail the call `future_id` a lost replica took, saying `why`."""
        call = self.redis.hgetall(f"future:{future_id}")
        self._mark_future_failed(
            future_id,
            call.get("request_id"),
            request_end.stopped_message(call.get("service"), call.get("method"), why),
            error_name=REPLICA_REMOVED_ERROR,
        )

    def _fail_in_background(self, fail, *args, **kwargs):
        """Run `fail` on a FAILURE_SENDERS thread, not the heartbeat loop: it writes to
        Redis and sends to callers, each of which may wait out an outage."""

        def run():
            try:
                fail(*args, **kwargs)
            except Exception as e:
                logger.error("Could not fail a call: %s", e)

        self._failure_sender.submit(run)

    def _rerun_lost_call(self, future_id, call, why, address):
        """Send `call`, which the replica at `address` took and can no longer finish
        (`why`), to another replica, when its workflow's `max_reruns` allows one more
        run. It runs again from the start and reuses the calls its earlier run made
        (future.Future). Returns whether it was sent again; False leaves it to fail."""
        agent_name = call.get("service") or ""
        workflow = agent_name.split(".", 1)[0]
        max_reruns = governance.workflow_limit(
            self.redis.client, governance.MAX_RERUNS_KEY, workflow, 0
        )
        reruns = int(call.get("reruns") or 0)
        request_id = call.get("request_id")
        if (
            reruns >= max_reruns
            or not call.get("args")
            or not request_id
            # Its state stayed on the lost replica (docs: stateful agents).
            or agent_name in self._stateful
        ):
            return False
        if not self._replica_up(agent_name, address, future_id):
            # The next pass tries again, until the request's time limit ends it, as
            # for a root call (lost_root_calls).
            logger.info(
                "No replica of %s is up to run %s again; trying next pass.",
                agent_name,
                future_id,
            )
            return True
        if (
            write_unless_locked(
                self.redis.client,
                request_id,
                ("HINCRBY", f"future:{future_id}", "reruns", 1),
                (
                    "HDEL",
                    f"future:{future_id}",
                    request_end.TAKEN_BY_FIELD,
                    request_end.TAKEN_STARTED_AT_FIELD,
                ),
            )
            is None
        ):
            return False
        future_refs = json.loads(call.get("future_refs") or "[]")
        data = {
            "future_id": future_id,
            "request_id": request_id,
            "parent": call.get("parent") or "",
            "service": agent_name,
            "function": call.get("method"),
            "args": json.loads(call["args"]),
            "future_args": [
                ref["path"][0] for ref in future_refs if len(ref["path"]) == 1
            ],
            "future_refs": future_refs,
            "created_at": call.get("created_at"),
            # A token of its own, so a replica that kept its address takes it again.
            "rerun": secrets.token_hex(4),
            # Recorded where it runs, so a drain there knows how many runs it had.
            "reruns": reruns + 1,
        }
        self._forwarded.pop(future_id, None)
        self._taken_started_at.pop(future_id, None)
        # Routing picks another replica: the lost one is skipped while it is down.
        self._down_until[address] = time.monotonic() + REPLICA_DOWN_SECONDS
        logger.warning(
            "Running %s.%s (future=%s) again, run %d of %d: %s at %s.",
            agent_name,
            call.get("method"),
            future_id,
            reruns + 2,
            max_reruns + 1,
            why,
            address,
        )
        self.request_queue.put(json.dumps(data))
        return True

    def _replica_up(self, agent_name, lost_address, future_id):
        """Whether a replica of `agent_name` can take call `future_id` again: one other
        than `lost_address`, the replica that was lost, or a new process at that same
        address, as when a container restarts in place."""
        self._load_routing()
        addresses = self._routing.get(agent_name) or []
        if any(address != lost_address for address in addresses):
            return True
        if lost_address not in addresses:
            return False
        started_at, observed_at = request_end.heartbeats(
            self.redis.client, {lost_address}
        ).get(lost_address, (None, None))
        stale_before = time.time() - HEARTBEAT_MISSED_LIMIT * self._metrics_interval
        return (
            started_at is not None
            and started_at != self._taken_started_at.get(future_id)
            and observed_at is not None
            and observed_at >= stale_before
        )

    def _note_started_at(self, address, started_at):
        """Record the start time of the process at `address`, retiring the channel to
        it when that changed: the replica restarted."""
        previous = self._started_at_seen.get(address)
        self._started_at_seen[address] = started_at
        if previous is None or previous == started_at:
            return
        logger.info("The replica at %s restarted; reconnecting to it.", address)
        self._retire_channel(address)

    def _retire_channel(self, address):
        """Drop the cached channel to `address`, so the next call opens a new one, which
        looks up the address again (a recreated pod has a new IP)."""
        with self._remote_stubs_lock:
            self._remote_stubs.pop(address, None)
            channel = self._remote_channels.pop(address, None)
        if channel is not None:
            # Not at once: calls still on the old channel finish first.
            closer = threading.Timer(RETIRED_CHANNEL_CLOSE_SECONDS, channel.close)
            closer.daemon = True
            closer.start()

    def _fan_out_to_consumers(
        self, future_id, request_id, result=None, failed=0, error_message="", relay=True
    ):
        """Push a completed future (result or failure) to every address registered
        as a consumer on THIS machine's Redis.

        Called at every site that writes a terminal value for a future -- local
        production (_execute_locally), failure (_mark_future_failed), and remote
        arrival (WriteResult) -- so propagation is event-driven and never depends
        on anyone calling Future.value(). Whichever machine holds the consumer set is
        always either the producer or the origin, so one of those sites fires; the
        value then re-fans-out at each machine it lands on, walking the graph.

        A redundant push (e.g. racing the immediate push in _process_request) just
        re-writes the same value. WriteResult passes `relay=False` for a value this
        machine's Redis already held: it wakes this process's waiters but is not sent
        on again, since every consumer in that Redis was sent it when it arrived.
        """
        if not future_id:
            return
        # Code in this process waiting on the value (wait_for_result) wakes at once.
        notify_result(future_id)
        self._forwarded.pop(future_id, None)
        self._taken_started_at.pop(future_id, None)
        if not relay:
            return
        for address in self.redis.smembers(f"future:{future_id}:consumers"):
            if address and address != self._my_address:
                self._send_result_callback(
                    address,
                    future_id,
                    request_id,
                    result=result,
                    failed=failed,
                    error_message=error_message,
                )

    # ------------------------------------------------------------------ #
    #  Shutdown                                                            #
    # ------------------------------------------------------------------ #

    def _fail_unfinished(self):
        """Fail every call still running or queued here, so its caller gets an error
        instead of waiting on a replica that is about to be removed."""
        with self._executor_futures_lock:
            unfinished = list(self._executor_futures.values())
            unfinished += [call_info for call_info, _ in self._agent_queue]
        while True:
            try:
                raw = self.request_queue.get_nowait()
            except queue.Empty:
                break
            # Taken and never run: done, for the queue's count of pending requests.
            self.request_queue.task_done()
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            unfinished.append(
                (
                    data.get("future_id"),
                    data.get("origin"),
                    data.get("service"),
                    data.get("function"),
                    data.get("request_id"),
                )
            )
        self._cut_off.update(future_id for future_id, *_ in unfinished)
        for future_id, origin, agent_name, function, request_id in unfinished:
            if self._may_run_again(future_id, agent_name, request_id):
                # Its caller, or the Global Controller for a root call, sees this
                # replica gone and sends it to another one (_rerun_lost_call).
                logger.warning(
                    "Leaving %s to run again on another replica: its replica's drain "
                    "timed out.",
                    future_id,
                )
                continue
            logger.warning("Failing %s: its replica's drain timed out.", future_id)
            self._fail_in_background(
                self._mark_future_failed,
                future_id,
                request_id,
                f"{agent_name}.{function} stopped before it finished: its replica "
                "was removed (scaled down or replaced).",
                origin,
                error_name=REPLICA_REMOVED_ERROR,
            )

    def _may_run_again(self, future_id, agent_name, request_id):
        """Whether call `future_id` may run again on another replica: its workflow's
        `max_reruns` allows one more run than it has had."""
        if not request_id or not agent_name or agent_name == PERSON_AGENT_NAME:
            return False
        try:
            max_reruns = governance.workflow_limit(
                self.redis.client,
                governance.MAX_RERUNS_KEY,
                agent_name.split(".", 1)[0],
                0,
            )
            reruns = int(self.redis.hget(f"future:{future_id}", "reruns") or 0)
        except Exception as e:
            logger.warning("Could not tell whether %s may run again: %s", future_id, e)
            return False
        return reruns < max_reruns

    def _forget_executor_future(self, executor_future):
        """When a call on this replica's agent finishes, free its slot, stop waiting on
        it at shutdown, and start the next waiting call."""
        with self._executor_futures_lock:
            call_info = self._executor_futures.pop(executor_future, None)
        # The pool keeps an error raised past _execute_locally to itself; log it.
        if not executor_future.cancelled() and executor_future.exception():
            logger.error(
                "Call %s ended with an error CanyonOS did not handle: %r",
                call_info[0] if call_info else "?",
                executor_future.exception(),
            )
        self._drain()

    def stop(self):
        """Gracefully shut down the server."""
        logger.info("Shutting down local controller...")
        self._metrics_stop_event.set()
        self._metrics_thread.join(timeout=2)
        with self._executor_futures_lock:
            self._agent_queue.clear()
        self._executor.shutdown(wait=False, cancel_futures=True)
        with self._executor_futures_lock:
            outstanding = dict(self._executor_futures)
        if outstanding:
            _, unfinished = wait(outstanding, timeout=EXECUTOR_SHUTDOWN_TIMEOUT_SECONDS)
            if unfinished:
                future_ids = sorted(
                    str(outstanding[future][0]) for future in unfinished
                )
                logger.warning(
                    "Executor shutdown timed out with requests still running: %s",
                    ", ".join(future_ids),
                )
        self.mark_stopped()
        if self._log_handler is not None:
            logging.getLogger().removeHandler(self._log_handler)
        self.server.stop(0)
        stop_health_server(self._health_server)


def main():
    """Run this replica's Local Controller on `--port` until it is interrupted, or until
    the drain SIGTERM starts is over; a controller that stops on an error is marked
    failed."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=50051)
    controller = LocalController(port=parser.parse_args().port)
    grace_seconds = shutdown_grace_seconds()
    # SIGTERM, the standard request to stop, starts the reconciler's drain.
    signal.signal(
        signal.SIGTERM,
        lambda signum, frame: controller.drain_until(time.time() + grace_seconds),
    )
    try:
        controller.run()
    except BaseException as e:
        controller.mark_failed(f"The replica stopped on an error: {e!r}"[:500])
        raise


if __name__ == "__main__":
    main()
