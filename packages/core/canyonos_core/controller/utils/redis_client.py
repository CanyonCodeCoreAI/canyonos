# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Redis client used across the runtime: wraps redis-py and returns decoded strings."""

import json
import os
import socket
import threading
import time
from contextlib import contextmanager
from itertools import chain
from typing import Any

import redis
from redis.backoff import ExponentialWithJitterBackoff, NoBackoff
from redis.credentials import CredentialProvider
from redis.retry import Retry

from canyonos_shared.redis_users import PASSWORD_ENV, PASSWORD_FILE_ENV, USERNAME_ENV

try:
    from canyonos_core.controller.utils import internal_tls
except ImportError:
    import canyonos_internal_tls as internal_tls

_ENABLED = {"1", "true", "yes", "on"}

# How long a connect or a command may take. Without it, a command sent to a Redis that
# moved to another node waits for the kernel to give up, about 15 minutes.
SOCKET_TIMEOUT_SECONDS = 5
# A pooled connection idle this long is pinged before it is used again.
HEALTH_CHECK_SECONDS = 15
# How long a patient client waits out a Redis outage, counted from when Redis stopped
# answering it. Covers a restart and a spot reclaim of Redis's node.
OUTAGE_WAIT_SECONDS = 180
# Tries after the first for a client that is not patient.
SHORT_RETRIES = 2
_RETRIED_ERRORS = (redis.ConnectionError, redis.TimeoutError, socket.timeout)
_impatient = threading.local()


def mark_impatient():
    """Mark the calling thread as one that must not wait out a Redis outage, such as a
    replica's heartbeat loop. Its commands are tried once."""
    _impatient.on = True


def is_impatient():
    """Whether the calling thread's commands are tried only once."""
    return getattr(_impatient, "on", False)


@contextmanager
def impatient():
    """Inside this block, the calling thread's commands are tried once, as after
    mark_impatient. For a loop that keeps its own deadline, such as a wait for a result."""
    before = getattr(_impatient, "on", False)
    _impatient.on = True
    try:
        yield
    finally:
        _impatient.on = before


class _OutageRetry(Retry):
    """Retry a command that could not reach Redis, with jittered backoff. A patient
    client keeps trying for up to OUTAGE_WAIT_SECONDS from when Redis stopped answering;
    once that has passed, each command gets one try until Redis answers again. Other
    clients get SHORT_RETRIES, and threads marked impatient none. A refused login is
    never retried."""

    def __init__(self, patient):
        super().__init__(
            ExponentialWithJitterBackoff(base=0.1, cap=5), -1, _RETRIED_ERRORS
        )
        self.patient = patient
        # Shared by every connection of the client, so they agree on when the outage began.
        self._failing_since = None

    def __deepcopy__(self, memo):
        # redis-py copies the retry into each connection. One object keeps one outage clock.
        return self

    def call_with_retry(self, do, fail, is_retryable=None, with_failure_count=False):
        # redis-py calls the retry again inside a command, to connect and to check a
        # pooled connection. Only the outer call retries and resets the outage clock, so
        # a reconnect that works does not restart the clock of a command that keeps failing.
        depth = getattr(_impatient, "depth", 0)
        _impatient.depth = depth + 1
        try:
            return self._call(do, fail, is_retryable, with_failure_count, depth == 0)
        finally:
            _impatient.depth = depth

    def _call(self, do, fail, is_retryable, with_failure_count, outer):
        self._backoff.reset()
        failures = 0
        while True:
            try:
                result = do()
            except self._supported_errors as error:
                failures += 1
                if with_failure_count:
                    fail(error, failures)
                else:
                    fail(error)
                if not outer or not self._may_retry(error, failures, is_retryable):
                    raise
                time.sleep(self._backoff.compute(failures))
            else:
                if outer:
                    self._failing_since = None
                return result

    def _may_retry(self, error, failures, is_retryable):
        if isinstance(error, redis.AuthenticationError):
            return False
        if is_retryable is not None and not is_retryable(error):
            return False
        now = time.monotonic()
        if self._failing_since is None:
            self._failing_since = now
        if is_impatient():
            return False
        if self.patient:
            return now - self._failing_since < OUTAGE_WAIT_SECONDS
        return failures <= SHORT_RETRIES


