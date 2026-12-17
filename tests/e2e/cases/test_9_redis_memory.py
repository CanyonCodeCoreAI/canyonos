# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A workflow group's Redis stays within its memory (core's
controller/utils/redis_memory.py). Redis has a limit of 300 MB, 60% of its container's
512 MiB. Filled with junk keys to 88%, the Global Controller warns and the CanyonOS API
refuses new calls with 503; once the junk is gone, Redis is back under 80% and calls run
again. Redis never restarts for it. After test_9_crash, so the Redis filled is one that
started again."""

import time
import uuid

import pytest

from ..harness import (
    deployed_endpoint,
    docker,
    greets,
    http,
    poll,
    workflow_group_redis,
)

pytestmark = pytest.mark.trait("lifecycle")

# redis_container.MAXMEMORY, in bytes.
MAXMEMORY = 300 * 1024 * 1024
FILLED = 0.88
REFUSED = 0.85
CLEANUP = 0.80
# The Global Controller reads Redis's memory every poll (5 s).
TIMEOUT = 120
JUNK = "x" * (1024 * 1024)


def _ratio(store):
    info = store.info("memory")
    return info["used_memory"] / info["maxmemory"]


def _remove(store, pattern):
    """Delete every key matching `pattern`, found with SCAN (KEYS is refused)."""
    keys = list(store.scan_iter(match=pattern, count=500))
    for start in range(0, len(keys), 500):
        store.delete(*keys[start : start + 500])


def test_a_nearly_full_redis_refuses_new_calls_and_frees_memory(recorder, deployed):
    container = f"{deployed.group}-redis-localhost"
    controller = f"{deployed.group}-global-controller"

    def redis_run():
        return docker(
            recorder, ["inspect", "-f", "{{.Id}} {{.RestartCount}}", container]
        ).output.strip()

    before = redis_run()
    store = workflow_group_redis(recorder, deployed.dir)
    assert store.info("memory")["maxmemory"] == MAXMEMORY
    endpoint = deployed_endpoint(recorder, deployed.dir)
    prefix = f"e2e-junk-{uuid.uuid4().hex[:8]}"
    filled_at = int(time.time()) - 1
    try:
        count = 0
        while _ratio(store) < FILLED:
            pipe = store.pipeline(transaction=False)
            for _ in range(16):
                pipe.set(f"{prefix}:{count}", JUNK)
                count += 1
            pipe.execute()

        def refused():
            call = http(
                recorder,
                "POST",
                f"{endpoint.url}/{endpoint.route}",
                json={endpoint.argument: deployed.query},
                headers=endpoint.headers,
                check=False,
            )
            return call if call.code == 503 else None

        call = poll(refused, timeout=TIMEOUT, interval=2, what="a new call refused")
        body = call.json()
        assert body["error_name"] == "runtime.redis_full", body
        assert "full. New calls are refused." in body["error"], body
        assert int(store.hget("redis:memory", "refused_calls") or 0) >= 1
        assert float(store.hget("redis:memory", "ratio")) >= REFUSED

        _remove(store, f"{prefix}:*")
        poll(
            lambda: (
                _ratio(store) < CLEANUP
                and float(store.hget("redis:memory", "ratio")) < CLEANUP
            ),
            timeout=TIMEOUT,
            interval=2,
            what="Redis under 80% of its memory limit",
        )

        assert redis_run() == before, "Redis restarted"
        logs = docker(recorder, ["logs", "--since", str(filled_at), controller]).output
        assert "of its memory limit. CanyonOS is removing" in logs, (
            "the Global Controller logged no warning"
        )
        greets(recorder, deployed.dir, "after Redis freed memory")
    finally:
        _remove(store, f"{prefix}:*")
