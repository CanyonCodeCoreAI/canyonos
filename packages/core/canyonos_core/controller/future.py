# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The Future that every agent function call returns in place of its result."""

import ast
from contextlib import nullcontext
import asyncio
import hashlib
import time
import json
import secrets
import os
import logging
import threading
import weakref

import grpc
import redis

try:
    import canyonos_core.controller.canyonos_context as canyonos_context
except ImportError:
    import canyonos_context

try:
    from canyonos_core.controller.utils.grpc_options import (
        call_with_retry,
        open_channel,
    )
except ImportError:
    from grpc_options import call_with_retry, open_channel

try:
    from canyonos_core.controller.utils.log_entry import (
        build_failure_entry,
        log_commands,
    )
except ImportError:
    from log_entry import build_failure_entry, log_commands
from canyonos_shared.endpoint import PERSON_AGENT_NAME
from canyonos_shared.failure_codes import (
    NO_RUNNING_REPLICA,
    REPLICA_REMOVED_ERROR,
    SEND_FAILED,
)

try:
    from canyonos_core.controller import governance
except ImportError:
    import canyonos_governance as governance

try:
    from canyonos_core.controller.utils import request_end
except ImportError:
    import canyonos_request_end as request_end

# How often a wait reads Redis anyway, for a value written by another process. A value
# this process's local controller writes wakes it at once (notify_result).
RESULT_RECHECK_SECONDS = 1.0
# How often a wait that counts running time reads its request's clock.
CLOCK_RECHECK_SECONDS = 30.0

# future_id -> one Event per call in this process waiting on it.
_result_waiters = {}
_result_waiters_lock = threading.Lock()


def notify_result(future_id):
    """Wake every wait in this process on `future_id`. The local controller calls it
    wherever it writes a future's result or failure."""
    with _result_waiters_lock:
        waiters = list(_result_waiters.get(future_id, ()))
    for arrived in waiters:
        arrived.set()


class AgentCallError(RuntimeError):
    """Raised when a called agent failed; the text is that agent's own error."""


# Declared types whose stored text is JSON (the executor JSON-encodes a dict or list).
_JSON_TYPES = frozenset({"dict", "list"})
# Declared types whose stored text is `str(value)`, which a Python literal reads back.
_LITERAL_TYPES = frozenset({"tuple", "set", "frozenset", "bytes", "complex"})


def _type_names(declared):
    """The builtin names a declared return type allows, outermost first: `dict` for
    `dict[str, int]`, `int` and `None` for `int | None`. Empty when it can't be read."""
    try:
        node = ast.parse(declared, mode="eval").body
    except (SyntaxError, ValueError, RecursionError):
        return []
    names, pending = [], [node]
    while pending:
        node = pending.pop(0)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            pending[:0] = [node.left, node.right]
        elif isinstance(node, ast.Subscript):
            pending.insert(0, node.value)
        elif isinstance(node, ast.Name):
            names.append(node.id)
        elif isinstance(node, ast.Constant) and node.value is None:
            names.append("None")
    return names


def _as_type(text, name):
    """`text` read back as the builtin type `name`; raises ValueError when it isn't."""
    if name == "None":
        if text == "None":
            return None
        raise ValueError(text)
    if name == "str":
        return text
    if name == "bool":
        if text in ("True", "False"):
            return text == "True"
        raise ValueError(text)
    if name == "int":
        return int(text)
    if name == "float":
        return float(text)
    if name in _JSON_TYPES:
        value = json.loads(text)
        if isinstance(value, dict if name == "dict" else list):
            return value
        raise ValueError(text)
    if name in _LITERAL_TYPES:
        value = ast.literal_eval(text)
        if type(value).__name__ == name:
            return value
        raise ValueError(text)
    raise ValueError(text)


def convert_result(text, declared):
    """Turn a stored result back into the value its function returned, going by the
    `returns` type declared in `workflow_config.yaml`: `dict` and `list` from JSON,
    numbers and `bool` from their text. The text itself when no type is declared, the
    type is `str` or `object`, or the text doesn't read as that type."""
    if text is None or not declared:
        return text
    for name in _type_names(declared):
        if name == "object":
            return text
        try:
            return _as_type(text, name)
        except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
            continue
    return text


