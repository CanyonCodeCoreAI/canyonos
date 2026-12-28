# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A workflow called through the CanyonOS API pauses for a person's answer, holds each
call to an agent behind a review gate until a reviewer approves or rejects it, and
recovers a failed result from the CanyonOS API's spans after its Redis result expires. Its stateful
agent's replica holds each request it ran a call of until the request is cleaned up, which
is also when its drain ends. The workflow group's internal traffic is mutual TLS, as every
local deploy's is: its runtime refuses a caller without a certificate its CA signed, so
each call and answer the API hands it proves the API presents one."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
import json
import re
import shlex
import time

import pytest
import redis

from canyonos_core.reconciler.replicas import DRAIN_TIMEOUT_SECONDS
from canyonos_core.reconciler.state import STOPPED_AGENTS_KEY

from ..conftest import DEPLOY_TIMEOUT
from ..fleet import routed_replicas
from ..harness import (
    answer,
    canyonos,
    canyonos_in_terminal,
    deployed_endpoint,
    docker_group,
    docker,
    Endpoint,
    finished,
    grpc_answers,
    http,
    poll,
    qualified,
    redis_client_files,
    workflow_dir,
    workflow_group_redis,
    spans_of,
    stage,
    stop_workflow_group,
    submit,
)
from ..workflows import load_workflow

CLEANUP_TIMEOUT = 240
REPLACEMENT_TIMEOUT = 240
# Two heartbeats and two reconciler passes at the default poll_interval.
HOLD_SECONDS = 10
QUESTION = "What should the workflow remember?"
FAILURE = "the workflow failed after human input"
REVIEWERS = "greeters"
WORKFLOW = f'''\
from agents.hello_agent import HelloAgent


class Workflow:
    def main(self, query: str):
        if query == "fail":
            raise RuntimeError("{FAILURE}")
        if query.startswith("greet "):
            agent = HelloAgent()
            greetings = [agent.hello(name=name) for name in query.split()[1:]]
            return {{"greetings": greetings}}
        if query == "unreviewed":
            try:
                greeting = str(HelloAgent().hello(name="nobody"))
            except Exception as error:
                greeting = str(error)
            return {{"greeting": greeting, "answer": input("{QUESTION}")}}
        answer = input("{QUESTION}")
        return {{"answer": answer}}
'''
# The shortest time a review gate allows, so a review nobody answers ends soon.
REVIEW_TIMEOUT_SECONDS = 60
# How long input() waits for its answer: the default, as this workflow's policy.yaml
# sets no max_question_seconds.
QUESTION_TIMEOUT_SECONDS = 3600
# Every call to HelloAgent waits for a reviewer in REVIEWERS; Workflow's do not.
GOVERNANCE = f"""\
agents:
  HelloAgent:
    review:
      reviewers: {REVIEWERS}
      timeout_seconds: {REVIEW_TIMEOUT_SECONDS}
"""
APPROVAL_SCHEMA = {"approve": "bool", "message": "str | None"}


@dataclass(frozen=True)
class HumanInputDeploy:
    directory: Path
    endpoint: Endpoint
    store: redis.Redis
    group: str


@pytest.fixture(scope="module")
def human_input_deploy(recorder, images, tmp_path_factory):
    """A minimal real workflow whose ordinary input() is handled by CanyonOS."""
    directory = stage(
        recorder,
        load_workflow("helloworld"),
        tmp_path_factory.mktemp("human-input"),
        {},
    )
    folder = workflow_dir(directory)
    (folder / "agents" / "workflow.py").write_text(WORKFLOW)
    (folder / "config" / "governance.yaml").write_text(GOVERNANCE)
    workflow_config = folder / "config" / "workflow_config.yaml"
    agent_entry = "  - name: HelloAgent\n"
    assert agent_entry in workflow_config.read_text()
    workflow_config.write_text(
        workflow_config.read_text().replace(
            agent_entry, f"{agent_entry}    stateful: true\n"
        )
    )
    try:
        canyonos(
            recorder, ["deploy", str(folder)], cwd=directory, timeout=DEPLOY_TIMEOUT
        )
        yield HumanInputDeploy(
            directory=directory,
            endpoint=deployed_endpoint(recorder, directory),
            store=workflow_group_redis(recorder, directory),
            group=docker_group(recorder, directory),
        )
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
        assert stop is None or stop.code == 0, stop.output[-2000:]


