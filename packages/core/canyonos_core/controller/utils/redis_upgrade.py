# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A Redis an older CanyonOS started on this machine, before Redis users
(redis_users.py): it has one password, for its default user, and no ACL file. The
Global Controller replaces it with a Redis that has users, and moves its keys over
(global_controller.py, _take_down_old_redis).

Its keys are copied by type, not with DUMP and RESTORE or its RDB file: an older
CanyonOS ran `redis:alpine`, which may be a newer Redis than REDIS_IMAGE, whose data
files and DUMP payloads REDIS_IMAGE can't read.
"""

import json
from typing import NamedTuple, Optional

import redis

from canyonos_core.controller.utils.redis_client import (
    PASSWORD_ENV,
    connection_options,
)

# How many keys each SCAN step and each write batch covers.
_BATCH = 500


class OldRedis(NamedTuple):
    """How to reach a Redis an older CanyonOS started: the port it serves, its one
    password, if any, and whether it serves TLS."""

    port: int
    password: Optional[str]
    tls: bool


def old_redis(name, run):
    """The Redis container `name` when an older CanyonOS started it: one with no ACL file
    on its command line. None when there is no such container or this CanyonOS
    started it. `run(cmd)` runs a command on its machine."""
    result = run(["docker", "inspect", "-f", "{{json .Config}}", name])
    if result.returncode != 0:
        return None
    config = json.loads(result.stdout)
    command = config.get("Cmd") or []
    text = " ".join(command)
    if "redis-server" not in text or "--aclfile" in text:
        return None
    env = dict(entry.partition("=")[::2] for entry in config.get("Env") or [])
    password = env.get(PASSWORD_ENV)
    # Started over SSH, an older CanyonOS put the password on the command line.
    if "--requirepass" in command:
        value = command[command.index("--requirepass") + 1]
        if not value.startswith("$"):
            password = value
    if "--requirepass" not in text:
        password = None
    tls = "--tls-port" in text
    words = text.split()
    flag = "--tls-port" if tls else "--port"
    if flag not in words:
        return None
    return OldRedis(int(words[words.index(flag) + 1]), password or None, tls)


def client(old, host):
    """A redis-py client of the old Redis at `host`, signed in with its one
    password, with this process's certificate when it serves TLS."""
    options = {
        name: value
        for name, value in connection_options().items()
        if name not in ("credential_provider", "username", "password")
        and (old.tls or not name.startswith("ssl"))
    }
    return redis.Redis(host=host, port=old.port, password=old.password, **options)


def read_keys(source):
    """Every key of the redis-py client `source`'s Redis, as (key, type, value,
    milliseconds left or -1): a string's bytes, a hash's or a sorted set's dict, a list's
    or a set's list. A key that expires while it is read is left out. Raises
    RuntimeError for a type it can't copy."""
    keys = []
    for batch in _batches(source.scan_iter(count=_BATCH)):
        pipe = source.pipeline(transaction=False)
        for key in batch:
            pipe.type(key)
        types = [_text(kind) for kind in pipe.execute()]
        pipe = source.pipeline(transaction=False)
        for key, kind in zip(batch, types):
            if kind == "string":
                pipe.get(key)
            elif kind == "hash":
                pipe.hgetall(key)
            elif kind == "list":
                pipe.lrange(key, 0, -1)
            elif kind == "set":
                pipe.smembers(key)
            elif kind == "zset":
                pipe.zrange(key, 0, -1, withscores=True)
            elif kind == "none":
                pipe.exists(key)
            else:
                raise RuntimeError(
                    f"Key {_text(key)} is a Redis {kind}, which CanyonOS can't move"
                )
            pipe.pttl(key)
        replies = pipe.execute()
        for index, (key, kind) in enumerate(zip(batch, types)):
            value, ttl = replies[2 * index], replies[2 * index + 1]
            if kind == "none" or ttl == -2 or value in (None, {}, []):
                continue
            if kind == "set":
                value = list(value)
            elif kind == "zset":
                value = dict(value)
            keys.append((key, kind, value, ttl))
    return keys


def write_keys(target, keys):
    """Write `keys`, as read_keys returns them, with the redis-py client `target`,
    each with the time it had left."""
    for batch in _batches(keys):
        pipe = target.pipeline(transaction=False)
        for key, kind, value, ttl in batch:
            pipe.delete(key)
            if kind == "string":
                pipe.set(key, value)
            elif kind == "hash":
                pipe.hset(key, mapping=value)
            elif kind == "list":
                pipe.rpush(key, *value)
            elif kind == "set":
                pipe.sadd(key, *value)
            else:
                pipe.zadd(key, value)
            if ttl > 0:
                pipe.pexpire(key, ttl)
        pipe.execute()


def _batches(items):
    batch = []
    for item in items:
        batch.append(item)
        if len(batch) == _BATCH:
            yield batch
            batch = []
    if batch:
        yield batch


def _text(value):
    return value.decode() if isinstance(value, bytes) else value