def _keepalive_options():
    """TCP keepalive settings that notice a dead Redis on an idle connection within
    about 25 seconds. Names differ between Linux and macOS, so only those present are set."""
    options = {}
    for name, value in (
        ("TCP_KEEPIDLE", 10),
        ("TCP_KEEPALIVE", 10),
        ("TCP_KEEPINTVL", 5),
        ("TCP_KEEPCNT", 3),
    ):
        if hasattr(socket, name):
            options[getattr(socket, name)] = value
    return options


def timeout_options(patient=False) -> dict[str, Any]:
    """The timeouts, keepalive and retry every runtime Redis client uses. A patient client
    waits out a Redis outage of up to OUTAGE_WAIT_SECONDS. Use it for work a caller waits
    on, never for a loop that must keep reporting."""
    return {
        "socket_timeout": SOCKET_TIMEOUT_SECONDS,
        "socket_connect_timeout": SOCKET_TIMEOUT_SECONDS,
        "socket_keepalive": True,
        "socket_keepalive_options": _keepalive_options(),
        "health_check_interval": HEALTH_CHECK_SECONDS,
        "retry": _OutageRetry(patient),
    }


def _read_password(path):
    with open(path, encoding="utf-8") as f:
        return f.read().strip()


class _PasswordFile(CredentialProvider):
    """A login whose password is the file at `path`, read for each new connection."""

    def __init__(self, path, username=None):
        self.path = path
        self.username = username

    def get_credentials(self):
        password = _read_password(self.path)
        return (self.username, password) if self.username else (password,)


# How long a key a request writes lives at most, counted from its first write. Cleanup
# deletes the keys long before; this only stops a key from living forever when cleanup
# never runs. While a question waits on a person, the Global Controller renews it
# (controller/request_deadlines.py).
REQUEST_KEY_TTL_SECONDS = 24 * 3600
# How long cleanup's lock on a request blocks late writes. A write after that still gets
# REQUEST_KEY_TTL_SECONDS, so it cannot live forever either.
REQUEST_LOCK_SECONDS = 3600


# Every request that has not finished, scored by when it was sent in epoch milliseconds.
# The CanyonOS API adds a request when it sends it; the Global Controller removes it once
# its root call has an outcome, and cleanup removes it too.
OPEN_REQUESTS_KEY = "request:open"
# The field a root call's hash gets when the Global Controller ended its request, so a
# result that arrives later does not replace the failure.
REQUEST_ENDED_FIELD = "request_ended"


# The replica metric that counts results and failures dropped because cleanup had
# locked their request, and the error a caller gets for a dropped result.
RESULTS_DROPPED_METRIC = "canyonos.agent.results.dropped"
RESULT_DROPPED_MESSAGE = "Request already finished, so this call's result was dropped"


def count_dropped(client, metrics_key, request_id, future_id):
    """Add 1 to RESULTS_DROPPED_METRIC in `metrics_key` for `future_id`, once per
    Redis: the replica that ran the call and the one that sent it may share a Redis,
    and both see the same drop."""
    if client.set(
        f"request:{request_id}:dropped:{future_id}",
        "1",
        nx=True,
        ex=REQUEST_LOCK_SECONDS,
    ):
        client.hincrby(metrics_key, RESULTS_DROPPED_METRIC, 1)


def request_clock_key(request_id):
    """The hash where the Global Controller keeps a request's running clock:
    `waited_ms`, the time it has spent waiting on a person so far, and `waiting`, 1 while
    a question waits. Written to every machine's Redis."""
    return f"request:{request_id}:clock"