def _waiting_status(recorder, deploy, request_id, count=1):
    """The request's `/status` once it has `count` questions waiting."""
    url = f"{deploy.endpoint.url}/status/{request_id}"

    def waiting():
        call = http(recorder, "GET", url, headers=deploy.endpoint.headers, check=False)
        if call.code != 200:
            return None
        status = call.json()
        if status["status"] != "input_required":
            return None
        return status if len(status["questions"]) == count else None

    return poll(
        waiting, timeout=120, interval=1, what=f"{count} question(s) of {request_id}"
    )


def _listed_questions(recorder, deploy, request_id):
    """The questions the workflow's `GET .../questions` lists for `request_id`, as it
    lists them."""
    call = http(
        recorder,
        "GET",
        deploy.endpoint.questions_url,
        headers=deploy.endpoint.headers,
    )
    return [
        question
        for question in call.json()["questions"]
        if question["request_id"] == request_id
    ]


def _assert_review(question, name):
    """`question`, one entry of `questions`, asks a reviewer in REVIEWERS to approve
    HelloAgent.hello for `name`."""
    assert question["input_schema"] == APPROVAL_SCHEMA, question
    assert isinstance(question["id"], str) and question["id"], question
    assert isinstance(question["asked_at"], int), question
    review = question["question"]
    assert review["kind"] == "review", review
    assert review["agent"].endswith(".HelloAgent"), review
    assert review["method"] == "hello", review
    assert review["arguments"] == {"name": name}, review
    assert review["reviewers"] == REVIEWERS, review


def _assert_expires(question, timeout_seconds):
    """`question`, one entry of `questions`, stops being waited for `timeout_seconds`
    after it was asked."""
    expected = question["asked_at"] + timeout_seconds * 1000
    assert abs(question["expires_at"] - expected) <= 1000, question


def _hello_failure(store, request_id):
    """The error name and text HelloAgent's call of `request_id` failed with."""
    for future_id in store.smembers(f"request:{request_id}:futures"):
        record = store.hgetall(f"future:{future_id}")
        if record.get("service", "").endswith(".HelloAgent"):
            return record.get("error_name"), record.get("error")
    return None


def _span_failure(recorder, request_id):
    """The root span's status, as the CanyonOS API's database holds it."""
    for span in spans_of(recorder, request_id):
        if span["parent_span_id"] is None:
            return span["status_code"], span["status_message"]
    return None


def _replica_container(deploy, address):
    """The container of the replica at `address`."""
    [container] = [
        record["container_name"]
        for key in deploy.store.scan_iter("agent_instance:*")
        if (record := deploy.store.hgetall(key)).get("address") == address
    ]
    return container


def _replica_answers(recorder, deploy):
    """What a replica's gRPC server, at the address the API sends it calls, answers a
    caller with a certificate its CA signed, one in plaintext and one over TLS without a
    certificate."""
    routed = deploy.store.hgetall("routing_table:addresses")
    assert "endpoint" not in routed, routed
    address = json.loads(next(iter(routed.values())))[0]
    return grpc_answers(recorder, _replica_container(deploy, address), address)


# Sends Execute to a replica, from inside a container with that container's own
# certificate, and prints its answer.
GRPC_EXECUTE = """
import sys
sys.path.insert(0, "/app")
sys.path.insert(0, "grpc_stubs")
import local_controller_pb2, local_controller_pb2_grpc
try:
    from canyonos_core.controller.utils.grpc_options import open_channel
except ImportError:
    # An agent's replica has the runtime's modules flat in /app.
    from grpc_options import open_channel
stub = local_controller_pb2_grpc.LocalControllerStub(open_channel(sys.argv[1]))
request = local_controller_pb2.JsonResponse(response=sys.argv[2])
print(stub.Execute(request, timeout=30).response)
"""


