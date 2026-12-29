# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A workflow group's Redis stays bounded: a request ends after its workflow's max
running time, even when its call still waits in line on the replica, but time spent
waiting on a person does not count; a question stops waiting after the workflow's max
question time, and with none set, after its max waiting time; an input over the max
input size is refused, with both sizes, and recorded without the input; every key a
request writes expires on its own; and a request's outcome leaves Redis an hour after
cleanup. A max question time that is no positive number, or over the max waiting time,
is refused.

The short running and question times come from the workflow's own policy.yaml
(`limits:`), the setting a workflow uses in production, so no environment override is
needed. The replica runs one call at a time (`CANYONOS_MAX_WORKERS`)."""

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import json
import time

import pytest
import redis

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    Endpoint,
    answer,
    canyonos,
    deployed_endpoint,
    finished,
    http,
    poll,
    spans_of,
    stage,
    stop_workflow_group,
    submit,
    workflow_config_dir,
    workflow_dir,
    workflow_group_redis,
)
from ..workflows import load_workflow

# The workflow's max running time, short so a test can wait it out.
MAX_RUNNING_SECONDS = 5
# How long the slow request runs: past MAX_RUNNING_SECONDS, then it would succeed.
SLOW_SECONDS = 30
# The workflow's max question time, short so a test can wait it out.
MAX_QUESTION_SECONDS = 30
# A max waiting time under the hour a question waits by default.
MAX_WAITING_SECONDS = 45
# The default max input size, which this workflow's own policy.yaml does not change.
MAX_INPUT_BYTES = 20 * 1024 * 1024
# A max input size of 10,486 bytes, which reads as 10.2 KB.
SMALL_MAX_INPUT_MB = 0.01
# A day: the most any key a request writes lives (redis_client.REQUEST_KEY_TTL_SECONDS).
KEY_TTL_SECONDS = 24 * 3600
# An hour: how long a request's outcome stays in Redis after cleanup.
RESULT_TTL_SECONDS = 3600
CLEANUP_TIMEOUT = 240
QUESTION = "What should the workflow remember?"
WORKFLOW = f'''\
import time


class Workflow:
    def main(self, query: str):
        if query == "slow":
            time.sleep({SLOW_SECONDS})
            return {{"slept": True}}
        if query == "pause":
            return {{"answer": input("{QUESTION}")}}
        if query == "unanswered":
            try:
                return {{"answer": input("{QUESTION}")}}
            except TimeoutError as error:
                return {{"timed_out": str(error)}}
        return {{"size": len(query)}}
'''
POLICY = f"""\
rules: []
limits:
  max_running_seconds: {MAX_RUNNING_SECONDS}
  max_question_seconds: {MAX_QUESTION_SECONDS}
"""


@dataclass(frozen=True)
class LimitsDeploy:
    directory: Path
    endpoint: Endpoint
    store: redis.Redis


@pytest.fixture(scope="module")
def limits_deploy(recorder, images, tmp_path_factory):
    """A minimal workflow whose policy.yaml sets a short max running and question time,
    on a replica that runs one call at a time."""
    directory = stage(
        recorder,
        load_workflow("helloworld"),
        tmp_path_factory.mktemp("request-limits"),
        {"CANYONOS_MAX_WORKERS": "1"},
    )
    folder = workflow_dir(directory)
    (folder / "agents" / "workflow.py").write_text(WORKFLOW)
    (folder / "config" / "policy.yaml").write_text(POLICY)
    try:
        canyonos(
            recorder, ["deploy", str(folder)], cwd=directory, timeout=DEPLOY_TIMEOUT
        )
        yield LimitsDeploy(
            directory=directory,
            endpoint=deployed_endpoint(recorder, directory),
            store=workflow_group_redis(recorder, directory),
        )
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
        assert stop is None or stop.code == 0, stop.output[-2000:]


def _status(recorder, deploy, request_id):
    url = f"{deploy.endpoint.url}/status/{request_id}"
    return http(recorder, "GET", url, headers=deploy.endpoint.headers).json()


def _asked(recorder, deploy, request_id):
    """The request's `/status` once it asks its question."""

    def asking():
        status = _status(recorder, deploy, request_id)
        return status if status["status"] == "input_required" else None

    return poll(
        asking,
        timeout=120,
        interval=1,
        what=f"{request_id} to ask its question",
    )