# How long write_unless_locked remembers a write it was given a `once_key` for: longer
# than the LLM gateway keeps a write Redis did not take (llm_gateway/ledger.py).
WRITE_ONCE_SECONDS = 900
# The most bytes one value written through FUNCTION_LIBRARY may hold: 64 MB, the largest
# message a controller takes (grpc_options.MAX_MESSAGE_BYTES), so any input a workflow
# allows fits. A write with a larger value is refused with an error.
MAX_VALUE_BYTES = 64 * 1024 * 1024
# The start of the error Redis returns for a value over MAX_VALUE_BYTES.
VALUE_TOO_LARGE = "VALUE_TOO_LARGE"
# The Redis function library every agent and gateway write that must be atomic runs as.
# Agents may call its functions (FCALL) but never load their own code or run EVAL, so
# customer code can't run a script that never ends and blocks Redis for the whole
# workflow group. The Global Controller loads it (load_functions).
FUNCTION_LIBRARY = "canyonos"
# How long a call waits for the Global Controller to load FUNCTION_LIBRARY into a Redis
# that lacks it, such as one that started before the Global Controller.
FUNCTION_WAIT_SECONDS = 60
_FUNCTION_LIBRARY_CODE = """#!lua name=canyonos

local max_value_bytes = MAX_VALUE_BYTES

-- An error reply when a value in args is over max_value_bytes; nil otherwise.
local function too_large(args)
    for i = 1, #args do
        if #args[i] > max_value_bytes then
            return redis.error_reply('VALUE_TOO_LARGE The value is ' .. #args[i] ..
                ' bytes. The limit is ' .. max_value_bytes .. ' bytes.')
        end
    end
    return nil
end

-- Unless the request lock keys[1] exists, runs the commands in args from args[2] on,
-- each after its argument count, and returns the last one's reply; nil when locked.
-- With keys[2], runs them only the first time it is sent ('already written' after).
-- Each key a command writes that has no expiry yet gets args[1] seconds. A key keeps
-- the expiry of its first write: later writes do not extend it, so a call that keeps
-- writing cannot keep its keys alive.
local function write_unless_locked(keys, args)
    -- A write that already went through is not counted again, even once the request is
    -- locked: its retry must not look like a late write.
    if keys[2] and redis.call('EXISTS', keys[2]) == 1 then
        return 'already written'
    end
    if redis.call('EXISTS', keys[1]) == 1 then
        return false
    end
    local refused = too_large(args)
    if refused then
        return refused
    end
    if keys[2] and not redis.call('SET', keys[2], '1', 'NX', 'EX', WRITE_ONCE_SECONDS) then
        return 'already written'
    end
    local ttl = args[1]
    local i, reply = 2, false
    while i <= #args do
        local count = tonumber(args[i])
        reply = redis.call(unpack(args, i + 1, i + count))
        local key = args[i + 2]
        if redis.call('TTL', key) == -1 then
            redis.call('EXPIRE', key, ttl)
        end
        i = i + count + 1
    end
    return reply
end

-- Reserves a call's worst case under its id when it fits the request's max cost, or,
-- given a raise, after raising the max cost to fit it (llm_gateway/budget.py). Each
-- reservation is "<worst case> <expires at, epoch seconds>"; expired ones are deleted
-- and not counted. keys: max_cost, cost, reserved, switched_to, locked. args: worst
-- case, call id, reservation seconds, raise.
local function reserve_budget(keys, args)
    local max_cost, cost, reserved, switched_to, locked = keys[1], keys[2], keys[3], keys[4], keys[5]
    local worst_case, call_id, ttl, raise = tonumber(args[1]), args[2], tonumber(args[3]), tonumber(args[4])
    -- A request cleanup locked has finished: write nothing.
    if redis.call('EXISTS', locked) == 1 then
        return {}
    end
    local refused = too_large(args)
    if refused then
        return refused
    end
    local now = tonumber(redis.call('TIME')[1])
    local spent = tonumber(redis.call('GET', cost) or '0')
    local entries = redis.call('HGETALL', reserved)
    for i = 1, #entries, 2 do
        local amount, expires_at = string.match(entries[i + 1], '^(%S+) (%S+)$')
        if not amount then
            -- Written before reservations expired.
            amount = entries[i + 1]
        end
        if expires_at and tonumber(expires_at) <= now then
            redis.call('HDEL', reserved, entries[i])
        elseif entries[i] == call_id then
            -- This call's own reservation, from a try whose reply was lost: replaced below.
        else
            spent = spent + tonumber(amount)
        end
    end
    if raise then
        -- Another approval may have raised it further meanwhile.
        local raised = spent + worst_case + raise
        if raised > tonumber(redis.call('GET', max_cost) or '0') then
            redis.call('SET', max_cost, tostring(raised))
        end
    else
        local model = redis.call('GET', switched_to)
        if model then
            return {model}
        end
        if spent + worst_case > tonumber(redis.call('GET', max_cost)) then
            redis.call('HDEL', reserved, call_id)
            return {false, redis.call('GET', max_cost), redis.call('GET', cost) or '0'}
        end
    end
    if worst_case > 0 then
        redis.call('HSET', reserved, call_id, args[1] .. ' ' .. (now + ttl))
        -- No reservation outlives the newest one.
        redis.call('EXPIRE', reserved, ttl)
    end
    -- The expiry write_unless_locked gives the keys it writes, so these cannot live
    -- forever. A reservation above already gave `reserved` its own, shorter expiry.
    for _, key in ipairs({max_cost, reserved}) do
        if redis.call('TTL', key) == -1 then
            redis.call('EXPIRE', key, REQUEST_KEY_TTL_SECONDS)
        end
    end
    return {}
end

-- Unless the request lock keys[1] exists, appends args[2], a log entry as JSON, to the
-- call's log stream keys[2] and adds its bytes to the call's `logs_bytes` (keys[3]).
-- Then drops the oldest entries until the stream holds at most args[3] entries and
-- args[4] bytes, keeping at least the new one, and adds how many to `logs_dropped`.
-- Each key with no expiry yet gets args[1] seconds, as in write_unless_locked. Returns
-- the new entry's id, or nil when locked (controller/utils/log_entry.py).
local function append_log(keys, args)
    if redis.call('EXISTS', keys[1]) == 1 then
        return false
    end
    local refused = too_large(args)
    if refused then
        return refused
    end
    local id = redis.call('XADD', keys[2], '*', 'e', args[2])
    local bytes = redis.call('HINCRBY', keys[3], 'logs_bytes', #args[2])
    local count = redis.call('XLEN', keys[2])
    local dropped = 0
    while count > 1 and (count > tonumber(args[3]) or bytes > tonumber(args[4])) do
        local oldest = redis.call('XRANGE', keys[2], '-', '+', 'COUNT', 1)[1]
        redis.call('XDEL', keys[2], oldest[1])
        bytes = redis.call('HINCRBY', keys[3], 'logs_bytes', -#oldest[2][2])
        count = count - 1
        dropped = dropped + 1
    end
    if dropped > 0 then
        redis.call('HINCRBY', keys[3], 'logs_dropped', dropped)
    end
    for _, key in ipairs({keys[2], keys[3]}) do
        if redis.call('TTL', key) == -1 then
            redis.call('EXPIRE', key, args[1])
        end
    end
    return id
end

-- write_unless_locked, unless the hash keys[2] has REQUEST_ENDED_FIELD: the Global
-- Controller ended the request, and its failure stays the outcome. Then returns
-- 'request ended'. keys[3] is write_unless_locked's keys[2].
local function write_unless_ended(keys, args)
    if redis.call('HEXISTS', keys[2], 'REQUEST_ENDED_FIELD') == 1 then
        return 'request ended'
    end
    return write_unless_locked({keys[1], keys[3]}, args)
end

redis.register_function('write_unless_locked', write_unless_locked)
redis.register_function('write_unless_ended', write_unless_ended)
redis.register_function('append_log', append_log)
redis.register_function('reserve_budget', reserve_budget)
"""
for _name, _value in (
    ("MAX_VALUE_BYTES", MAX_VALUE_BYTES),
    ("WRITE_ONCE_SECONDS", WRITE_ONCE_SECONDS),
    ("REQUEST_KEY_TTL_SECONDS", REQUEST_KEY_TTL_SECONDS),
    ("REQUEST_ENDED_FIELD", REQUEST_ENDED_FIELD),
):
    _FUNCTION_LIBRARY_CODE = _FUNCTION_LIBRARY_CODE.replace(_name, str(_value))