def _execute(recorder, container, address, payload):
    """What the replica at `address` answers an Execute of `payload`, sent from inside
    `container`."""
    call = docker(
        recorder,
        ["exec", container, "python", "-c", GRPC_EXECUTE, address, json.dumps(payload)],
        timeout=120,
    )
    return call.stdout.strip().splitlines()[-1]


def test_workflow_pauses_for_an_answer_and_resumes(recorder, human_input_deploy):
    assert redis_client_files(recorder, human_input_deploy.directory), (
        "the workflow group has no internal CA"
    )
    assert _replica_answers(recorder, human_input_deploy) == [
        "UNIMPLEMENTED",
        "UNAVAILABLE",
        "UNAVAILABLE",
    ]
    request_id = submit(recorder, human_input_deploy.endpoint, "pause")
    waiting = _waiting_status(recorder, human_input_deploy, request_id)
    [listed] = waiting.pop("questions")
    assert waiting == {
        "request_id": request_id,
        "status": "input_required",
        "question": {"question": QUESTION, "input_schema": {"input": "str"}},
    }, waiting
    assert listed["question"] == QUESTION, listed
    assert listed["input_schema"] == {"input": "str"}, listed
    _assert_expires(listed, QUESTION_TIMEOUT_SECONDS)
    assert _listed_questions(recorder, human_input_deploy, request_id) == [
        {"request_id": request_id, **listed}
    ]

    answered = answer(
        recorder, human_input_deploy.endpoint, request_id, {"input": "remember this"}
    )
    assert answered.json() == {"request_id": request_id}, answered.output

    status = finished(recorder, human_input_deploy.endpoint, request_id, timeout=120)
    assert status == {
        "request_id": request_id,
        "status": "done",
        "result": {"answer": "remember this"},
    }, status

    repeated = answer(
        recorder,
        human_input_deploy.endpoint,
        request_id,
        {"input": "too late"},
        check=False,
    )
    assert repeated.code == 409, repeated.output
    assert repeated.json()["error"] == "requests.not_waiting", repeated.output
    assert (
        repeated.json()["message"] == f"Request {request_id} is not waiting for input"
    ), repeated.output


def test_a_reviewer_approves_a_gated_call_and_it_runs(recorder, human_input_deploy):
    endpoint = human_input_deploy.endpoint
    request_id = submit(recorder, endpoint, "greet Ada")
    waiting = _waiting_status(recorder, human_input_deploy, request_id)
    [question] = waiting["questions"]
    _assert_review(question, "Ada")
    _assert_expires(question, REVIEW_TIMEOUT_SECONDS)
    assert waiting["question"] == {
        "question": question["question"],
        "input_schema": APPROVAL_SCHEMA,
    }, waiting
    assert _listed_questions(recorder, human_input_deploy, request_id) == [
        {"request_id": request_id, **question}
    ]

    approved = answer(
        recorder, endpoint, request_id, {"approve": True}, question=question["id"]
    )
    assert approved.code == 202, approved.output

    status = finished(recorder, endpoint, request_id, timeout=120)
    assert status["status"] == "done", status
    assert status["result"] == {"greetings": ["Hello, Ada! I'm the HelloAgent!"]}
    assert _listed_questions(recorder, human_input_deploy, request_id) == []


def test_a_stateful_replica_holds_a_request_until_it_is_cleaned_up(
    recorder, human_input_deploy
):
    """HelloAgent's replica counts each request it ran a call of in its heartbeat's
    `open_requests`, which holds its drain, and lets go of it once the Global
    Controller's cleanup has locked the request."""
    store = human_input_deploy.store
    endpoint = human_input_deploy.endpoint
    agent = qualified(workflow_dir(human_input_deploy.directory), "HelloAgent")
    [replica] = routed_replicas(store, agent)
    heartbeat = f"controller:{replica.address}:metrics"

    def open_requests(count):
        return store.hget(heartbeat, "open_requests") == str(count)

    poll(
        lambda: open_requests(0),
        timeout=CLEANUP_TIMEOUT,
        interval=1,
        what=f"{agent} to let go of the earlier requests",
    )
    request_id = submit(recorder, endpoint, "greet Grace")
    [question] = _waiting_status(recorder, human_input_deploy, request_id)["questions"]
    poll(
        lambda: open_requests(1),
        timeout=30,
        interval=1,
        what=f"{agent} to hold request {request_id}",
    )
    approved = answer(
        recorder, endpoint, request_id, {"approve": True}, question=question["id"]
    )
    assert approved.code == 202, approved.output
    status = finished(recorder, endpoint, request_id, timeout=120)
    assert status["status"] == "done", status
    poll(
        lambda: store.exists(f"request:{request_id}:locked") and open_requests(0),
        timeout=CLEANUP_TIMEOUT,
        interval=1,
        what=f"{agent} to let go of request {request_id} once it is cleaned up",
    )


