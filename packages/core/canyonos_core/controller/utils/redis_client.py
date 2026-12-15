# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Redis client used across the runtime: wraps redis-py and returns decoded strings."""

import os
import shlex
import socket
from itertools import chain

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

try:
    from canyonos_core.controller.utils import internal_tls
except ImportError:
    import canyonos_internal_tls as internal_tls

PASSWORD_ENV = "CANYONOS_REDIS_PASSWORD"
_ENABLED = {"1", "true", "yes", "on"}
# Where a Redis container on Docker keeps the certificate it was given.
SERVER_TLS_DIR = "/tmp/canyonos-tls"
_SERVER_TLS_FILES = (
    (internal_tls.CA_CERT_ENV, "ca.crt"),
    (internal_tls.CERT_ENV, "tls.crt"),
    (internal_tls.KEY_ENV, "tls.key"),
)
# Runs the commands in ARGV, each after its argument count, unless the request lock KEYS[1] exists; the last one's reply.
_WRITE_UNLESS_LOCKED_SCRIPT = """
if redis.call('EXISTS', KEYS[1]) == 1 then
    return false
end
local i, reply = 1, false
while i <= #ARGV do
    local count = tonumber(ARGV[i])
    reply = redis.call(unpack(ARGV, i + 1, i + count))
    i = i + count + 1
end
return reply
"""
# Registered once on an unconnected client, so each call sends EVALSHA on its own client.
_write_unless_locked = redis.Redis().register_script(_WRITE_UNLESS_LOCKED_SCRIPT)


def connection_options(environ=None):
    """Password, username and TLS for a Redis that requires them, from the
    CANYONOS_REDIS_* variables. On Docker, EC2 included, and on Kubernetes the container's
    own certificate (`internal_tls`) sets them: TLS with the workflow group's CA and a
    client certificate. A managed Redis can set them directly. None set means a plain
    connection. Timeouts and retries stay redis-py's
    defaults unless `RedisClient` is given a `timeout`. The LLM gateway
    (llm_gateway/hooks.py) uses the same rules.
    """
    if environ is None:
        internal_tls.export_files()
    env = os.environ if environ is None else environ
    options = {}
    if env.get(PASSWORD_ENV):
        options["password"] = env[PASSWORD_ENV]
    if env.get("CANYONOS_REDIS_USERNAME"):
        options["username"] = env["CANYONOS_REDIS_USERNAME"]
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


def password_env_args(local=True):
    """The `docker run` args that give a container the workflow group's Redis password. A local
    `docker` copies it from this process's environment, which keeps it off the command
    line; one run over SSH needs the value."""
    password = os.environ.get(PASSWORD_ENV)
    if not password:
        return []
    return ["-e", PASSWORD_ENV if local else f"{PASSWORD_ENV}={password}"]


def redis_server_command(port, local=True, tls=False):
    """The command a Redis container runs on `port`, requiring the workflow group's password. A
    local one reads it from the environment `password_env_args` gives the container, and
    goes through the image's entrypoint, which starts Redis as its own user, not root.

    With `tls`, Redis serves `port` over TLS alone and takes only clients with a
    certificate the workflow group's CA signed. The container first writes the
    certificate it was given (`internal_ca.certificate_env_file_args`) to files Redis's
    user reads."""
    password = os.environ.get(PASSWORD_ENV)
    if tls:
        command = [
            "redis-server",
            "--port",
            "0",
            "--tls-port",
            str(port),
            "--tls-ca-cert-file",
            f"{SERVER_TLS_DIR}/ca.crt",
            "--tls-cert-file",
            f"{SERVER_TLS_DIR}/tls.crt",
            "--tls-key-file",
            f"{SERVER_TLS_DIR}/tls.key",
            "--tls-auth-clients",
            "yes",
        ]
    else:
        command = ["redis-server", "--port", str(port)]
    if not password and not tls:
        return command
    if not local and not tls:
        return [*command, "--requirepass", password]
    setup = ""
    if tls:
        writes = " && ".join(
            f'printf %s "${env_name}" | base64 -d > {SERVER_TLS_DIR}/{file_name}'
            for env_name, file_name in _SERVER_TLS_FILES
        )
        setup = (
            f"umask 077 && mkdir -p {SERVER_TLS_DIR} && {writes} "
            f"&& chown -R redis {SERVER_TLS_DIR} && "
        )
    if not password:
        requirepass = ""
    elif local:
        requirepass = f' --requirepass "${PASSWORD_ENV}"'
    else:
        requirepass = f" --requirepass {shlex.quote(password)}"
    return [
        "sh",
        "-c",
        f"{setup}exec docker-entrypoint.sh {' '.join(command)}{requirepass}",
    ]


def hide_password(text):
    """Return `text` with the workflow group's Redis password masked."""
    password = os.environ.get(PASSWORD_ENV)
    return text.replace(password, "***") if password else text


def write_unless_locked(client, request_id, *commands):
    """Run `commands`, each a tuple of name, key and arguments (a dict for HSET's fields),
    as one step on the redis-py `client` unless cleanup has locked `request_id`. None
    when it has, so nothing was written; otherwise the last command's reply."""
    args = []
    for name, key, *rest in commands:
        if rest and isinstance(rest[0], dict):
            rest = list(chain.from_iterable(rest[0].items()))
        args += [len(rest) + 2, name, key, *rest]
    return _write_unless_locked(
        keys=[f"request:{request_id}:locked"], args=args, client=client
    )


class RedisClient(object):
    """Redis utility for connecting to localhost with support for strings, hashes, and sets."""

    def __init__(self, host="localhost", port=6379, db=0, timeout=None):
        """With `timeout` seconds, a command that cannot connect or answer within it
        fails at once, with no retry, instead of waiting out redis-py's ten retries;
        no retry also keeps a pop that reached Redis from being sent twice."""
        bounded = (
            {}
            if timeout is None
            else {
                "socket_timeout": timeout,
                "socket_connect_timeout": timeout,
                "retry": Retry(NoBackoff(), 0),
            }
        )
        self.client = redis.Redis(
            host=host, port=port, db=db, **connection_options(), **bounded
        )
        # IPv4 only: Docker Desktop's host.docker.internal also resolves to an unreachable IPv6 address.
        if host == "host.docker.internal":
            self.client.connection_pool.connection_kwargs["socket_type"] = (
                socket.AF_INET
            )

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
        value = self.client.rpop(key)
        if isinstance(value, (bytes, str)):
            return self._decode(value)
        return None

    def brpop(self, key, timeout=0):
        """Pop off the tail of a list, blocking up to timeout seconds. None on timeout."""
        result = self.client.brpop(key, timeout=timeout)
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

    def lists(self, names):
        """Every list in `names`, each read whole, in one round trip; a missing one
        reads as empty."""
        pipe = self.client.pipeline(transaction=False)
        for name in names:
            pipe.lrange(name, 0, -1)
        return [[self._decode(v) for v in values] for values in pipe.execute()]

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