def _text(value):
    return value.decode() if isinstance(value, bytes) else value


def _loaded_library_code(client):
    """The code of the FUNCTION_LIBRARY Redis holds, or None when it holds none."""
    reply = client.execute_command(
        "FUNCTION", "LIST", "LIBRARYNAME", FUNCTION_LIBRARY, "WITHCODE"
    )
    for library in reply or []:
        if not isinstance(library, dict):
            library = dict(zip(library[::2], library[1::2]))
        fields = {_text(name): value for name, value in library.items()}
        if _text(fields.get("library_name")) == FUNCTION_LIBRARY:
            return _text(fields.get("library_code"))
    return None


def holds_functions(client):
    """Whether the Redis of the redis-py `client` holds FUNCTION_LIBRARY, in any
    version: a check that does not read the library's code."""
    reply = client.execute_command("FUNCTION", "LIST", "LIBRARYNAME", FUNCTION_LIBRARY)
    return bool(reply)


def load_functions(client):
    """Load FUNCTION_LIBRARY into the Redis of the redis-py `client` unless it already
    holds this exact code. Only the controller user may: run it from the Global
    Controller and the reconciler, before replicas start and after a Redis comes back
    without it. True when it loaded the library."""
    if _loaded_library_code(client) == _FUNCTION_LIBRARY_CODE:
        return False
    client.execute_command("FUNCTION", "LOAD", "REPLACE", _FUNCTION_LIBRARY_CODE)
    return True