def _wait_for_replacement(deployment, agent, replica):
    """Wait until a healthy replica of `agent` runs in place of `replica` and Workflow's
    replica, which reads the routes right after each heartbeat, sends its calls there."""
    store = deployment.store

    def replaced():
        routed = routed_replicas(store, agent)
        return (
            len(routed) == 1
            and routed[0] != replica
            and store.get(f"controller:{routed[0].address}:status") == "healthy"
        )

    poll(
        replaced,
        timeout=REPLACEMENT_TIMEOUT,
        interval=1,
        what=f"a healthy replica in place of {replica.replica_id}",
    )
    replaced_at = time.time()
    [caller] = routed_replicas(store, deployment.endpoint.agent)
    heartbeat = f"controller:{caller.address}:metrics"
    poll(
        lambda: float(store.hget(heartbeat, "observed_at")) > replaced_at,
        timeout=30,
        interval=1,
        what=f"{caller.replica_id} to read the new routes",
    )


@pytest.mark.parametrize(
    ("stopped_by", "exit_code"),
    [("docker stop", "0"), ("agent stop", "137")],
    ids=["docker-stop", "agent-stop"],
)
def test_a_stateful_replica_drains_until_its_request_is_cleaned_up(
    recorder, human_input_deploy, stopped_by, exit_code
):
    """HelloAgent's replica starts to drain in the middle of a call, on its own after
    `docker stop` or by the reconciler once its agent is stopped, and still answers it.
    With cleanup held off, the finished request in `open_requests` alone keeps the
    replica; let go, the drain ends well before its time limit. Exit code 0 means the
    replica stopped itself, 137 that the reconciler removed it."""
    store = human_input_deploy.store
    endpoint = human_input_deploy.endpoint
    agent = qualified(workflow_dir(human_input_deploy.directory), "HelloAgent")
    [replica] = routed_replicas(store, agent)
    docker_timeout = DRAIN_TIMEOUT_SECONDS + 60

    def heartbeat():
        return store.hgetall(f"controller:{replica.address}:metrics")

    def only_the_request_is_left():
        beat = heartbeat()
        return (
            beat.get("open_requests") == "1"
            and beat["pending_requests"] == "0"
            and beat["canyonos.agent.queue.length"] == "0"
            and beat["canyonos.agent.requests"]
            == beat["canyonos.agent.requests.completed"]
        )

    request_id = submit(recorder, endpoint, "greet Edsger")
    [question] = _waiting_status(recorder, human_input_deploy, request_id)["questions"]
    cleanup_lock = store.lock(
        f"request:{request_id}:cleanup_lock", timeout=DRAIN_TIMEOUT_SECONDS
    )
    try:
        with ThreadPoolExecutor(max_workers=2) as pool, cleanup_lock:
            exited = pool.submit(
                docker, recorder, ["wait", replica.container], timeout=docker_timeout
            )
            stopped_at = time.monotonic()
            if stopped_by == "docker stop":
                pool.submit(
                    docker,
                    recorder,
                    ["stop", replica.container],
                    timeout=docker_timeout,
                )
            else:
                store.sadd(STOPPED_AGENTS_KEY, agent)
            poll(
                lambda: heartbeat().get("canyonos.agent.draining") == "1",
                timeout=30,
                interval=1,
                what=f"{replica.replica_id} to start draining",
            )
            answer(
                recorder,
                endpoint,
                request_id,
                {"approve": True},
                question=question["id"],
            )
            status = finished(recorder, endpoint, request_id, timeout=120)
            assert status["status"] == "done", status
            poll(
                only_the_request_is_left,
                timeout=30,
                interval=1,
                what=f"{replica.replica_id} to hold only request {request_id}",
            )
            time.sleep(HOLD_SECONDS)
            assert not exited.done(), (
                f"{replica.container} was gone before {request_id} was cleaned up"
            )
        drain_seconds = time.monotonic() - stopped_at
        code = exited.result().output.strip()
        assert drain_seconds < DRAIN_TIMEOUT_SECONDS, (
            f"{replica.container} left after {drain_seconds:.0f} s, at the drain's limit"
        )
        assert code == exit_code, f"{replica.container} exited {code}"
    finally:
        store.srem(STOPPED_AGENTS_KEY, agent)
        _wait_for_replacement(human_input_deploy, agent, replica)


