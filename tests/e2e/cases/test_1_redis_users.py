# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Each component signs in to the workflow group's Redis as its own user, with only the
access it needs (core's controller/utils/redis_users.py): nobody gets in without a user,
an agent, where the customer's code runs, writes only a request's own keys, reads only
those and the configuration it acts on, and runs no script of its own, the metrics
collector only its machine's metrics, no user runs admin commands, and only the Global
Controller's reads INFO, to watch Redis's memory. Each container
holds only its own user's password, and none is on a command line."""

import json

import pytest
import redis

from canyonos_core.controller.utils.redis_client import (
    MAX_VALUE_BYTES,
    record_replica_failure,
    replica_failures_key,
    write_unless_locked,
)

from ..harness import (
    docker,
    poll,
    redis_password,
    workflow_group_containers,
    workflow_group_redis,
)

USERS = ("controller", "agent", "dashboard", "metrics")


def _refused(call):
    """True when Redis refused `call` for want of a permission."""
    try:
        call()
    except redis.exceptions.NoPermissionError:
        return True
    return False


def test_nobody_signs_in_without_a_user(recorder, deployed):
    pool = workflow_group_redis(recorder, deployed.dir).connection_pool
    # The same connection, TLS included, with no user: an open default user would answer.
    anonymous = {
        name: value
        for name, value in pool.connection_kwargs.items()
        if name not in ("username", "password")
    }
    store = redis.Redis(
        connection_pool=redis.ConnectionPool(
            connection_class=pool.connection_class, **anonymous
        )
    )
    # NOAUTH, which redis-py raises as this; an open default user would answer PONG.
    with pytest.raises(redis.exceptions.AuthenticationError):
        store.ping()
    # Nor as the default user with any user's password.
    password = redis_password(recorder, deployed.dir)
    with pytest.raises(redis.exceptions.AuthenticationError):
        store.execute_command("AUTH", "default", password)


def test_an_agent_writes_only_a_requests_own_keys(recorder, deployed):
    agent = workflow_group_redis(recorder, deployed.dir, "agent")
    assert agent.set("future:e2e-users", "ok")
    agent.delete("future:e2e-users")
    # A replica that gives up records why, for the CanyonOS API to report.
    record_replica_failure(agent, "e2e-users", "e2e-users-00000000", "probe")
    agent.delete(replica_failures_key("e2e-users"))
    # It reads the routing, governance and prompts it acts on.
    agent.hgetall("routing_table:addresses")
    agent.get("governance:config")
    agent.get("prompts:config")
    for name, call in {
        "SET routing_table:up": lambda: agent.set("routing_table:up", "x"),
        "HSET governance:config": lambda: agent.hset("governance:config", "x", "y"),
        "SET auth:api_key_hash": lambda: agent.set("auth:api_key_hash", "x"),
        "GET auth:api_key_hash": lambda: agent.get("auth:api_key_hash"),
        "GET endpoint:webhooks": lambda: agent.get("endpoint:webhooks"),
        "HGETALL agent_instance:x": lambda: agent.hgetall("agent_instance:x"),
        "FLUSHALL": agent.flushall,
        "CONFIG GET": lambda: agent.config_get("maxmemory"),
        "INFO": lambda: agent.info("memory"),
        "PUBLISH elsewhere": lambda: agent.publish("elsewhere", "x"),
    }.items():
        assert _refused(call), f"the agent user may run {name}"


def test_an_agent_runs_only_canyonos_functions(recorder, deployed):
    agent = workflow_group_redis(recorder, deployed.dir, "agent")
    endless = "while true do end"
    for name, call in {
        "EVAL": lambda: agent.eval(endless, 0),
        "SCRIPT LOAD": lambda: agent.script_load(endless),
        "FUNCTION LOAD": lambda: agent.function_load(
            f"#!lua name=e2e\nredis.register_function('e2e', function() {endless} end)"
        ),
        "FUNCTION DELETE": lambda: agent.function_delete("canyonos"),
    }.items():
        assert _refused(call), f"the agent user may run {name}"
    # The Global Controller's library, which every request write goes through.
    request_id = "e2e-users"
    try:
        assert (
            write_unless_locked(agent, request_id, ("SET", "future:e2e-users", "ok"))
            == "OK"
        )
        assert agent.get("future:e2e-users") == "ok"
        with pytest.raises(redis.exceptions.ResponseError, match="VALUE_TOO_LARGE"):
            write_unless_locked(
                agent,
                request_id,
                ("SET", "future:e2e-users", "x" * (MAX_VALUE_BYTES + 1)),
            )
        assert agent.get("future:e2e-users") == "ok"
        # A key outside an agent's own is refused inside a function too.
        with pytest.raises(redis.exceptions.ResponseError):
            write_unless_locked(agent, request_id, ("SET", "auth:api_key_hash", "x"))
    finally:
        agent.delete("future:e2e-users")


def test_the_metrics_collector_writes_only_its_machines_metrics(recorder, deployed):
    metrics = workflow_group_redis(recorder, deployed.dir, "metrics")
    metrics.hset("machine:e2e-users:metrics", "probe", "1")  # Raises if refused.
    assert _refused(lambda: metrics.get("future:anything"))
    assert _refused(lambda: metrics.hset("routing_table:addresses", "x", "y"))


def test_no_user_runs_admin_commands(recorder, deployed):
    for user in ("controller", "dashboard"):
        store = workflow_group_redis(recorder, deployed.dir, user)
        assert _refused(store.flushall), f"the {user} user may run FLUSHALL"
        assert _refused(lambda: store.config_get("dir")), f"{user}: CONFIG GET"


def test_only_the_global_controller_reads_redis_memory(recorder, deployed):
    controller = workflow_group_redis(recorder, deployed.dir, "controller")
    # redis_container.MAXMEMORY: 300 MB, 60% of the container's 512 MiB.
    assert controller.info("memory")["maxmemory"] == 300 * 1024 * 1024
    dashboard = workflow_group_redis(recorder, deployed.dir, "dashboard")
    assert _refused(lambda: dashboard.info("memory")), "the dashboard user may run INFO"
    # What the Global Controller publishes of it, which the dashboard user reads.
    poll(
        lambda: dashboard.hget("redis:memory", "observed_at"),
        timeout=60,
        what="Redis's memory published",
    )
    assert int(dashboard.hget("redis:memory", "max")) == 300 * 1024 * 1024


def test_each_container_holds_only_its_own_login(recorder, deployed):
    passwords = {user: redis_password(recorder, deployed.dir, user) for user in USERS}
    containers = workflow_group_containers(recorder, deployed.group)
    inspected = docker(
        recorder,
        [
            "inspect",
            "-f",
            "{{.Name}}\t{{json .Config.Env}}\t{{json .Args}}",
            *containers,
        ],
    ).output.splitlines()
    agents = 0
    for line in inspected:
        name, env, args = line.split("\t")
        name = name.lstrip("/")
        variables = dict(entry.partition("=")[::2] for entry in json.loads(env))
        held = {user for user, password in passwords.items() if password in env}
        assert not any(p in args for p in passwords.values()), (
            f"a password in {name}'s command"
        )
        if name.endswith("-global-controller"):
            # Its own, read from the login volume for each connection.
            assert variables.get("CANYONOS_REDIS_USERNAME") == "controller", name
            assert not held, (name, held)
        elif "-redis-" in name:
            # Only the users' SHA-256 hashes.
            assert not held, (name, held)
        elif "-metrics-" in name:
            assert variables.get("CANYONOS_REDIS_USERNAME") == "metrics", name
            assert held == {"metrics"}, (name, held)
        elif "CANYONOS_REPLICA_AGENT" in variables:
            # An agent or the endpoint signs in as the agent user; a database, which
            # runs a stock image, not at all.
            if variables.get("CANYONOS_REDIS_USERNAME") == "agent":
                agents += 1
                assert held == {"agent"}, (name, held)
            else:
                assert "CANYONOS_REDIS_USERNAME" not in variables and not held, name
    assert agents, "no replica signs in as the agent user"