def call_function(client, name, keys, args):
    """Run function `name` of FUNCTION_LIBRARY with `keys` and `args` on the redis-py
    `client`. When Redis lacks the library, wait up to FUNCTION_WAIT_SECONDS for the
    Global Controller to load it (a thread marked impatient does not wait)."""
    deadline = time.monotonic() + FUNCTION_WAIT_SECONDS
    while True:
        try:
            return client.execute_command("FCALL", name, len(keys), *keys, *args)
        except redis.ResponseError as error:
            if "function not found" not in str(error).lower():
                raise
            if is_impatient() or time.monotonic() >= deadline:
                raise
        time.sleep(1)


def connection_options(environ=None, patient=False) -> dict[str, Any]:
    """Timeouts and retry (timeout_options), plus the password, username and TLS for a
    Redis that requires them, from the CANYONOS_REDIS_* variables. On Docker, EC2
    included, and on Kubernetes the container's own certificate (`internal_tls`) sets
    them: TLS with the workflow group's CA and a client certificate. A managed Redis can
    set them directly. None set means a plain connection. The LLM gateway
    (llm_gateway/hooks.py, budget.py) uses the same rules, and is never patient.
    """
    if environ is None:
        internal_tls.export_files()
    env = os.environ if environ is None else environ
    options = timeout_options(patient)
    username = env.get(USERNAME_ENV) or None
    if env.get(PASSWORD_FILE_ENV):
        options["credential_provider"] = _PasswordFile(env[PASSWORD_FILE_ENV], username)
    else:
        if env.get(PASSWORD_ENV):
            options["password"] = env[PASSWORD_ENV]
        if username:
            options["username"] = username
    if env.get(internal_tls.REDIS_TLS_ENV, "").strip().lower() in _ENABLED:
        options["ssl"] = True
        for option, file_env in (
            ("ssl_ca_certs", internal_tls.REDIS_CA_FILE_ENV),
            ("ssl_certfile", internal_tls.REDIS_CERT_FILE_ENV),
            ("ssl_keyfile", internal_tls.REDIS_KEY_FILE_ENV),
        ):
            if env.get(file_env):
                options[option] = env[file_env]
    return options


def hide_password(text):
    """Return `text` with the workflow group's Redis password masked."""
    password = os.environ.get(PASSWORD_ENV)
    return text.replace(password, "***") if password else text


REPLICA_FAILURES_LIMIT = 50
# A day: the CanyonOS API reports the last hour, and a quiet agent's record goes away.
REPLICA_FAILURES_TTL_SECONDS = 86400


def replica_failures_key(agent_name):
    """The list of an agent's replica failures, newest first, each a JSON object with
    `at` (epoch seconds), `replica_id` and `reason`. The replica writes its own reason
    when it gives up; the reconciler adds one for a replica that stopped reporting
    without one. The CanyonOS API reads it (workflow-groups.runtime.ts)."""
    return f"replica_failures:{agent_name}"


def record_replica_failure(client, agent_name, replica_id, reason, at=None):
    """Add a failure to `agent_name`'s list on the redis-py `client`, keeping the newest
    REPLICA_FAILURES_LIMIT."""
    key = replica_failures_key(agent_name)
    entry = {
        "at": time.time() if at is None else at,
        "replica_id": replica_id,
        "reason": reason,
    }
    pipe = client.pipeline(transaction=True)
    pipe.lpush(key, json.dumps(entry))
    pipe.ltrim(key, 0, REPLICA_FAILURES_LIMIT - 1)
    pipe.expire(key, REPLICA_FAILURES_TTL_SECONDS)
    pipe.execute()


# What write_unless_locked returns when `unless_ended` names a request that ended.
REQUEST_ENDED_REPLY = "request ended"