def test_a_reviewer_rejects_a_gated_call_after_a_malformed_answer(
    recorder, human_input_deploy
):
    endpoint = human_input_deploy.endpoint
    request_id = submit(recorder, endpoint, "greet Mallory")
    [first] = _waiting_status(recorder, human_input_deploy, request_id)["questions"]
    _assert_review(first, "Mallory")

    # An answer without a true or false `approve` is asked again, as a new question.
    malformed = answer(recorder, endpoint, request_id, {"approve": "maybe"})
    assert malformed.code == 202, malformed.output
    [again] = poll(
        lambda: [
            question
            for question in _listed_questions(recorder, human_input_deploy, request_id)
            if question["id"] != first["id"]
        ],
        timeout=120,
        interval=1,
        what=f"the review of {request_id} asked again",
    )
    _assert_review(again, "Mallory")

    store = human_input_deploy.store
    with store.lock(f"request:{request_id}:cleanup_lock", timeout=180):
        rejected = answer(
            recorder,
            endpoint,
            request_id,
            {"approve": False, "message": "not today"},
            question=again["id"],
        )
        assert rejected.code == 202, rejected.output

        status = finished(recorder, endpoint, request_id, timeout=120)
        assert status["status"] == "error", status
        assert "Rejected by a reviewer: not today" in status["error"], status
        assert _hello_failure(store, request_id) == (
            "review.rejected",
            "Rejected by a reviewer: not today",
        )


def test_an_unanswered_review_times_out_and_is_no_longer_listed(
    recorder, human_input_deploy
):
    endpoint = human_input_deploy.endpoint
    request_id = submit(recorder, endpoint, "unreviewed")
    [review] = _waiting_status(recorder, human_input_deploy, request_id)["questions"]
    _assert_review(review, "nobody")
    _assert_expires(review, REVIEW_TIMEOUT_SECONDS)
    assert _listed_questions(recorder, human_input_deploy, request_id) == [
        {"request_id": request_id, **review}
    ]

    # Nobody answers: once its time is up the gated call fails, and the workflow
    # catches that and asks its own question, so the request goes on past the review.
    def only_the_workflows_question():
        listed = _listed_questions(recorder, human_input_deploy, request_id)
        return listed if [q["question"] for q in listed] == [QUESTION] else None

    [question] = poll(
        only_the_workflows_question,
        timeout=REVIEW_TIMEOUT_SECONDS + 120,
        interval=2,
        what=f"the review of {request_id} to time out",
    )
    [waiting] = _waiting_status(recorder, human_input_deploy, request_id)["questions"]
    assert {"request_id": request_id, **waiting} == question, waiting
    timed_out = (
        f"No reviewer in {REVIEWERS} answered within {REVIEW_TIMEOUT_SECONDS} seconds"
    )
    assert _hello_failure(human_input_deploy.store, request_id) == (
        "review.timed_out",
        timed_out,
    )

    answered = answer(
        recorder, endpoint, request_id, {"input": "late"}, question=question["id"]
    )
    assert answered.code == 202, answered.output
    status = finished(recorder, endpoint, request_id, timeout=120)
    assert status["status"] == "done", status
    assert timed_out in status["result"]["greeting"], status
    assert status["result"]["answer"] == "late", status


