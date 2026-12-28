# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Nothing a workflow group records is lost silently. A request that finishes while the
CanyonOS API's database is out stays in Redis and is stored once the database is back. The
governed spend Redis holds is a copy, rebuilt by the CanyonOS API when Redis loses it.

The database is cut off from this workflow group's network only, so the CanyonOS API
and other workflow groups keep it. After test_9_crash, before test_9_teardown."""

import json
import time

import pytest

from ..harness import docker, finished, poll, spans_of, submit, workflow_group_redis

pytestmark = pytest.mark.trait("lifecycle")

DATABASE = "canyonos-db"
# Several Global Controller cycles (5 s each) with the database out.
OUT_SECONDS = 30
# The Global Controller leaves a database that did not answer alone for 30 s.
STORED_TIMEOUT = 180
SPEND_KEY = "governance:spend"
# The CanyonOS API's tick writes governance:spend: every minute, unless a deploy of this
# run started it (harness.API_TICK_MS).
SPEND_TIMEOUT = 180


def _networks(recorder, container):
    inspected = docker(
        recorder, ["inspect", "-f", "{{json .NetworkSettings.Networks}}", container]
    ).output
    return set(json.loads(inspected))


def _connect(recorder, network):
    """Put the database back on the workflow group's network, as the CLI connects it."""
    call = docker(
        recorder,
        ["network", "connect", "--gw-priority", "-1", network, DATABASE],
        check=False,
    )
    if call.code != 0 and "unknown flag" in call.output:
        call = docker(recorder, ["network", "connect", network, DATABASE], check=False)
    assert call.code == 0 or "already exists" in call.output, call.output


def test_a_request_finished_while_the_database_is_out_is_stored_once_it_is_back(
    recorder, deployed
):
    controller = f"{deployed.group}-global-controller"
    shared = _networks(recorder, controller) & _networks(recorder, DATABASE)
    assert len(shared) == 1, f"{controller} and {DATABASE} share {shared}"
    network = shared.pop()
    store = workflow_group_redis(recorder, deployed.dir)

    docker(recorder, ["network", "disconnect", network, DATABASE])
    try:
        request_id = submit(recorder, deployed.endpoint, deployed.query)
        status = finished(
            recorder, deployed.endpoint, request_id, timeout=deployed.workflow.timeout
        )
        assert status["status"] == "done", status
        time.sleep(OUT_SECONDS)
        assert not spans_of(recorder, request_id), "spans stored with the database out"
        assert store.exists(f"request:{request_id}:futures"), (
            "the request was cleaned up before its records were stored"
        )
        assert not store.exists(f"telemetry:delivered:{request_id}"), (
            "the request was marked delivered with the database out"
        )
    finally:
        _connect(recorder, network)

    poll(
        lambda: spans_of(recorder, request_id),
        timeout=STORED_TIMEOUT,
        what=f"the spans of request {request_id} stored",
    )
    poll(
        lambda: store.exists(f"request:{request_id}:locked"),
        timeout=STORED_TIMEOUT,
        what=f"request {request_id} cleaned up",
    )


def test_governance_spend_comes_back_after_redis_loses_it(recorder, deployed):
    """The spend lives in the CanyonOS API's database as span costs. Redis losing
    governance:spend, as after a lost disk, is repaired on the API's next tick."""
    store = workflow_group_redis(recorder, deployed.dir)
    before = poll(
        lambda: store.get(SPEND_KEY),
        timeout=SPEND_TIMEOUT,
        what=f"the CanyonOS API to write {SPEND_KEY}",
    )
    store.delete(SPEND_KEY)
    after = poll(
        lambda: store.get(SPEND_KEY),
        timeout=SPEND_TIMEOUT,
        what=f"{SPEND_KEY} written again",
    )
    # No new spend meanwhile, so the rebuilt figures are the same.
    assert json.loads(after) == json.loads(before), (before, after)
