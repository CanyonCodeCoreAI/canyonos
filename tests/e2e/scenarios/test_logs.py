# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A call that runs for long and logs a lot keeps its logs bounded in Redis: each line
is one entry in the call's log stream, the stream keeps the newest 1,000 entries and
512 KB, and the HTTP client's line per model call is left out. The Global Controller
stores each line in the dashboard once, while the call still runs, also the lines it
read while the CanyonOS API's database was down."""

from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
import json
import time

import pytest
import redis
import yaml

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    Api,
    CallFailed,
    Endpoint,
    api_url,
    canyonos,
    session_api_key,
    docker,
    deployed_endpoint,
    deployed_workflow_id,
    deployment_group,
    finished,
    poll,
    stage,
    stop_workflow_group,
    submit,
    workflow_dir,
    workflow_group_id,
    workflow_group_redis,
)
from ..workflows import load_workflow

# log_entry.MAX_LOG_ENTRIES and MAX_LOG_BYTES.
MAX_LOG_ENTRIES = 1000
MAX_LOG_BYTES = 512 * 1024
# More lines than the cap keeps.
CHATTY_LINES = 1500
# Lines of 10 KB each: past MAX_LOG_BYTES well before MAX_LOG_ENTRIES.
BIG_LINES = 100
BIG_LINE_CHARACTERS = 10_000
# A call that logs a line every half second for this long spans several polls.
SLOW_LINES = 30
# A call that logs a line every half second for 2 minutes: longer than an outage of the
# CanyonOS API's database plus postgres_writer.RETRY_SECONDS (30 s) after it.
LONG_LINES = 240
DATABASE_CONTAINER = "canyonos-db"
DATABASE_DOWN_SECONDS = 15
# postgres_writer's warning when a write finds the database not answering.
DATABASE_REFUSED_WARNING = "The CanyonOS API's database is not answering"
DATA_TIMEOUT = 120
# redis_client.REQUEST_KEY_TTL_SECONDS.
REQUEST_KEY_TTL_SECONDS = 24 * 3600
# The most logs the dashboard's logs endpoint returns at once; it has no cursor.
DASHBOARD_LOGS_LIMIT = 500
# Lines read per window of time, below DASHBOARD_LOGS_LIMIT, so a full page means a
# window cut too wide rather than lines left out.
DASHBOARD_PAGE_LINES = 400
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
WORKFLOW = f"""\
import logging
import time

logger = logging.getLogger("e2e.logs")
logger.setLevel(logging.INFO)
# Named like the HTTP client an OpenAI client writes a line per model call with.
http_client = logging.getLogger("httpx")
http_client.setLevel(logging.INFO)


class Workflow:
    def main(self, query: str):
        if query == "chatty":
            for i in range({CHATTY_LINES}):
                logger.info("chatty line %d", i)
                http_client.info("HTTP Request: POST http://model/v1/chat %d", i)
            return {{"lines": {CHATTY_LINES}}}
        if query == "big":
            for i in range({BIG_LINES}):
                logger.info("big line %d %s", i, "x" * {BIG_LINE_CHARACTERS})
            return {{"lines": {BIG_LINES}}}
        if query == "slow":
            for i in range({SLOW_LINES}):
                logger.info("slow line %d", i)
                time.sleep(0.5)
            return {{"lines": {SLOW_LINES}}}
        if query == "long":
            for i in range({LONG_LINES}):
                logger.info("long line %d", i)
                time.sleep(0.5)
            return {{"lines": {LONG_LINES}}}
        return {{"query": query}}
"""


@dataclass(frozen=True)
class LogsDeploy:
    directory: Path
    endpoint: Endpoint
    store: redis.Redis
    api: Api
    workflow_group_id: str
    workflow_id: str


@pytest.fixture(scope="module")
def logs_deploy(recorder, images, tmp_path_factory):
    """A minimal workflow whose one agent logs as its query says."""
    directory = stage(
        recorder,
        load_workflow("helloworld"),
        tmp_path_factory.mktemp("logs"),
        {},
    )
    folder = workflow_dir(directory)
    (folder / "agents" / "workflow.py").write_text(WORKFLOW)
    # helloworld turns logs off; this check needs them on.
    group_config = directory / "workflow_group.yaml"
    settings = yaml.safe_load(group_config.read_text())
    settings["logs"] = True
    group_config.write_text(yaml.safe_dump(settings))
    try:
        canyonos(
            recorder, ["deploy", str(folder)], cwd=directory, timeout=DEPLOY_TIMEOUT
        )
        api = Api(recorder, api_url(recorder), session_api_key(recorder))
        yield LogsDeploy(
            directory=directory,
            endpoint=deployed_endpoint(recorder, directory),
            store=workflow_group_redis(recorder, directory),
            api=api,
            workflow_group_id=workflow_group_id(directory),
            workflow_id=deployed_workflow_id(api, directory),
        )
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
        assert stop is None or stop.code == 0, stop.output[-2000:]


def _root_id(store, request_id):
    return store.get(f"request:{request_id}:future")