def test_two_waiting_reviews_are_answered_by_their_ids(recorder, human_input_deploy):
    endpoint = human_input_deploy.endpoint
    request_id = submit(recorder, endpoint, "greet one two")
    waiting = _waiting_status(recorder, human_input_deploy, request_id, count=2)
    questions = waiting["questions"]
    assert questions[0]["asked_at"] <= questions[1]["asked_at"], questions
    assert waiting["question"]["question"] == questions[0]["question"], waiting
    by_name = {
        question["question"]["arguments"]["name"]: question for question in questions
    }
    _assert_review(by_name["one"], "one")
    _assert_review(by_name["two"], "two")
    assert _listed_questions(recorder, human_input_deploy, request_id) == [
        {"request_id": request_id, **question} for question in questions
    ]

    # The newest one first, by its id; answering it twice finds it gone.
    newest = questions[1]
    first = answer(
        recorder, endpoint, request_id, {"approve": True}, question=newest["id"]
    )
    assert first.code == 202, first.output
    repeated = answer(
        recorder,
        endpoint,
        request_id,
        {"approve": True},
        question=newest["id"],
        check=False,
    )
    assert repeated.code == 409, repeated.output
    assert repeated.json()["error"] == "requests.not_waiting", repeated.output
    assert repeated.json()["message"] == (
        f"Question {newest['id']} of request {request_id} is not waiting for an answer"
    ), repeated.output

    [left] = _waiting_status(recorder, human_input_deploy, request_id)["questions"]
    assert left == questions[0], left
    second = answer(
        recorder, endpoint, request_id, {"approve": True}, question=left["id"]
    )
    assert second.code == 202, second.output

    status = finished(recorder, endpoint, request_id, timeout=120)
    assert status["result"] == {
        "greetings": [
            "Hello, one! I'm the HelloAgent!",
            "Hello, two! I'm the HelloAgent!",
        ]
    }, status


def test_chat_finds_adds_switches_and_deletes_workflows_and_answers_questions(
    recorder, human_input_deploy
):
    endpoint = human_input_deploy.endpoint
    url = f"{endpoint.url}/{endpoint.route}"
    body = shlex.quote(json.dumps({endpoint.argument: "your query"}))
    curl = (
        f'curl -X POST {url} -H "Authorization: Bearer {endpoint.api_key}" '
        f'-H "Content-Type: application/json" -d {body}'
    )
    box = f"{endpoint.argument} (str)"
    outside = human_input_deploy.directory.parent

    def chat(cwd, answers, shown=None):
        call = canyonos_in_terminal(
            recorder, ["chat"], cwd=cwd, answers=answers, timeout=180
        )
        assert call.code == 0, call.output
        if shown is not None:
            assert shown in call.output, call.output
            assert re.search(r"request [0-9a-f]{32} · ", call.output), call.output

    # In the workflow group's folder its workflow is there without a curl; the answer is
    # fixed with the arrow, Delete and Home keys.
    chat(
        human_input_deploy.directory,
        [
            (box, "pause\r"),
            ("the question above", "emember thxis\x1b[D\x1b[D\x1b[D\x1b[3~\x1b[Hr\r"),
            (box, "/quit\r"),
        ],
        "answer  remember this",
    )
    # Its result comes back from /recent, without typing the request ID.
    chat(
        human_input_deploy.directory,
        [
            (box, "/rec\t\r"),
            ("Show the result of", "\r"),
            # Typed only once the next box is up: keys sent while the result is
            # still being shown are lost.
            ("answer  remember this", ""),
            (box, "/quit\r"),
        ],
    )
    # Elsewhere it is deleted, refused from a curl that isn't a workflow's, added back
    # from its own, and answered with a pasted newline; then deleted for good.
    chat(
        outside,
        [
            ("/ commands", "/sw\t\r"),
            ("Switch to", "d"),
            ("/ commands", "/add curl -X POST http://127.0.0.1:9/x -d '{}'\r"),
            ("not a workflow's curl command", f"/add {curl}\r"),
            (box, "pause\r"),
            ("the question above", "and\rthis café\r"),
            (box, "/quit\r"),
        ],
        # Text with a line break shows as Markdown, which joins the lines.
        "and this café",
    )
    chat(
        outside,
        [("/ commands", "/switch\r"), ("Switch to", "d"), ("/ commands", "/quit\r")],
    )
    assert url not in (Path.home() / ".canyonos" / "chat.json").read_text()