def write_unless_locked(
    client, request_id, *commands, once_key=None, unless_ended=None
):
    """Run `commands`, each a tuple of name, key and arguments (a dict for HSET's fields),
    as one step on the redis-py `client` unless cleanup has locked `request_id`. None
    when it has, so nothing was written; otherwise the last command's reply. Each key it
    writes expires REQUEST_KEY_TTL_SECONDS after its first write. With `once_key`, a key
    unique to this write, a second send of it writes nothing, so a write retried after a
    lost reply is not counted twice. With `unless_ended`, a root call's future hash,
    nothing is written when the Global Controller already ended the request
    (REQUEST_ENDED_FIELD): returns REQUEST_ENDED_REPLY. The check and the write are one
    step. Raises redis.ResponseError, writing nothing, when a value is over
    MAX_VALUE_BYTES."""
    args = [REQUEST_KEY_TTL_SECONDS]
    for name, key, *rest in commands:
        if rest and isinstance(rest[0], dict):
            rest = list(chain.from_iterable(rest[0].items()))
        args += [len(rest) + 2, name, key, *rest]
    lock = f"request:{request_id}:locked"
    once = [once_key] if once_key else []
    if unless_ended:
        reply = call_function(
            client, "write_unless_ended", [lock, unless_ended, *once], args
        )
        return REQUEST_ENDED_REPLY if _text(reply) == REQUEST_ENDED_REPLY else reply
    return call_function(client, "write_unless_locked", [lock, *once], args)