def _sync(recorder, deploy):
    """`canyonos sync --json` of the workflow's folder, unchecked."""
    return canyonos(
        recorder,
        ["sync", str(workflow_dir(deploy.directory)), "--json"],
        cwd=deploy.directory,
        timeout=300,
        check=False,
    )


@contextmanager
def _synced_with(recorder, deploy, limits):
    """The `_sync` of the workflow with `limits` in place of POLICY's, which is synced back
    afterwards."""
    # The copy the workflow group's record keeps since the deploy, which a sync uploads.
    policy = workflow_config_dir(workflow_dir(deploy.directory)) / "policy.yaml"
    policy.write_text(f"rules: []\nlimits: {json.dumps(limits)}\n")
    try:
        yield _sync(recorder, deploy)
    finally:
        policy.write_text(POLICY)
        restored = _sync(recorder, deploy)
    assert restored.json()["ok"] is True, restored.stdout


def _root(store, request_id):
    """The request's root call's hash."""
    return store.hgetall(f"future:{store.get(f'request:{request_id}:future')}")


def _held(store, request_id):
    """Hold off the cleanup of `request_id` while a test reads its records."""
    return store.lock(
        f"request:{request_id}:cleanup_lock", timeout=2 * SLOW_SECONDS + 120
    )


def _root_span(recorder, request_id):
    """The request's root span in the CanyonOS API's database, once stored."""
    roots = [s for s in spans_of(recorder, request_id) if not s["parent_span_id"]]
    return roots[0] if roots else None


def _expires_within(store, key, seconds):
    """Whether `key` exists and expires within `seconds`, but not more than five minutes
    sooner: a key given a shorter expiry would leave Redis too early."""
    ttl = store.ttl(key)
    return seconds - 300 < ttl <= seconds


def test_a_request_past_its_running_time_ends(recorder, limits_deploy):
    store = limits_deploy.store
    request_id = submit(recorder, limits_deploy.endpoint, "slow")
    assert store.zscore("request:open", request_id) is not None
    # The Global Controller ends the request and cleans it up in one poll, so the root
    # call's record is read from the span it stored.
    root = poll(
        lambda: _root_span(recorder, request_id),
        timeout=SLOW_SECONDS - 10,
        interval=1,
        what=f"the root span of {request_id}",
    )
    exceptions = [e for e in root["events"] if e["name"] == "exception"]
    assert [e["attributes"].get("exception.type") for e in exceptions] == [
        "RequestTimedOut"
    ], root["events"]
    status = finished(recorder, limits_deploy.endpoint, request_id, timeout=30)
    assert status == {
        "request_id": request_id,
        "status": "error",
        "error": f"Request ran over {MAX_RUNNING_SECONDS} seconds",
    }, status

    # The call itself finishes later; its result does not replace the failure.
    time.sleep(SLOW_SECONDS)
    assert _status(recorder, limits_deploy, request_id)["status"] == "error"


def test_a_request_that_times_out_in_line_stays_failed(recorder, limits_deploy):
    """A slow call fills the replica's one slot. A second request runs out of time while
    its call waits in line. Once the slot is free, that call does not run, and nothing
    either call does replaces its request's timeout."""
    store = limits_deploy.store
    endpoint = limits_deploy.endpoint
    slow = submit(recorder, endpoint, "slow")
    in_line = submit(recorder, endpoint, "waits in line")

    def timed_out(request_id):
        root = _root(store, request_id)
        return root if root.get("failed") == "1" else None

    # Keeps both records in Redis after their requests end.
    with _held(store, slow), _held(store, in_line):
        ended = {
            request_id: poll(
                lambda: timed_out(request_id),
                timeout=SLOW_SECONDS - 10,
                interval=0.5,
                what=f"{request_id} to run out of time",
            )
            for request_id in (slow, in_line)
        }
        for root in ended.values():
            assert root["error_name"] == "RequestTimedOut", root
        heartbeat = f"controller:{ended[in_line]['taken_by']}:metrics"

        def waiting():
            return int(store.hget(heartbeat, "canyonos.agent.queue.length"))

        assert waiting() == 1, store.hgetall(heartbeat)
        calls_run = int(store.hget(heartbeat, "canyonos.agent.requests"))
        poll(
            lambda: waiting() == 0,
            timeout=SLOW_SECONDS + 30,
            interval=0.5,
            what=f"the call of {in_line} to leave the line",
        )
        # With one slot, this call starts only once the replica is done with the others.
        later = submit(recorder, endpoint, "small")
        assert finished(recorder, endpoint, later, timeout=60)["status"] == "done"
        for request_id in ended:
            assert _status(recorder, limits_deploy, request_id) == {
                "request_id": request_id,
                "status": "error",
                "error": f"Request ran over {MAX_RUNNING_SECONDS} seconds",
            }
        assert {request_id: _root(store, request_id) for request_id in ended} == ended
        assert int(store.hget(heartbeat, "canyonos.agent.requests")) == calls_run + 1