def _request_clock(redis_client, request_id):
    """How long `request_id` has waited on a person so far, in seconds, and whether a
    question waits now, as the Global Controller's clock in this Redis has it. (0, False)
    when it has none yet or Redis cannot be read."""
    try:
        with impatient():
            waited_ms, waiting = redis_client.client.hmget(
                request_clock_key(request_id), "waited_ms", "waiting"
            )
        return int(waited_ms or 0) / 1000, str(int(waiting or 0)) == "1"
    except (redis.RedisError, ValueError):
        return 0.0, False


def wait_for_result(
    redis_client, future_id, request_id, timeout=None, running_time=False
):
    """Wait for a future's result in Redis and return it. Raises AgentCallError with the
    future's error once it failed, or once cleanup has locked `request_id` with no result
    written, and TimeoutError after `timeout` seconds (None: no limit). Reads Redis when
    woken and once every RESULT_RECHECK_SECONDS otherwise. While Redis cannot be reached,
    it keeps waiting until `timeout`, so an outage alone fails no call.

    With `running_time`, `timeout` counts only the request's running time: time its
    request spends waiting on a person, by the Global Controller's clock, is added back,
    and it never times out while a question waits."""
    key = f"future:{future_id}"
    # Registered before the first read, so a value written in between still wakes it.
    arrived = threading.Event()
    with _result_waiters_lock:
        _result_waiters.setdefault(future_id, set()).add(arrived)
    try:
        deadline = None if timeout is None else time.monotonic() + timeout
        paused = running_time and deadline is not None and bool(request_id)
        if paused:
            waited, waiting = _request_clock(redis_client, request_id)
            clock_read_at = time.monotonic()
        unreachable = False
        while True:
            try:
                # With a deadline, each read is tried once, so an outage cannot hold a
                # read past the deadline. The loop itself waits the outage out.
                with impatient() if deadline is not None else nullcontext():
                    error = redis_client.hget(key, "error")
                    failed = str(redis_client.hget(key, "failed")) == "1"
                    if failed and not error:
                        # The error may land just after the failed flag.
                        error = redis_client.hget(key, "error")
                    result = (
                        None if error or failed else redis_client.hget(key, "result")
                    )
                    locked = (
                        not error
                        and not failed
                        and result is None
                        and redis_client.client.exists(f"request:{request_id}:locked")
                    )
                if error or failed:
                    raise AgentCallError(error or "Unknown error")
                if result is not None:
                    return result
                if locked:
                    raise AgentCallError(
                        f"Request {request_id} already finished, so future {future_id} "
                        "will get no result."
                    )
                unreachable = False
            except redis.AuthenticationError:
                # A wrong password does not pass like an outage does.
                raise
            except (redis.ConnectionError, redis.TimeoutError) as e:
                if not unreachable:
                    logger.warning(
                        "Redis is not answering, so future %s keeps waiting: %s",
                        future_id,
                        e,
                    )
                unreachable = True
            wait = RESULT_RECHECK_SECONDS
            if deadline is not None:
                now = time.monotonic()
                if paused and (
                    deadline - now <= CLOCK_RECHECK_SECONDS
                    or now - clock_read_at >= CLOCK_RECHECK_SECONDS
                ):
                    waited_now, waiting = _request_clock(redis_client, request_id)
                    # Time spent waiting on a person does not count.
                    deadline += max(0.0, waited_now - waited)
                    waited, clock_read_at = max(waited, waited_now), now
                wait = min(wait, deadline - now)
                if wait <= 0 and paused and waiting:
                    wait = RESULT_RECHECK_SECONDS
                elif wait <= 0:
                    raise TimeoutError(
                        f"Future {future_id} not available within {timeout} seconds"
                        + (" of running time" if paused else "")
                    )
            if arrived.wait(wait):
                arrived.clear()
    finally:
        with _result_waiters_lock:
            waiters = _result_waiters[future_id]
            waiters.discard(arrived)
            if not waiters:
                del _result_waiters[future_id]


try:
    from canyonos_core.controller.utils.redis_client import (
        RedisClient,
        impatient,
        request_clock_key,
        write_unless_locked,
    )
except ImportError:
    from redis_client import (
        RedisClient,
        impatient,
        request_clock_key,
        write_unless_locked,
    )
import local_controller_pb2
import local_controller_pb2_grpc