class RedisClient(object):
    """Redis utility for connecting to localhost with support for strings, hashes, and sets."""

    def __init__(self, host="localhost", port=6379, db=0, timeout=None, patient=False):
        """A `patient` client waits out a Redis outage of up to OUTAGE_WAIT_SECONDS: use
        it for work a caller waits on. With `timeout` seconds instead, a command that
        cannot connect or answer within it fails at once, with no retry."""
        self._options: dict[str, Any] = {
            "host": host,
            "port": port,
            "db": db,
            **connection_options(patient=patient),
        }
        if timeout is not None:
            self._options.update(
                socket_timeout=timeout,
                socket_connect_timeout=timeout,
                retry=Retry(NoBackoff(), 0),
            )
        self.client = self._new_client()
        self._once = None
        self._blocking = {}

    def _new_client(self, **overrides):
        client = redis.Redis(**{**self._options, **overrides})
        # IPv4 only: Docker Desktop's host.docker.internal also resolves to an unreachable IPv6 address.
        if self._options["host"] == "host.docker.internal":
            client.connection_pool.connection_kwargs["socket_type"] = socket.AF_INET
        return client

    def _once_client(self):
        """A client that never retries, for a pop: a pop that reached Redis but lost its
        answer must not be sent again, or a value is lost."""
        if self._once is None:
            self._once = self._new_client(retry=Retry(NoBackoff(), 0))
        return self._once

    def _blocking_client(self, block_seconds):
        """A client for a pop that blocks up to `block_seconds` (0 is forever), whose
        socket waits that long plus SOCKET_TIMEOUT_SECONDS, and which never retries."""
        if block_seconds not in self._blocking:
            wait = block_seconds + SOCKET_TIMEOUT_SECONDS if block_seconds else None
            self._blocking[block_seconds] = self._new_client(
                socket_timeout=wait, retry=Retry(NoBackoff(), 0)
            )
        return self._blocking[block_seconds]

    # --- String operations ---

    def set(self, key, value, nx=False, ex=None):
        """Set a key-value pair in Redis. With nx, returns False if the key already exists."""
        return self.client.set(key, value, nx=nx, ex=ex)

    def get(self, key):
        """Get a value by key from Redis. Returns None if key does not exist."""
        value = self.client.get(key)
        if value is not None:
            return self._decode(value)
        return None

    def mget(self, keys):
        """The value of each key in `keys`, in one round trip; None for a missing one."""
        return [
            self._decode(value) if value is not None else None
            for value in self.client.mget(keys)
        ]

    def delete(self, *keys):
        """Delete one or more keys from Redis."""
        self.client.delete(*keys)

    def setnx(self, key, value):
        """Set key to value only if it does not already exist. Returns True if set, False otherwise."""
        return self.client.setnx(key, value)

    def lock(self, name, timeout):
        """A Redis mutex, usable as a context manager, that expires after timeout seconds."""
        return self.client.lock(name, timeout=timeout, blocking_timeout=timeout)

    def expire(self, key, seconds, nx=False):
        """Set a TTL (in seconds) on a key. No-op if the key does not exist."""
        # Raw command because redis-py only takes nx= from 4.2.
        return self.client.execute_command(
            "EXPIRE", key, seconds, *(["NX"] if nx else [])
        )

    def ttl(self, key):
        """Seconds left before a key expires: -1 when it never does, -2 when it is gone."""
        return self.client.ttl(key)

    # --- List operations ---

    def lpush(self, key, *values):
        """Push one or more values onto the head of a list."""
        self.client.lpush(key, *values)

    def lrem(self, key, count, value):
        """Remove up to `count` copies of `value` from a list (all of them with 0);
        returns how many it removed."""
        return self.client.lrem(key, count, value)

    def rpop(self, key):
        """Pop one value off the tail of a list. Returns None if the list is empty."""
        value = self._once_client().rpop(key)
        if isinstance(value, (bytes, str)):
            return self._decode(value)
        return None

    def brpop(self, key, timeout=0):
        """Pop off the tail of a list, blocking up to timeout seconds. None on timeout."""
        result = self._blocking_client(timeout).brpop(key, timeout=timeout)
        if result is not None:
            return self._decode(result[1])
        return None

    # --- Hash operations ---

    def hset(self, name, field, value):
        """Set a single field in a hash."""
        self.client.hset(name, field, value)

    def hset_multiple(self, name, mapping):
        """Set multiple fields in a hash at once."""
        self.client.hset(name, mapping=mapping)

    def replace_hash(self, name, mapping):
        """Make hash `name` hold exactly `mapping`, in one transaction, so no field of
        an earlier value survives."""
        pipe = self.client.pipeline(transaction=True)
        pipe.delete(name)
        pipe.hset(name, mapping=mapping)
        pipe.execute()

    def set_with_hash(self, key, value, name, mapping):
        """Set a string key and hash fields together in one transaction."""
        pipe = self.client.pipeline(transaction=True)
        pipe.set(key, value)
        pipe.hset(name, mapping=mapping)
        pipe.execute()

    def hdel(self, name, *fields):
        """Remove one or more fields from a hash."""
        self.client.hdel(name, *fields)

    def hincrby(self, name, field, amount=1):
        """Atomically increment a hash field by the given amount."""
        return self.client.hincrby(name, field, amount)

    def hget(self, name, field):
        """Get a single field from a hash. Returns None if field does not exist."""
        value = self.client.hget(name, field)
        if value is not None:
            return self._decode(value)
        return None

    def hgetall(self, name):
        """Get all fields and values from a hash."""
        data = self.client.hgetall(name)
        return {self._decode(k): self._decode(v) for k, v in data.items()}

    def hashes(self, names):
        """Every hash in `names`, each read whole, in one round trip; a missing one
        reads as empty. Redis holds every reply in memory until all are read, so keep
        `names` to a batch."""
        pipe = self.client.pipeline(transaction=False)
        for name in names:
            pipe.hgetall(name)
        return [
            {self._decode(k): self._decode(v) for k, v in data.items()}
            for data in pipe.execute()
        ]

    # --- Set operations ---

    def sadd(self, name, *values):
        """Add one or more members to a set."""
        self.client.sadd(name, *values)

    def srem(self, name, *values):
        """Remove one or more members from a set."""
        self.client.srem(name, *values)

    def smembers(self, name):
        """Get all members of a set."""
        return {self._decode(v) for v in self.client.smembers(name)}

    def sets(self, names):
        """Every set in `names`, each read whole, in one round trip; a missing one
        reads as empty."""
        pipe = self.client.pipeline(transaction=False)
        for name in names:
            pipe.smembers(name)
        return [{self._decode(v) for v in members} for members in pipe.execute()]

    # --- List operations ---

    def push_capped(self, name, value, max_length):
        """Prepend a value to a list and drop everything past max_length, in one round trip."""
        pipe = self.client.pipeline()
        pipe.lpush(name, value)
        pipe.ltrim(name, 0, max_length - 1)
        pipe.execute()

    def lrange(self, name, start=0, end=-1):
        """Get a range of list values, newest first for lists written by push_capped."""
        return [self._decode(v) for v in self.client.lrange(name, start, end)]

    # --- Scan operations ---

    def scan_keys(self, pattern):
        """Scan for keys matching a glob pattern. Returns a list of matching key strings."""
        keys = []
        cursor = 0
        while True:
            cursor, batch = self.client.scan(cursor, match=pattern, count=100)
            keys.extend(self._decode(k) for k in batch)
            if cursor == 0:
                break
        return keys

    # --- Helper ---

    def _decode(self, value: bytes | str) -> str:
        if isinstance(value, bytes):
            return value.decode("utf-8")
        return value