def test_failed_status_recovers_from_its_stored_span(recorder, human_input_deploy):
    request_id = submit(recorder, human_input_deploy.endpoint, "fail")
    live = finished(recorder, human_input_deploy.endpoint, request_id, timeout=120)
    assert live["status"] == "error", live
    assert FAILURE in (live.get("error") or ""), live

    stored = poll(
        lambda: _span_failure(recorder, request_id),
        timeout=120,
        interval=2,
        what=f"failed root span for {request_id}",
    )
    status_code, status_message = stored
    assert status_code == "STATUS_CODE_ERROR", stored
    assert status_message == live["error"], stored

    request = f"request:{request_id}"

    def cleaned_up():
        live_keys = human_input_deploy.store.exists(
            f"{request}:futures", f"{request}:future"
        )
        return not live_keys and human_input_deploy.store.exists(f"{request}:result")

    poll(
        cleaned_up,
        timeout=CLEANUP_TIMEOUT,
        what=f"cleanup to move {request} to {request}:result",
    )
    assert human_input_deploy.store.delete(f"{request}:result") == 1

    recovered = http(
        recorder,
        "GET",
        f"{human_input_deploy.endpoint.url}/status/{request_id}",
        headers=human_input_deploy.endpoint.headers,
    ).json()
    assert recovered == {
        "request_id": request_id,
        "status": "error",
        "error": status_message,
    }, recovered


def test_a_root_call_sent_again_runs_once_unless_it_is_a_rerun(
    recorder, human_input_deploy
):
    """A root call sent again, as after a lost reply, runs on no replica a second time.
    A new send with a `rerun` token runs again. The replica records that it took the
    call before Execute answers, so a call lost while queued is noticed."""
    store = human_input_deploy.store
    request_id = submit(recorder, human_input_deploy.endpoint, "pause")
    _waiting_status(recorder, human_input_deploy, request_id)
    root_id = store.get(f"request:{request_id}:future")
    root = store.hgetall(f"future:{root_id}")
    taken_by = root["taken_by"]
    assert root["taken_started_at"], root
    payload = {
        "future_id": root_id,
        "request_id": request_id,
        "parent": "",
        "service": root["service"],
        "function": root["method"],
        "args": json.loads(root["args"]),
        "future_args": [],
        "future_refs": [],
        "created_at": root["created_at"],
    }
    queued = "Request queued successfully"

    # The same send again, to the replica that took it and to a replica of another agent.
    workflow_container = _replica_container(human_input_deploy, taken_by)
    assert _execute(recorder, workflow_container, taken_by, payload) == queued
    routed = store.hgetall("routing_table:addresses")
    other = next(
        json.loads(addresses)[0]
        for agent, addresses in routed.items()
        if agent != root["service"] and json.loads(addresses)
    )
    other_container = _replica_container(human_input_deploy, other)
    assert _execute(recorder, other_container, other, payload) == queued
    assert store.hget(f"future:{root_id}", "taken_by") == taken_by
    # Time for a second run to ask its question, had one started.
    time.sleep(10)
    _waiting_status(recorder, human_input_deploy, request_id)

    # A rerun, as the Global Controller sends one: taken again, and recorded at once.
    store.hdel(f"future:{root_id}", "taken_by", "taken_started_at")
    rerun = {**payload, "rerun": "e2e-rerun"}
    assert _execute(recorder, workflow_container, taken_by, rerun) == queued
    assert store.hget(f"future:{root_id}", "taken_by") == taken_by
    waiting = _waiting_status(recorder, human_input_deploy, request_id, count=2)

    # `canyonos clean` waits minutes for a replica whose call still waits for its answer.
    # The first answer can end the request, which then takes no other.
    for question in waiting["questions"]:
        answer(
            recorder,
            human_input_deploy.endpoint,
            request_id,
            {"input": "done"},
            question=question["id"],
            check=False,
        )