logger = logging.getLogger(__name__)

# Every Future this process holds. While it is empty, rewritten agent code skips
# looking through call arguments for Futures (see lazy_values).
LIVE_FUTURES = weakref.WeakSet()

_NOT_RESOLVED = object()

# How many numbers a call tries for its ID before it takes a random one. Two identical
# calls from the same parent in different processes can both try the same number.
CALL_ID_TRIES = 64
# How many parents' call numbers a process keeps; the oldest are dropped past it. Worker
# processes the agent starts never hear that a parent finished (forget_calls_of).
MAX_TRACKED_PARENTS = 10_000
# How long a workflow's max_reruns is used before it is read again.
RERUN_LIMIT_CACHE_SECONDS = 30
# The failures of a call that ran on a replica that was lost, or found none running. A
# run of its parent after the first sends such a call again instead of reusing them.
LOST_REPLICA_ERRORS = frozenset({REPLICA_REMOVED_ERROR, NO_RUNNING_REPLICA})

# By parent future, oldest first: the next number of each call it makes (call_digest).
_call_numbers = {}
_call_numbers_lock = threading.Lock()
# By workflow: (its max_reruns, when it was read, on time.monotonic()).
_rerun_limits = {}
_rerun_limits_lock = threading.Lock()


def max_reruns(client, agent_name):
    """How many times a call of `agent_name`'s workflow may run again after its replica
    was lost (policy.yaml `limits.max_reruns`); 0 when it is not set. Read from the
    redis-py `client` at most once every RERUN_LIMIT_CACHE_SECONDS per workflow."""
    workflow = (agent_name or "").split(".", 1)[0]
    if not workflow:
        return 0
    now = time.monotonic()
    with _rerun_limits_lock:
        cached = _rerun_limits.get(workflow)
    if cached is not None and now - cached[1] <= RERUN_LIMIT_CACHE_SECONDS:
        return cached[0]
    try:
        limit = int(
            governance.workflow_limit(client, governance.MAX_RERUNS_KEY, workflow, 0)
        )
    except Exception as e:
        logger.warning("Could not read max_reruns of %s: %s", workflow, e)
        return cached[0] if cached is not None else 0
    with _rerun_limits_lock:
        _rerun_limits[workflow] = (limit, now)
    return limit


def call_digest(agent_name, method, args_json):
    """What makes two calls the same call: the agent, the method and the arguments. A
    question leaves out its `timeout_seconds`, since a review asks with the time it has
    left, which differs when its call runs again."""
    if agent_name == PERSON_AGENT_NAME:
        try:
            args = json.loads(args_json)
            args.pop("timeout_seconds", None)
            args_json = json.dumps(args, sort_keys=True)
        except (TypeError, ValueError, AttributeError):
            pass
    text = "\0".join((agent_name or "", method or "", args_json or ""))
    return hashlib.sha256(text.encode()).hexdigest()


def call_id(parent, digest, number):
    """The ID of the `number`th call `digest` that `parent` makes. The same in every
    run of `parent`, so a run after its replica was lost finds the calls the earlier
    run made. 64-bit, as an OTel span_id."""
    return hashlib.sha256(f"{parent}\0{digest}\0{number}".encode()).hexdigest()[:16]


def _next_call_number(parent, digest):
    with _call_numbers_lock:
        numbers = _call_numbers.pop(parent, {})
        number = numbers.get(digest, 0)
        numbers[digest] = number + 1
        # Re-inserted, so the parents still making calls are the last dropped.
        _call_numbers[parent] = numbers
        while len(_call_numbers) > MAX_TRACKED_PARENTS:
            _call_numbers.pop(next(iter(_call_numbers)))
        return number


def forget_calls_of(parent):
    """Drop the call numbers of `parent`, a call that has finished in this process."""
    with _call_numbers_lock:
        _call_numbers.pop(parent, None)


