# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos config rotate-redis-password` on Docker (core's reconciler/redis_rotation.py): each
Redis user gets a new password while Redis keeps running, the containers that held an old
one are replaced, the old ones stop working, and the dashboard takes its new one by
itself. After test_9_crash, so the Redis rotated is one that started again from its ACL
file."""

import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from ..harness import (
    canyonos,
    docker,
    greets,
    redis_client_files,
    redis_password,
    redis_port,
    workflow_group_containers,
    workflow_group_redis,
)

pytestmark = pytest.mark.trait("lifecycle")

USERS = ("controller", "agent", "dashboard", "metrics")
# Where the reconciler keeps a rotation's progress (core's reconciler/state.py).
ROTATION_KEY = "reconciler:redis_password_rotation"


def _signs_in(store, user, password):
    """True when Redis takes `password` for `user`."""
    try:
        return store.execute_command("AUTH", user, password) in (True, b"OK", "OK")
    except redis.exceptions.AuthenticationError:
        return False


def _connection(port, files, user, password):
    """One connection to the workflow group's Redis as `user`, which never opens another."""
    tls = (
        {
            "ssl": True,
            "ssl_ca_certs": files["ca"],
            "ssl_certfile": files["cert"],
            "ssl_keyfile": files["key"],
        }
        if files
        else {}
    )
    return redis.Redis(
        host="127.0.0.1",
        port=port,
        username=user,
        password=password,
        decode_responses=True,
        single_connection_client=True,
        retry=Retry(NoBackoff(), 0),
        **tls,
    )


def _logged_in(recorder, group):
    """The containers that sign in with a password in their env, {name: (id, user)}."""
    names = list(workflow_group_containers(recorder, group))
    inspected = docker(
        recorder, ["inspect", "-f", "{{.Name}}\t{{.Id}}\t{{json .Config.Env}}", *names]
    ).output.splitlines()
    held = {}
    for line in inspected:
        name, container_id, env = line.split("\t")
        variables = dict(entry.partition("=")[::2] for entry in json.loads(env))
        if variables.get("CANYONOS_REDIS_PASSWORD"):
            held[name.lstrip("/")] = (
                container_id,
                variables.get("CANYONOS_REDIS_USERNAME"),
            )
    return held


def test_a_rotation_gives_every_redis_user_a_new_password(recorder, deployed):
    container = f"{deployed.group}-redis-localhost"
    redis_before = docker(
        recorder, ["inspect", "-f", "{{.Id}} {{.RestartCount}}", container]
    ).output.strip()
    old = {user: redis_password(recorder, deployed.dir, user) for user in USERS}
    held_before = _logged_in(recorder, deployed.group)
    assert {user for _, user in held_before.values()} == {"agent", "metrics"}

    rotated = canyonos(
        recorder, ["config", "rotate-redis-password"], cwd=deployed.dir, timeout=900
    )
    assert rotated.code == 0, rotated.output

    new = {user: redis_password(recorder, deployed.dir, user) for user in USERS}
    store = workflow_group_redis(recorder, deployed.dir)
    for user in USERS:
        assert new[user] and new[user] != old[user], user
        assert _signs_in(store, user, new[user]), f"{user}'s new password is refused"
        assert not _signs_in(store, user, old[user]), f"{user}'s old password works"
    # Nothing restarted Redis.
    assert (
        docker(
            recorder, ["inspect", "-f", "{{.Id}} {{.RestartCount}}", container]
        ).output.strip()
        == redis_before
    )
    # A container started with an old password is gone; each one now holds its new one.
    held_after = _logged_in(recorder, deployed.group)
    assert not {container_id for container_id, _ in held_before.values()} & {
        container_id for container_id, _ in held_after.values()
    }
    assert {user for _, user in held_after.values()} == {"agent", "metrics"}
    # No login file is left of the rotation.
    volume = f"{deployed.group}-redis-login"
    listed = docker(
        recorder,
        [
            "run",
            "--rm",
            "-v",
            f"{volume}:/s:ro",
            "--entrypoint",
            "ls",
            "redis:7.4-alpine",
            "-A",
            "/s",
        ],
    ).output.split()
    assert sorted(listed) == sorted(USERS), listed

    # The dashboard reads the group's Redis with its new password, which it took by itself.
    status = canyonos(recorder, ["status", "--json"], cwd=deployed.dir)
    report = status.json()
    assert report["agents"], report
    assert report["redis_password_rotation"]["state"] == "rotated", report
    assert not [error for error in report["errors"] if "Redis" in error], report
    greets(recorder, deployed.dir, "after a Redis password rotation")

    # Another one is taken once this one ended. A dashboard connection made while it runs,
    # with the dashboard's password from before it, is closed at its end too.
    port = redis_port(recorder, deployed.dir)
    files = redis_client_files(recorder, deployed.dir)
    progress = _connection(port, files, "controller", new["controller"])
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(
            canyonos,
            recorder,
            ["config", "rotate-redis-password"],
            cwd=deployed.dir,
            timeout=900,
        )
        while progress.hget(ROTATION_KEY, "phase") != "replacing":
            assert not running.done(), "the rotation never replaced a container"
            time.sleep(0.2)
        dashboard = _connection(port, files, "dashboard", new["dashboard"])
        dashboard.ping()
        again = running.result()
    assert again.code == 0, again.output
    with pytest.raises(redis.exceptions.ConnectionError):
        dashboard.ping()
    assert redis_password(recorder, deployed.dir, "agent") != new["agent"]
