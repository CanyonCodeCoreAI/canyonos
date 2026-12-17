# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A Global Controller that crashes comes back: Docker starts its container again, even
after the reloads of test_8_sync, the restarted controller is up again, and the deploy
answers. So does a Redis that crashes, with every key it had (AOF on its data volume),
those written in a transaction included, and a request sent just before it crashed
still finishes. test_9_teardown then checks its stop still removes everything, Redis
and its data included."""

import time

import pytest

from ..harness import (
    canyonos,
    docker,
    finished,
    greets,
    poll,
    submit,
    workflow_group_containers,
    workflow_group_redis,
)

pytestmark = pytest.mark.trait("lifecycle")

RESTART_TIMEOUT = 300
STARTED = "Global controller started"


def test_a_crashed_global_controller_is_started_again(recorder, deployed):
    controller = f"{deployed.group}-global-controller"
    policy = docker(
        recorder, ["inspect", "-f", "{{.HostConfig.RestartPolicy.Name}}", controller]
    ).output.strip()
    assert policy == "on-failure", policy

    # From inside, as a crash would: Docker never restarts a container `docker kill` stopped.
    docker(recorder, ["exec", controller, "sh", "-c", "kill -KILL -1"], check=False)

    def up_again():
        restarts = docker(
            recorder, ["inspect", "-f", "{{.RestartCount}}", controller]
        ).output.strip()
        logs = docker(recorder, ["logs", controller]).output
        if restarts != "1" or logs.count(STARTED) != 2:
            return False
        status = canyonos(recorder, ["status", "--json"], cwd=deployed.dir, check=False)
        return status.code == 0 and status.json()["phase"] == "up"

    poll(up_again, timeout=RESTART_TIMEOUT, what="the Global Controller up again")
    greets(recorder, deployed.dir, "after a crash")


def test_a_crashed_redis_is_started_again_with_its_keys(recorder, deployed):
    container = f"{deployed.group}-redis-localhost"
    policy = docker(
        recorder, ["inspect", "-f", "{{.HostConfig.RestartPolicy.Name}}", container]
    ).output.strip()
    assert policy == "unless-stopped", policy
    restarts = docker(
        recorder, ["inspect", "-f", "{{.RestartCount}}", container]
    ).output.strip()
    redis = workflow_group_redis(recorder, deployed.dir)
    redis.set("e2e:survives-a-crash", "yes")
    # And one written in a transaction, as replica records and routing are: Redis
    # replays a transaction from its disk only when its default user may run it.
    transaction = redis.pipeline(transaction=True)
    transaction.set("e2e:transaction-survives-a-crash", "yes")
    transaction.execute()
    # Appended to its disk within a second (appendfsync everysec).
    time.sleep(2)

    # A crash, as a fault in Redis would end it: Redis is its container's PID 1, which
    # takes no SIGKILL from inside, and Docker never restarts one `docker kill` stopped.
    docker(recorder, ["exec", container, "kill", "-SEGV", "1"], check=False)

    def up_again():
        now = docker(
            recorder, ["inspect", "-f", "{{.RestartCount}}", container]
        ).output.strip()
        if now == restarts:
            return False
        try:
            redis = workflow_group_redis(recorder, deployed.dir)
            return (
                redis.get("e2e:survives-a-crash") == "yes"
                and redis.get("e2e:transaction-survives-a-crash") == "yes"
            )
        except Exception:
            return False

    poll(up_again, timeout=RESTART_TIMEOUT, what="Redis up again with its keys")
    greets(recorder, deployed.dir, "after Redis crashed")


def test_a_request_running_while_redis_restarts_still_finishes(recorder, deployed):
    """A request sent just before Redis crashes finishes: its replicas wait out the
    restart (redis_client.OUTAGE_WAIT_SECONDS) instead of failing its calls, and none
    of them restarts."""
    container = f"{deployed.group}-redis-localhost"

    def restarts():
        names = workflow_group_containers(recorder, deployed.group)
        return {
            name: docker(
                recorder, ["inspect", "-f", "{{.RestartCount}}", name]
            ).output.strip()
            for name in names
            if name != container
        }

    before = restarts()
    redis_restarts = docker(
        recorder, ["inspect", "-f", "{{.RestartCount}}", container]
    ).output.strip()
    request_id = submit(recorder, deployed.endpoint, deployed.query)
    docker(recorder, ["exec", container, "kill", "-SEGV", "1"], check=False)
    poll(
        lambda: (
            docker(
                recorder, ["inspect", "-f", "{{.RestartCount}}", container]
            ).output.strip()
            != redis_restarts
        ),
        timeout=RESTART_TIMEOUT,
        what="Redis restarted",
    )
    status = finished(
        recorder,
        deployed.endpoint,
        request_id,
        timeout=deployed.workflow.timeout + RESTART_TIMEOUT,
    )
    assert status["status"] == "done", status
    assert restarts() == before, "replicas restarted with Redis"