def future_refs(args, is_future):
    """Find every Future in a call's arguments, at any depth of dicts, lists and
    tuples. Return the arguments as JSON can carry them, with each Future replaced by
    its id, and one entry per Future: its path from the argument name down and its
    declared return type."""
    refs = []

    def encode(value, path):
        if is_future(value):
            refs.append({"path": path, "returns": value.returns})
            return value.id
        if isinstance(value, dict):
            # JSON turns every key into a string, so the path names it the same way.
            return {
                k: encode(v, path + [k if isinstance(k, str) else _json_key(k)])
                for k, v in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [encode(v, path + [i]) for i, v in enumerate(value)]
        return value

    encoded = {key: encode(value, [key]) for key, value in args.items()}
    return encoded, refs


def _json_key(key):
    """The string JSON writes for a dict key that isn't one: `1` -> "1", `True` ->
    "true". The key itself when JSON can't write it, which then fails the call."""
    try:
        return next(iter(json.loads(json.dumps({key: 0}))))
    except (TypeError, ValueError):
        return key


# defines the future object which will be returned by each function call
class Future(object):
    """Handle to an agent call running in the background; `value()` blocks until its
    result is in Redis. Pass it to another agent call and that call waits for it."""

    redis = RedisClient(
        host=os.environ.get("CANYONOS_REDIS_HOST", "localhost"),
        port=int(os.environ.get("CANYONOS_REDIS_PORT", 6379)),
        patient=True,
    )

    # Defaults for a Future rebuilt without __init__, such as by a test.
    returns = None
    _typed = _NOT_RESOLVED
    waited_at = None

    # Single local controller connection, shared across all futures
    _lc_host = os.environ.get("CANYONOS_LC_HOST", "localhost")
    _lc_port = os.environ.get("CANYONOS_LC_PORT", "50051")
    _channel = None
    _stub = None

    @classmethod
    def _get_stub(cls):
        """Get or create the cached gRPC stub for the local controller."""
        if cls._stub is None:
            address = f"{cls._lc_host}:{cls._lc_port}"
            cls._channel = open_channel(address)
            cls._stub = local_controller_pb2_grpc.LocalControllerStub(cls._channel)
            logger.info("Connected to local controller at %s", address)
        return cls._stub

    def __init__(self, parent, agent_name, method, args=None, returns=None):
        """
        parent: parent future
        agent_name: agent to be called
        method: method to be called on that agent
        args: arguments to be passed to the method
        returns: the method's declared return type, such as "dict", which the
            result is turned back into when it's used (see `resolved`)
        """

        # The request_id of the call this code runs in, from the thread-local context
        self.request_id = canyonos_context.get_request_id()

        # this provides the funtionality we need to execute
        self.funtionality = None
        self.executor = None
        self.result = None
        self.parent = canyonos_context.get_current_future_id()
        self.agent_name = agent_name
        self.method = method
        self.returns = returns
        self._typed = _NOT_RESOLVED
        args = args or {}
        # Send each Future arg, at any depth, as its id, with where it sits for the
        # controller to put its result back. future_args keeps the top-level names.
        self.args, self.future_refs = future_refs(args, lambda v: isinstance(v, Future))
        self.future_args = [
            ref["path"][0] for ref in self.future_refs if len(ref["path"]) == 1
        ]
        try:
            args_json = json.dumps(self.args)
        except (TypeError, ValueError):
            # Only on failure: find the argument that can't be sent, to name it.
            for key, value in self.args.items():
                try:
                    json.dumps(value)
                except (TypeError, ValueError) as error:
                    raise TypeError(
                        f"Argument '{key}' of {agent_name}.{method} can't be sent: {error}."
                    ) from None
            raise
        self.children = []
        # The value goes back to the caller and to every consumer: each replica this
        # future was passed to as an argument (see LocalController._fan_out_to_consumers).
        self.consumers = []
        # If a future is calculated, this flag will be true
        self.calculated = False
        # Why the local controller refused the call instead of queueing it, if it did.
        self.refusal = None
        # The record of this same call from an earlier run of its parent, when the
        # parent runs again after its replica was lost and this call was made before.
        self.reused = None
        # Only a call whose own run may run again needs an ID its next run finds.
        if (
            self.parent
            and self.request_id
            and max_reruns(
                self.redis.client, canyonos_context.get_current_agent() or agent_name
            )
            > 0
        ):
            self.id, self.reused = self._claim_id(args_json)
        else:
            # 64-bit because this id doubles as the OTel span_id.
            self.id = secrets.token_hex(8)
        LIVE_FUTURES.add(self)
        if self.reused is not None:
            self._reuse(self.reused)
            return
        # Store scalar fields in a Redis Hash: future:<id>, and register it under its
        # request so the Global Controller deletes it when it cleans up the request.
        fields = {
            "id": self.id,
            "request_id": self.request_id or "",
            "parent": self.parent,
            "service": self.agent_name,
            "method": self.method,
            "args": args_json,
        }
        if self.future_refs:
            # So the call can be sent again from its record (Local Controller reruns).
            fields["future_refs"] = json.dumps(self.future_refs)
        self._submit_request(fields=fields)

    def _reuse(self, record):
        """Use `record`, this same call made by an earlier run of the parent:
        - finished: value() reads its outcome, and nothing is called again;
        - failed only because its replica was lost or none ran: it is sent again,
          within its workflow's max_reruns;
        - still open: it is sent again, and the Local Controller follows it where it
          runs when that replica is still up, takes a waiting question over, or runs
          it again when its replica was lost (LocalController._follow_running_call)."""
        failed = str(record.get("failed")) == "1"
        lost = failed and record.get("error_name") in LOST_REPLICA_ERRORS
        if record.get("result") is not None or (failed and not lost):
            logger.info(
                "Reusing the outcome of %s.%s (future=%s) from the earlier run",
                self.agent_name,
                self.method,
                self.id,
            )
            return
        if lost:
            reruns = int(record.get("reruns") or 0)
            if reruns >= max_reruns(self.redis.client, self.agent_name):
                logger.info(
                    "Reusing the failure of %s.%s (future=%s): it ran %d time(s)",
                    self.agent_name,
                    self.method,
                    self.id,
                    reruns + 1,
                )
                return
            # Open again before it is sent, so value() waits for the new run instead
            # of reading the old failure.
            reopened = write_unless_locked(
                self.redis.client,
                self.request_id,
                ("HINCRBY", self._key(), "reruns", 1),
                (
                    "HDEL",
                    self._key(),
                    "error",
                    "error_name",
                    "finished_at",
                    request_end.TAKEN_BY_FIELD,
                    request_end.TAKEN_STARTED_AT_FIELD,
                ),
                ("HSET", self._key(), "failed", 0),
            )
            if reopened is None:
                raise AgentCallError(
                    f"Request {self.request_id} already finished, so "
                    f"{self.agent_name}.{self.method} was not called."
                )
            logger.info(
                "Running %s.%s (future=%s) again: %s",
                self.agent_name,
                self.method,
                self.id,
                record.get("error"),
            )
        self._submit_request(rerun=True)

    def _claim_id(self, args_json):
        """This call's ID, the same in every run of its parent (call_id), claimed in
        Redis so no other call takes it, and the earlier run's record of the same call
        when the parent runs again and made it before; None otherwise. Raises
        AgentCallError when the request already finished."""
        digest = call_digest(self.agent_name, self.method, args_json)
        run = canyonos_context.get_run()
        for _ in range(CALL_ID_TRIES):
            future_id = call_id(
                self.parent, digest, _next_call_number(self.parent, digest)
            )
            claimed = write_unless_locked(
                self.redis.client,
                self.request_id,
                ("SADD", f"request:{self.request_id}:futures", future_id),
                ("HSETNX", f"future:{future_id}", "id", future_id),
            )
            if claimed is None:
                raise AgentCallError(
                    f"Request {self.request_id} already finished, so "
                    f"{self.agent_name}.{self.method} was not called."
                )
            if int(claimed) == 1:
                return future_id, None
            if run:
                record = self.redis.hgetall(f"future:{future_id}")
                # The ID is made from the arguments, so the same agent and method mean
                # the same call, even once the Global Controller dropped its `args`.
                if (record.get("service"), record.get("method")) == (
                    self.agent_name,
                    self.method,
                ) and self._claim_for_run(future_id, run):
                    return future_id, record
            # Taken by the same call made at once in another process, or by an earlier
            # run's call this run never wrote fully: the next number is free.
        logger.warning(
            "%s.%s took a random ID: the first %d were taken",
            self.agent_name,
            self.method,
            CALL_ID_TRIES,
        )
        return secrets.token_hex(8), None

    def _claim_for_run(self, future_id, run):
        """Whether this run of the parent, `run`, takes the earlier run's call
        `future_id`. False when another call of this run took it first, such as the
        same call made in another process: that one takes the next number."""
        claimed = write_unless_locked(
            self.redis.client,
            self.request_id,
            ("HSETNX", f"future:{future_id}", f"run:{run}", 1),
        )
        if claimed is None:
            raise AgentCallError(
                f"Request {self.request_id} already finished, so "
                f"{self.agent_name}.{self.method} was not called."
            )
        return int(claimed) == 1

    def _submit_request(self, fields=None, rerun=False):
        """Write this call's record, `fields`, and send the call to the local
        controller. With `rerun`, the call was made by an earlier run of its parent and
        is still open: its record stays, and the call is sent again as it is. Raises
        AgentCallError when the request already finished."""
        stub = self._get_stub()
        if fields is not None:
            commands = [("HSET", self._key(), {**fields, "created_at": time.time_ns()})]
            if self.request_id:
                commands.append(("SADD", f"request:{self.request_id}:futures", self.id))
            if (
                write_unless_locked(self.redis.client, self.request_id, *commands)
                is None
            ):
                raise AgentCallError(
                    f"Request {self.request_id} already finished, so "
                    f"{self.agent_name}.{self.method} was not called."
                )

        # Send the whole future hash as the request payload -- args and the id/method fields
        # are overridden below since the hash stores args are JSON-encoded (the executor needs the real dict)
        request_data = dict(self.redis.hgetall(self._key()))
        request_data["future_id"] = request_data.pop("id")
        request_data["function"] = request_data.pop("method")
        request_data["args"] = self.args
        request_data["future_args"] = self.future_args
        request_data["future_refs"] = self.future_refs
        if rerun:
            # The call's own calls may be recorded too, so it reuses them (_claim_id).
            # A new token per send: the replica's duplicate check drops only a resend
            # of this same send, not this send after an earlier one of the call.
            request_data["rerun"] = secrets.token_hex(4)

        request = local_controller_pb2.JsonResponse(response=json.dumps(request_data))
        try:
            self.response = call_with_retry(
                lambda: stub.Execute(request), f"{self._lc_host}:{self._lc_port}"
            )
            logger.debug(
                "Submitted %s.%s (future=%s)", self.agent_name, self.method, self.id
            )
        except Exception as e:
            logger.error(
                "gRPC call failed for %s.%s: %s", self.agent_name, self.method, e
            )
            # A failed RPC's own text is a multi-line dump; its details are the reason.
            reason = e.details() if isinstance(e, grpc.Call) else e
            if isinstance(e, grpc.Call) and e.code() in (
                grpc.StatusCode.UNAVAILABLE,
                grpc.StatusCode.DEADLINE_EXCEEDED,
            ):
                reason = "CanyonOS in the calling container didn't answer in time"
            message = (
                f"Could not send the call to {self.agent_name}.{self.method}: {reason}"
            )
            try:
                failure = {
                    "error": message,
                    "failed": 1,
                    "error_name": SEND_FAILED,
                    "finished_at": time.time_ns(),
                }
                write_unless_locked(
                    self.redis.client,
                    self.request_id,
                    ("HSET", f"future:{self.id}", failure),
                    # The future is new, so this is its only log.
                    *log_commands(
                        self.id, build_failure_entry(message, error_name=SEND_FAILED)
                    ),
                )
                # A root call that was never sent still needs its request cleaned up.
                if self.request_id and not self.parent:
                    self.redis.sadd("request:completed", self.request_id)
            except Exception as record_error:
                # Never let the failure-recording path itself raise out of the constructor.
                logger.error(
                    "Failed to record submission failure for future %s: %s",
                    self.id,
                    record_error,
                )
            return
        try:
            reply = json.loads(self.response.response)
        except ValueError:
            return
        if isinstance(reply, dict):
            self.refusal = reply.get("refused")

    def _key(self):
        """Redis key for this future's hash."""
        return f"future:{self.id}"

    def _children_key(self):
        """Redis key for this future's children set."""
        return f"future:{self.id}:children"

    def _consumers_key(self):
        """Redis key for this future's consumers set."""
        return f"future:{self.id}:consumers"

    def _poll_redis(self):
        """Check Redis for a computed result and cache it locally."""
        error = self.redis.hget(self._key(), "error")
        if error:
            raise AgentCallError(error)
        result = self.redis.hget(self._key(), "result")
        if result is not None:
            self.result = result

        return self.result

    def value(self, timeout=None, running_time=False):
        """
        This method will block until the value is computed or the timeout is reached.
        Returns immediately if the result is already available locally.
        Waits for the result in Redis (see wait_for_result, which also says what
        `running_time` does). The first call records its time on the parent's record,
        as `waited:<id>`, for the parent's span.
        """
        if self.parent and self.waited_at is None:
            self.waited_at = time.time_ns()
            write_unless_locked(
                self.redis.client,
                self.request_id,
                ("HSET", f"future:{self.parent}", f"waited:{self.id}", self.waited_at),
            )
        failed = self.redis.hget(self._key(), "failed")
        if str(failed) == "1":
            raise AgentCallError(
                self.redis.hget(self._key(), "error") or "Unknown error"
            )

        if self.result is not None:
            return self.result

        try:
            self.result = wait_for_result(
                self.redis, self.id, self.request_id, timeout, running_time
            )
        except TimeoutError:
            raise TimeoutError(
                f"{self.agent_name}.{self.method} did not finish within {timeout} seconds"
            ) from None
        self.calculated = True

        # Note: consumer fan-out is handled entirely by the local controllers at
        # result-write time (see LocalController._fan_out_to_consumers). value()
        # is now purely a top-level pull for whoever holds the root future.
        return self.result

    def resolved(self, timeout=None, running_time=False):
        """Wait like `value()`, but return the result as its declared type: a `dict`
        for a function declared to return `dict`, not its JSON text. Agent code reaches
        this without calling it: CanyonOS rewrites agent modules so any line that uses
        a Future uses this instead (see lazy_values)."""
        if self._typed is _NOT_RESOLVED:
            self._typed = convert_result(
                self.value(timeout=timeout, running_time=running_time), self.returns
            )
        return self._typed

    def __await__(self):
        """`await future`: wait like `resolved()` on a worker thread, so the event loop
        goes on running other tasks, and give the result as its declared type."""
        loop = asyncio.get_running_loop()
        return loop.run_in_executor(None, self.resolved).__await__()

    def __repr__(self):
        call = f"{getattr(self, 'agent_name', '?')}.{getattr(self, 'method', '?')}"
        return f"<Future {call} {getattr(self, 'id', '?')}>"

    # def __call__(self, timeout=None):
    #     """Allow calling the future directly to get the value, e.g. future()."""
    #     return self.value(timeout)

    def is_available(self):
        """
        This method will return True if the value is computed, False otherwise.
        """
        return self.result is not None

    def _get_consumers(self):
        """Return the list of consumers from Redis."""
        return self.redis.smembers(self._consumers_key())

    def _notify_consumers(self):
        """Push this future's result to all registered consumer addresses via gRPC WriteResult."""
        consumers = self._get_consumers()
        if not consumers:
            return
        for address in consumers:
            try:
                if not self.result:
                    logger.warning(
                        "Future %s is notifying consumer %s with an empty/None result",
                        self.id,
                        address,
                    )
                channel = open_channel(address)
                stub = local_controller_pb2_grpc.LocalControllerStub(channel)
                payload = json.dumps({"future_id": self.id, "result": self.result})
                request = local_controller_pb2.JsonResponse(response=payload)
                stub.WriteResult(request)
                logger.info(
                    "Notified consumer %s with result for future %s", address, self.id
                )
            except Exception as e:
                logger.error(
                    "Failed to notify consumer %s for future %s: %s",
                    address,
                    self.id,
                    e,
                )

    def _add_consumer(self, consumer):
        """Add a consumer."""
        self.consumers.append(consumer)
        self.redis.sadd(self._consumers_key(), consumer)

    def _remove_consumer(self, consumer):
        """Remove a consumer."""
        self.consumers.remove(consumer)
        self.redis.srem(self._consumers_key(), consumer)


def _reset_after_fork():
    # The parent's channel may be mid-call on another thread, and its Redis pool lock may
    # have been copied while held, which deadlocks the child's first write.
    Future._stub = None
    Future.redis = RedisClient(
        host=os.environ.get("CANYONOS_REDIS_HOST", "localhost"),
        port=int(os.environ.get("CANYONOS_REDIS_PORT", 6379)),
        patient=True,
    )


os.register_at_fork(after_in_child=_reset_after_fork)