@contextmanager
def _held(store, request_id):
    """Hold `request_id`'s cleanup lock, as test_governance does, so its keys can be
    read after it finished. Cleanup runs once it is released."""
    lock = f"request:{request_id}:cleanup_lock"
    store.set(lock, "e2e", nx=True, ex=600)
    try:
        yield
    finally:
        store.delete(lock)


def _entries(store, future_id):
    """The entries in a call's log stream, oldest first."""
    return [
        json.loads(fields["e"])
        for _, fields in store.xrange(f"future:{future_id}:logs")
    ]


def _bodies(store, future_id):
    """The bodies of the entries in a call's log stream, oldest first."""
    return [entry["Body"] for entry in _entries(store, future_id)]


def _assert_running(store, root_id):
    """Fail unless the call `root_id` is still in Redis and has not finished. Its hash
    is kept until the request's cleanup, so a missing hash is a finished call too."""
    root = store.hgetall(f"future:{root_id}")
    assert root and "finished_at" not in root, (
        "the call finished before its lines were stored; the check proves nothing",
        sorted(root),
    )


def _dashboard_logs(deploy, start, end):
    """The workflow's logs the dashboard lists between `start` and `end`, newest first,
    at most DASHBOARD_LOGS_LIMIT."""
    window = urlencode(
        {
            "from": start.isoformat(timespec="milliseconds"),
            "to": end.isoformat(timespec="milliseconds"),
            "limit": DASHBOARD_LOGS_LIMIT,
        }
    )
    path = (
        f"/v1/workflow-groups/{deploy.workflow_group_id}/workflows/"
        f"{deploy.workflow_id}/monitoring/logs?{window}"
    )
    return deploy.api.get(path).json()["logs"]


def _dashboard_bodies(deploy, request_id, prefix):
    """The bodies of request `request_id`'s logs the dashboard lists that start with
    `prefix`, among the workflow's newest DASHBOARD_LOGS_LIMIT."""
    now = datetime.now(timezone.utc)
    logs = _dashboard_logs(deploy, now - timedelta(hours=1), now + timedelta(minutes=5))
    return [
        log["body"]
        for log in logs
        if log["trace_id"] == request_id and log["body"].startswith(prefix)
    ]


def _millisecond(entry):
    """The millisecond the dashboard stores `entry` at: postgres_writer rounds its
    ObservedTimestamp to nanoseconds."""
    return round(entry["ObservedTimestamp"] * 1e9) // 1_000_000


def _dashboard_logs_of(deploy, entries):
    """The logs the dashboard lists from the time of the first of `entries` to the
    last, whatever they belong to. The endpoint returns at most
    DASHBOARD_LOGS_LIMIT logs and has no cursor, so they are read in back-to-back
    windows of at most DASHBOARD_PAGE_LINES of `entries` each, cut on milliseconds."""
    per_millisecond = Counter(_millisecond(entry) for entry in entries)
    cuts, lines = [], 0
    for millisecond in sorted(per_millisecond):
        if not cuts or lines + per_millisecond[millisecond] > DASHBOARD_PAGE_LINES:
            cuts.append(millisecond)
            lines = 0
        lines += per_millisecond[millisecond]
    cuts.append(max(per_millisecond) + 1)
    listed = []
    for start, end in zip(cuts, cuts[1:]):
        logs = _dashboard_logs(
            deploy,
            EPOCH + timedelta(milliseconds=start),
            EPOCH + timedelta(milliseconds=end),
        )
        assert len(logs) < DASHBOARD_LOGS_LIMIT, (start, end, len(logs))
        listed += logs
    return listed


def _refused_writes(recorder, deploy):
    """How many times the Global Controller logged that a write found the dashboard's
    database not answering."""
    controller = f"{deployment_group(recorder, deploy.directory)}-global-controller"
    return docker(recorder, ["logs", controller]).output.count(DATABASE_REFUSED_WARNING)


def test_a_call_keeps_its_newest_lines_and_no_model_call_lines(recorder, logs_deploy):
    store = logs_deploy.store
    request_id = submit(recorder, logs_deploy.endpoint, "chatty")
    with _held(store, request_id):
        root_id = poll(
            lambda: _root_id(store, request_id), timeout=60, what="the root call"
        )
        status = finished(recorder, logs_deploy.endpoint, request_id, timeout=300)
        assert status["status"] == "done", status

        root = store.hgetall(f"future:{root_id}")
        assert "logs" not in root, root
        # The newest lines, up to the entry cap or the byte cap, whichever binds first.
        entries = _entries(store, root_id)
        bodies = [entry["Body"] for entry in entries]
        kept = len(bodies)
        assert 0 < kept <= MAX_LOG_ENTRIES, kept
        assert int(root["logs_dropped"]) == CHATTY_LINES - kept, root
        assert bodies == [
            f"chatty line {i}" for i in range(CHATTY_LINES - kept, CHATTY_LINES)
        ], bodies[:3]
        # Lua counts the bytes of each entry's UTF-8 text.
        assert int(root["logs_bytes"]) == sum(
            len(fields["e"].encode())
            for _, fields in store.xrange(f"future:{root_id}:logs")
        ), root
        ttl = store.ttl(f"future:{root_id}:logs")
        assert REQUEST_KEY_TTL_SECONDS - 3600 < ttl <= REQUEST_KEY_TTL_SECONDS, ttl

    # Each line kept reaches the dashboard once, and no model call line does.
    def stored():
        listed = _dashboard_logs_of(logs_deploy, entries)
        found = [log["body"] for log in listed if log["trace_id"] == request_id]
        return (listed, found) if set(bodies) <= set(found) else None

    listed, stored_bodies = poll(
        stored, timeout=DATA_TIMEOUT, what="the chatty call's logs"
    )
    counts = Counter(stored_bodies)
    assert not [body for body, n in counts.items() if n > 1], counts.most_common(3)
    # Once in the whole view, not only among the call's own logs.
    listed_counts = Counter(log["body"] for log in listed)
    assert {listed_counts[body] for body in bodies} == {1}, [
        (body, listed_counts[body]) for body in bodies if listed_counts[body] != 1
    ][:3]
    assert not [body for body in stored_bodies if body.startswith("HTTP Request")]