def test_time_waiting_on_a_person_does_not_count(recorder, limits_deploy):
    store = limits_deploy.store
    endpoint = limits_deploy.endpoint
    request_id = submit(recorder, endpoint, "pause")
    _asked(recorder, limits_deploy, request_id)

    # Keys the request wrote expire on their own, within a day.
    root_id = store.get(f"request:{request_id}:future")
    for key in (
        f"future:{root_id}",
        f"request:{request_id}:futures",
        f"request:{request_id}:waiting",
    ):
        assert _expires_within(store, key, KEY_TTL_SECONDS), (key, store.ttl(key))
    for future_id in store.smembers(f"request:{request_id}:futures"):
        key = f"future:{future_id}"
        assert _expires_within(store, key, KEY_TTL_SECONDS), (key, store.ttl(key))

    # Waiting past the max running time does not end the request.
    time.sleep(MAX_RUNNING_SECONDS * 2)
    assert _status(recorder, limits_deploy, request_id)["status"] == "input_required"
    clock = store.hgetall(f"request:{request_id}:clock")
    assert clock.get("waiting") == "1", clock
    assert int(clock["waited_ms"]) >= MAX_RUNNING_SECONDS * 1000, clock

    answered = answer(recorder, endpoint, request_id, {"input": "late"})
    assert answered.code == 202, answered.output
    status = finished(recorder, endpoint, request_id, timeout=120)
    assert status == {
        "request_id": request_id,
        "status": "done",
        "result": {"answer": "late"},
    }, status

    # Once cleaned up, the outcome stays an hour, then /status reads the database.
    result_key = f"request:{request_id}:result"
    poll(
        lambda: (
            not store.exists(f"request:{request_id}:futures")
            and store.exists(result_key)
        ),
        timeout=CLEANUP_TIMEOUT,
        what=f"cleanup of {request_id}",
    )
    ttl = store.ttl(result_key)
    assert RESULT_TTL_SECONDS - 300 < ttl <= RESULT_TTL_SECONDS, ttl
    assert store.zscore("request:open", request_id) is None
    assert not store.exists(f"request:{request_id}:clock")
    assert _expires_within(store, f"request:{request_id}:locked", 3600)


def test_a_question_stops_waiting_after_its_max_question_time(recorder, limits_deploy):
    """input() waits for its answer the workflow's max_question_seconds, not the
    default hour, then raises TimeoutError naming it."""
    request_id = submit(recorder, limits_deploy.endpoint, "unanswered")
    [question] = _asked(recorder, limits_deploy, request_id)["questions"]
    waited_ms = question["expires_at"] - question["asked_at"]
    assert abs(waited_ms - MAX_QUESTION_SECONDS * 1000) <= 1000, question

    status = finished(
        recorder,
        limits_deploy.endpoint,
        request_id,
        timeout=MAX_QUESTION_SECONDS + 60,
    )
    assert status == {
        "request_id": request_id,
        "status": "done",
        "result": {
            "timed_out": (
                f"The person did not answer within {MAX_QUESTION_SECONDS} seconds"
            )
        },
    }, status