def test_a_call_keeps_at_most_its_bytes_of_lines(recorder, logs_deploy):
    store = logs_deploy.store
    request_id = submit(recorder, logs_deploy.endpoint, "big")
    with _held(store, request_id):
        root_id = poll(
            lambda: _root_id(store, request_id), timeout=60, what="the root call"
        )
        status = finished(recorder, logs_deploy.endpoint, request_id, timeout=300)
        assert status["status"] == "done", status

        root = store.hgetall(f"future:{root_id}")
        assert int(root["logs_bytes"]) <= MAX_LOG_BYTES, root
        bodies = _bodies(store, root_id)
        assert bodies and bodies[-1].startswith(f"big line {BIG_LINES - 1} "), bodies[
            -1
        ][:40]
        assert len(bodies) + int(root["logs_dropped"]) == BIG_LINES, root


def test_the_lines_of_a_running_call_reach_the_dashboard_once(recorder, logs_deploy):
    store = logs_deploy.store
    request_id = submit(recorder, logs_deploy.endpoint, "slow")
    root_id = poll(
        lambda: _root_id(store, request_id), timeout=60, what="the root call"
    )

    # Lines reach the dashboard while the call still runs.
    poll(
        lambda: _dashboard_bodies(logs_deploy, request_id, "slow line "),
        timeout=DATA_TIMEOUT,
        what="the slow call's first lines",
    )
    _assert_running(store, root_id)
    assert finished(recorder, logs_deploy.endpoint, request_id, timeout=120) == {
        "request_id": request_id,
        "status": "done",
        "result": {"lines": SLOW_LINES},
    }

    expected = sorted(f"slow line {i}" for i in range(SLOW_LINES))

    def stored():
        bodies = sorted(_dashboard_bodies(logs_deploy, request_id, "slow line "))
        return bodies if bodies == expected else None

    poll(stored, timeout=DATA_TIMEOUT, what="every line of the slow call, once")


def test_lines_read_while_the_database_is_down_still_reach_the_dashboard(
    recorder, logs_deploy
):
    store = logs_deploy.store
    request_id = submit(recorder, logs_deploy.endpoint, "long")
    root_id = poll(
        lambda: _root_id(store, request_id), timeout=60, what="the root call"
    )
    poll(
        lambda: _dashboard_bodies(logs_deploy, request_id, "long line "),
        timeout=DATA_TIMEOUT,
        what="the long call's first lines",
    )

    # The Global Controller reads new lines on each poll while the database is down,
    # and its writes fail.
    refused_before = _refused_writes(recorder, logs_deploy)
    docker(recorder, ["stop", DATABASE_CONTAINER])
    try:
        time.sleep(DATABASE_DOWN_SECONDS)
    finally:
        docker(recorder, ["start", DATABASE_CONTAINER])
    poll(
        lambda: (
            docker(
                recorder,
                ["exec", DATABASE_CONTAINER, "pg_isready", "-U", "canyonos"],
                check=False,
            ).code
            == 0
        ),
        timeout=60,
        interval=1,
        what="the CanyonOS API's database to answer",
    )
    assert _refused_writes(recorder, logs_deploy) > refused_before, (
        "the Global Controller logged no write refused while the database was down"
    )
    written = set(_bodies(store, root_id))

    # Every line written by then reaches the dashboard while the call still runs, not
    # only when the request completes.
    def stored():
        try:
            bodies = _dashboard_bodies(logs_deploy, request_id, "long line ")
        except CallFailed:
            # The API may fail a request or two while it reconnects to the database.
            return None
        return bodies if written <= set(bodies) else None

    bodies = poll(stored, timeout=DATA_TIMEOUT, what="the lines read during the outage")
    _assert_running(store, root_id)
    assert not [body for body, n in Counter(bodies).items() if n > 1], bodies[:5]
    status = finished(recorder, logs_deploy.endpoint, request_id, timeout=180)
    assert status["status"] == "done", status