def test_a_question_never_waits_past_the_max_waiting_time(recorder, limits_deploy):
    limits = {"max_waiting_seconds": MAX_WAITING_SECONDS}
    with _synced_with(recorder, limits_deploy, limits) as synced:
        assert synced.json()["ok"] is True, synced.stdout
        request_id = submit(recorder, limits_deploy.endpoint, "pause")
        [question] = _asked(recorder, limits_deploy, request_id)["questions"]
        waits_ms = question["expires_at"] - question["asked_at"]
        assert abs(waits_ms - MAX_WAITING_SECONDS * 1000) <= 1000, question
        answer(recorder, limits_deploy.endpoint, request_id, {"input": "done"})


@pytest.mark.parametrize(
    ("limits", "expected"),
    [
        (
            {"max_waiting_seconds": 600, "max_question_seconds": 601},
            "can be at most limits.max_waiting_seconds (600)",
        ),
        ({"max_question_seconds": 0}, "must be a positive number"),
        ({"max_question_seconds": "soon"}, "must be a positive number"),
    ],
    ids=["over-the-waiting-time", "zero", "no-number"],
)
def test_a_bad_max_question_time_is_refused(recorder, limits_deploy, limits, expected):
    with _synced_with(recorder, limits_deploy, limits) as refused:
        assert refused.code == 1, refused.output
        result = refused.json()
        assert (result["ok"], result["code"]) == (False, "reload_failed"), result
        error = " ".join(result["errors"])
        assert "policy.yaml" in error, refused.stdout
        assert f"limits.max_question_seconds {expected}" in error, refused.stdout


def _send(recorder, endpoint, query):
    """POST `query` to the workflow as its first argument, unchecked."""
    return http(
        recorder,
        "POST",
        f"{endpoint.url}/{endpoint.route}",
        data=json.dumps({endpoint.argument: query}).encode(),
        headers={**endpoint.headers, "Content-Type": "application/json"},
        timeout=120,
        check=False,
    )


def test_an_input_over_the_max_input_size_is_refused_and_recorded(
    recorder, limits_deploy
):
    store = limits_deploy.store
    endpoint = limits_deploy.endpoint
    call = _send(recorder, endpoint, "x" * (MAX_INPUT_BYTES + 1024))
    assert call.code == 413, call.output[-500:]
    refusal = call.json()
    request_id = refusal["request_id"]
    assert refusal["error_name"] == "InputTooLarge", refusal
    assert refusal["error"].startswith("The input is 20.1 MB. Workflow "), refusal
    assert refusal["error"].endswith(" accepts at most 20 MB."), refusal

    # Its id, size, time and reason are kept; the input is not.
    root = _root(store, request_id)
    assert root.get("error_name") == "InputTooLarge", root
    assert int(root["input_bytes"]) > MAX_INPUT_BYTES, root
    assert root.get("created_at") and root.get("finished_at"), root
    assert "args" not in root, root
    status = _status(recorder, limits_deploy, request_id)
    assert status == {
        "request_id": request_id,
        "status": "error",
        "error": refusal["error"],
    }, status

    # A small input still runs.
    small = submit(recorder, endpoint, "small")
    assert finished(recorder, endpoint, small, timeout=120)["status"] == "done"


def test_a_small_max_input_size_reads_apart_from_the_input(recorder, limits_deploy):
    """The CanyonOS API refuses the first input. The second is under the limit as the API
    writes it, with each number as `1e-7`, and over it as the Local Controller does, with
    `1e-07`, so the Local Controller refuses it."""
    endpoint = limits_deploy.endpoint
    accepts = f"Workflow {endpoint.agent.split('.')[0]} accepts at most 10.2 KB."
    limits = {"max_input_mb": SMALL_MAX_INPUT_MB}
    with _synced_with(recorder, limits_deploy, limits) as synced:
        assert synced.json()["ok"] is True, synced.stdout
        by_api = _send(recorder, endpoint, "x" * 20 * 1024)
        by_replica = _send(recorder, endpoint, [1e-7] * 2000)
    assert by_api.code == 413, by_api.output
    assert by_api.json()["error"] == f"The input is 20.1 KB. {accepts}", by_api.output
    assert by_replica.code == 403, by_replica.output
    assert by_replica.json()["error"] == (
        f"InputTooLarge: The input is 11.8 KB. {accepts}"
    ), by_replica.output
