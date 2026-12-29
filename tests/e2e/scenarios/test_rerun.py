# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A workflow whose policy.yaml sets `limits.max_reruns` keeps a request that waits on a
person when the replica running it restarts. The Global Controller sends the root call
to the replica again. The call runs from the start, gets the earlier run's call to
HelloAgent back without calling it, and takes over its question, which keeps its id and
times. The person's answer reaches it, and the request finishes. A call the earlier
run made that still runs on its own replica is followed there, not run a second time.
A model call the earlier run made is answered from its kept response, so the model is
called once. When HelloAgent's replica restarts during a call Workflow waits on,
Workflow's Local Controller sends that call again. A Redis outage longer than a lost
replica's missed heartbeats loses no replica: the calls running through it finish, each
after one run. Once the reruns are used up, a restart fails the request as it would
without the setting. A stateful agent's lost call fails at once and never runs again,
whether it is a request's root call or a call of an agent that itself runs again."""

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import json
import time

import pytest
import redis
import yaml

from .. import fake_openrouter
from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    Endpoint,
    answer,
    canyonos,
    deployed_endpoint,
    docker,
    docker_group,
    docker_name,
    finished,
    http,
    poll,
    qualified,
    stage,
    stop_workflow_group,
    submit,
    workflow_dir,
    workflow_group_containers,
    workflow_group_redis,
)
from ..workflows import load_workflow

QUESTION = "What should the workflow remember?"
# How long HelloAgent.slow runs: long enough to restart Workflow's replica while it does.
SLOW_SECONDS = 60
# What HelloAgent.hello and HelloAgent.slow log once per run, with the name after it.
HELLO_MARKER = "hello call started for"
SLOW_MARKER = "slow call started for"
# What Workflow logs once per run, before it asks the person.
ASK_MARKER = "asking the person"
# How long the slow call of a replica that restarts runs: long enough to restart the
# replica while it does, and short enough to run twice.
CHILD_SECONDS = 20
# How long Redis is stopped: more than the 6 heartbeats, one every 5 seconds, that a
# replica may miss before its calls count as lost.
OUTAGE_SECONDS = 45
# How long HelloAgent.slow runs through the outage: it still runs for several heartbeats
# once Redis is back.
OUTAGE_CALL_SECONDS = OUTAGE_SECONDS + 45
# What Workflow logs once per run, with its query after it, before it waits on that call.
OUTAGE_MARKER = "waiting through the outage for"
# The text of Workflow's model call; the fake OpenRouter answers it with MODEL_ANSWER.
MODEL_PROMPT = "REPLAY: say something to keep."
MODEL_ANSWER = "kept model answer"
WORKFLOW = f'''\
import logging

from agents.hello_agent import HelloAgent
from agents.stateful_agent import StatefulAgent

logger = logging.getLogger("e2e.rerun")
logger.setLevel(logging.INFO)


class Workflow:
    def main(self, query: str):
        if query.startswith("model-"):
            # A model call through the LLM gateway, then a question: the restart comes
            # while the call waits, after the model answered.
            import httpx

            response = httpx.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={{"Authorization": "Bearer not-a-real-key"}},
                json={{
                    "model": "stand-in/any-model",
                    "messages": [
                        {{"role": "user", "content": "{MODEL_PROMPT} " + query}}
                    ],
                }},
                timeout=120,
            )
            response.raise_for_status()
            reply = response.json()["choices"][0]["message"]["content"]
            logger.info("{ASK_MARKER}")
            answer = input("{QUESTION}")
            return {{"model": reply, "answer": answer}}
        if query.startswith("child-"):
            # Waited on at once: Workflow's replica waits while HelloAgent's restarts.
            return {{"slow": str(HelloAgent().slow(name=query, seconds={CHILD_SECONDS}))}}
        if query.startswith("outage-"):
            logger.info("{OUTAGE_MARKER} %s", query)
            slow = HelloAgent().slow(name=query, seconds={OUTAGE_CALL_SECONDS})
            return {{"slow": str(slow)}}
        if query.startswith("stateful-"):
            # The call fails when StatefulAgent's replica restarts, then Workflow asks.
            try:
                slow = str(StatefulAgent().slow(name=query, seconds={CHILD_SECONDS}))
            except Exception as error:
                slow = str(error)
            logger.info("{ASK_MARKER}")
            return {{"slow": slow, "answer": input("{QUESTION}")}}
        if query.startswith("slow-"):
            # Not waited on until the person answered: it still runs at the restart.
            slow = HelloAgent().slow(name=query, seconds={SLOW_SECONDS})
            logger.info("{ASK_MARKER}")
            answer = input("{QUESTION}")
            return {{"slow": str(slow), "answer": answer}}
        greeting = str(HelloAgent().hello(name=query))
        logger.info("{ASK_MARKER}")
        answer = input("{QUESTION}")
        return {{"greeting": greeting, "answer": answer}}
'''
HELLO_AGENT = f'''\
import logging
import time

logger = logging.getLogger("e2e.rerun")
logger.setLevel(logging.INFO)


class HelloAgent(object):
    def __init__(self):
        self.tools = [self.hello, self.slow]

    def hello(self, name: str) -> str:
        """Greet someone by name."""
        logger.info("{HELLO_MARKER} %s", name)
        return f"Hello, {{name}}! I'm the HelloAgent!"

    def slow(self, name: str, seconds: int) -> str:
        """Greet someone by name after `seconds`."""
        logger.info("{SLOW_MARKER} %s", name)
        time.sleep(seconds)
        return f"Hello, {{name}}! I'm the slow HelloAgent!"
'''
STATEFUL_AGENT = HELLO_AGENT.replace("HelloAgent", "StatefulAgent")
POLICY = """\
rules: []
limits:
  max_reruns: 1
"""
# HelloAgent.slow, declared after HelloAgent.hello in workflow_config.yaml.
HELLO_FUNCTION = """\
      - name: hello
        arguments:
          - name: name
            type: str
        returns:
          type: str
"""
SLOW_FUNCTION = """\
      - name: slow
        arguments:
          - name: name
            type: str
          - name: seconds
            type: int
        returns:
          type: str
"""
# Workflow's agent entry, which gets httpx for its model call.
WORKFLOW_AGENT = """\
  - name: Workflow
    entrypoint: agents/workflow.py
"""
# The agent entry added before Workflow's.
STATEFUL_AGENT_ENTRY = f"""\
  - name: StatefulAgent
    entrypoint: agents/stateful_agent.py
    stateful: true
    functions:
{SLOW_FUNCTION}
"""
# Time for a lost replica to be noticed, the call sent again and its question listed.
RERUN_TIMEOUT = 180
# How a lost call's error ends. Which check sees the replica lost first depends on
# timing: its new process, or its absence from the routing table while it restarts.
LOST_REPLICA_MESSAGES = (
    "stopped before it finished: its replica restarted.",
    "stopped before it finished: its replica is gone (its machine may have stopped).",
)
# What the LLM gateway logs when it answers a model call from a kept response.
REPLAYED_MARKER = "model call from its earlier run"


@dataclass(frozen=True)
class RerunDeploy:
    directory: Path
    endpoint: Endpoint
    store: redis.Redis
    group: str


@contextmanager
def _deployed(recorder, parent, workflow_settings=""):
    """helloworld, whose Workflow greets, then asks the person, with one rerun allowed.
    `workflow_settings` are added to Workflow's agent entry."""
    directory = stage(recorder, load_workflow("helloworld"), parent, {})
    folder = workflow_dir(directory)
    (folder / "agents" / "workflow.py").write_text(WORKFLOW)
    (folder / "agents" / "hello_agent.py").write_text(HELLO_AGENT)
    (folder / "agents" / "stateful_agent.py").write_text(STATEFUL_AGENT)
    config = folder / "config" / "workflow_config.yaml"
    text = config.read_text()
    assert text.count(HELLO_FUNCTION) == 1, text
    assert text.count(WORKFLOW_AGENT) == 1, text
    text = text.replace(HELLO_FUNCTION, HELLO_FUNCTION + SLOW_FUNCTION)
    text = text.replace(
        WORKFLOW_AGENT,
        f"{STATEFUL_AGENT_ENTRY}{WORKFLOW_AGENT}"
        f"    requirements: [httpx]\n{workflow_settings}",
    )
    config.write_text(text)
    (folder / "config" / "policy.yaml").write_text(POLICY)
    # helloworld turns logs off; the runs are counted from each call's log stream.
    group_config = directory / "workflow_group.yaml"
    settings = yaml.safe_load(group_config.read_text())
    settings["logs"] = True
    group_config.write_text(yaml.safe_dump(settings))
    reply = {"contains": MODEL_PROMPT, "content": MODEL_ANSWER}
    with fake_openrouter.shared.lock:
        fake_openrouter.shared.replies.append(reply)
    try:
        canyonos(
            recorder, ["deploy", str(folder)], cwd=directory, timeout=DEPLOY_TIMEOUT
        )
        yield RerunDeploy(
            directory=directory,
            endpoint=deployed_endpoint(recorder, directory),
            store=workflow_group_redis(recorder, directory),
            group=docker_group(recorder, directory),
        )
    finally:
        with fake_openrouter.shared.lock:
            fake_openrouter.shared.replies.remove(reply)
        stop = stop_workflow_group(recorder, directory, clean=True)
        assert stop is None or stop.code == 0, stop.output[-2000:]


@pytest.fixture(scope="module")
def rerun_deploy(recorder, images, tmp_path_factory):
    with _deployed(recorder, tmp_path_factory.mktemp("rerun")) as deploy:
        yield deploy


@pytest.fixture
def stateful_workflow_deploy(recorder, images, tmp_path_factory):
    """The same workflow, with Workflow stateful."""
    parent = tmp_path_factory.mktemp("rerun-stateful")
    with _deployed(recorder, parent, "    stateful: true\n") as deploy:
        yield deploy


def _waiting(store, request_id):
    """The request's waiting list, as entries."""
    return [
        json.loads(raw) for raw in store.lrange(f"request:{request_id}:waiting", 0, -1)
    ]


def _root_id(store, request_id):
    return store.get(f"request:{request_id}:future")


def _root(store, request_id):
    return store.hgetall(f"future:{_root_id(store, request_id)}")


def _calls_to(store, request_id, agent):
    """The calls of the request to `agent`, by id."""
    calls = {}
    for future_id in store.smembers(f"request:{request_id}:futures"):
        record = store.hgetall(f"future:{future_id}")
        if record.get("service") == agent:
            calls[future_id] = record
    return calls


def _runs(store, future_id, marker):
    """How many runs of call `future_id` logged `marker`. The call keeps its id in every
    run, so its log stream holds the lines of each, whichever container ran it, until
    its request is cleaned up."""
    return sum(
        json.loads(fields["e"])["Body"].startswith(marker)
        for _, fields in store.xrange(f"future:{future_id}:logs")
    )


def _status_is_read(recorder, endpoint, request_id):
    url = f"{endpoint.url}/status/{request_id}"
    call = http(recorder, "GET", url, headers=endpoint.headers, check=False)
    return call.code == 200


def _claimed_by_a_rerun(record):
    """Whether a run of its parent after the first took this earlier run's call."""
    return any(field.startswith("run:") for field in record)


def _one_question(store, request_id, *, taken_before=None):
    """The request's one waiting question once it is listed. With `taken_before`, the
    `taken_started_at` of the process that held the root call before its replica was
    lost: only once a new process took the root call again, whether at the same address
    or at a new one, and its run reached the question. A question taken over keeps its
    entry's id and times, so the entry alone does not tell the runs apart."""
    root_id = _root_id(store, request_id) if taken_before else None

    def listed():
        entries = _waiting(store, request_id)
        if len(entries) != 1:
            return None
        if taken_before:
            taken = store.hget(f"future:{root_id}", "taken_started_at")
            if not taken or taken == taken_before:
                return None
            if _runs(store, root_id, ASK_MARKER) < 2:
                return None
        return entries[0]

    return poll(listed, timeout=RERUN_TIMEOUT, interval=2, what="one waiting question")


def _taken_started_at(store, request_id):
    """When the process that took the request's root call started."""
    taken = _root(store, request_id).get("taken_started_at")
    assert taken, _root(store, request_id)
    return taken


def _slow_call(store, request_id, agent):
    """The id and record of the request's one call to `agent`, once its `slow` runs."""

    def started():
        calls = _calls_to(store, request_id, agent)
        return calls if any(_runs(store, call, SLOW_MARKER) for call in calls) else None

    [(slow_id, slow)] = poll(
        started, timeout=RERUN_TIMEOUT, interval=2, what=f"{agent}.slow to start"
    ).items()
    assert slow.get("result") is None, slow
    assert slow.get("taken_started_at"), slow
    return slow_id, slow


def _answer(recorder, endpoint, request_id, text):
    """Answer the request's question with `text`, once the process that holds it takes
    the answer."""

    def answered():
        call = answer(recorder, endpoint, request_id, {"input": text}, check=False)
        return call if call.code == 202 else None

    poll(answered, timeout=RERUN_TIMEOUT, interval=3, what="an accepted answer")


def _container(recorder, deploy, agent):
    """The container of `agent`'s one replica."""
    name = docker_name(qualified(workflow_dir(deploy.directory), agent))
    [container] = [
        container
        for container in workflow_group_containers(recorder, deploy.group)
        if name in container
    ]
    return container


def _restart_replica(recorder, deploy, agent):
    """Kill and start again the container of `agent`'s one replica, as a crash or a
    replaced pod would. Its process is new; the reconciler may also replace the
    container, and the replica comes back at a new address."""
    docker(recorder, ["restart", "-t", "0", _container(recorder, deploy, agent)])


def _restart_workflow_replica(recorder, deploy):
    _restart_replica(recorder, deploy, "Workflow")


def _model_calls(prompt):
    """The calls the fake OpenRouter got whose prompt is `prompt`."""
    with fake_openrouter.shared.lock:
        return [
            call for call in fake_openrouter.shared.ledger if call["prompt"] == prompt
        ]


def test_a_restart_keeps_a_waiting_request_when_reruns_are_allowed(
    recorder, rerun_deploy
):
    store, endpoint = rerun_deploy.store, rerun_deploy.endpoint
    hello = qualified(workflow_dir(rerun_deploy.directory), "HelloAgent")
    request_id = submit(recorder, endpoint, "World")
    asked = _one_question(store, request_id)
    taken_before = _taken_started_at(store, request_id)
    [(greeted_id, greeted)] = _calls_to(store, request_id, hello).items()
    assert greeted.get("result") is not None, greeted

    _restart_workflow_replica(recorder, rerun_deploy)

    taken_over = _one_question(store, request_id, taken_before=taken_before)
    # The same question, asked at the same time: its wait limit did not start over.
    assert taken_over["future_id"] == asked["future_id"], (asked, taken_over)
    assert taken_over["asked_at"] == asked["asked_at"], (asked, taken_over)
    assert taken_over.get("expires_at") == asked.get("expires_at"), (asked, taken_over)
    # The rerun took the earlier run's call to HelloAgent and got its answer back:
    # HelloAgent ran once. The rerun already asked, after it had HelloAgent's answer.
    [(again_id, again)] = _calls_to(store, request_id, hello).items()
    assert again_id == greeted_id
    assert _claimed_by_a_rerun(again), again
    assert again.get("result") == greeted["result"], again
    assert again.get("taken_started_at") == greeted.get("taken_started_at"), again
    assert _runs(store, greeted_id, HELLO_MARKER) == 1
    assert _root(store, request_id).get("reruns") == "1"

    _answer(recorder, endpoint, request_id, "remember this")
    status = finished(recorder, endpoint, request_id, timeout=120)
    assert status == {
        "request_id": request_id,
        "status": "done",
        "result": {
            "greeting": "Hello, World! I'm the HelloAgent!",
            "answer": "remember this",
        },
    }, status


def test_a_call_still_running_on_its_replica_is_not_run_again(recorder, rerun_deploy):
    store, endpoint = rerun_deploy.store, rerun_deploy.endpoint
    hello = qualified(workflow_dir(rerun_deploy.directory), "HelloAgent")
    name = "slow-follow"
    request_id = submit(recorder, endpoint, name)
    asked = _one_question(store, request_id)
    taken_before = _taken_started_at(store, request_id)
    [(slow_id, slow)] = _calls_to(store, request_id, hello).items()
    assert slow.get("result") is None, slow
    assert slow.get("taken_by"), slow

    _restart_workflow_replica(recorder, rerun_deploy)

    taken_over = _one_question(store, request_id, taken_before=taken_before)
    assert taken_over["future_id"] == asked["future_id"], (asked, taken_over)
    # The rerun took the slow call while it still ran on HelloAgent's replica; had it
    # finished, this test would prove the reuse of a finished call instead.
    [(again_id, again)] = _calls_to(store, request_id, hello).items()
    assert again_id == slow_id
    assert _claimed_by_a_rerun(again), again
    assert again.get("result") is None, again

    # It follows the call there: the same call, taken by the same process, finished
    # there after one run, never run again.
    def slow_finished():
        record = store.hgetall(f"future:{slow_id}")
        return record if record.get("result") is not None else None

    done = poll(
        slow_finished,
        timeout=SLOW_SECONDS + RERUN_TIMEOUT,
        interval=2,
        what="the slow call to finish",
    )
    assert done.get("taken_started_at") == slow.get("taken_started_at"), done
    assert int(done.get("reruns") or 0) == 0, done
    assert _runs(store, slow_id, SLOW_MARKER) == 1

    _answer(recorder, endpoint, request_id, "keep going")
    status = finished(recorder, endpoint, request_id, timeout=RERUN_TIMEOUT)
    assert status == {
        "request_id": request_id,
        "status": "done",
        "result": {
            "slow": f"Hello, {name}! I'm the slow HelloAgent!",
            "answer": "keep going",
        },
    }, status


def test_a_rerun_gets_its_model_responses_back(recorder, rerun_deploy):
    store, endpoint = rerun_deploy.store, rerun_deploy.endpoint
    name = "model-replay"
    prompt = f"{MODEL_PROMPT} {name}"
    request_id = submit(recorder, endpoint, name)
    _one_question(store, request_id)
    taken_before = _taken_started_at(store, request_id)
    root_id = _root_id(store, request_id)
    # The model answered once, and its response is kept for a rerun.
    assert len(_model_calls(prompt)) == 1, fake_openrouter.shared.ledger
    kept = store.hgetall(f"future:{root_id}:model")
    assert [field for field in kept if field.startswith("model:")], kept
    assert kept.get("request_id") == request_id, kept

    _restart_workflow_replica(recorder, rerun_deploy)

    _one_question(store, request_id, taken_before=taken_before)
    # The rerun sent the same model call, and the LLM gateway answered it from the kept
    # response: the model was not called again.
    replayed = f"{REPLAYED_MARKER} (future={root_id})"

    def answered_from_kept():
        workflow = _container(recorder, rerun_deploy, "Workflow")
        logs = docker(recorder, ["logs", workflow])
        return logs if replayed in logs.output else None

    poll(
        answered_from_kept,
        timeout=RERUN_TIMEOUT,
        interval=2,
        what="the LLM gateway to answer from the kept response",
    )
    assert len(_model_calls(prompt)) == 1, fake_openrouter.shared.ledger

    _answer(recorder, endpoint, request_id, "replayed")
    status = finished(recorder, endpoint, request_id, timeout=120)
    assert status == {
        "request_id": request_id,
        "status": "done",
        "result": {"model": MODEL_ANSWER, "answer": "replayed"},
    }, status
    assert len(_model_calls(prompt)) == 1, fake_openrouter.shared.ledger
    # No run comes after the result, so the kept responses are gone.
    assert not store.exists(f"future:{root_id}:model")


def test_a_child_call_whose_replica_restarts_runs_again(recorder, rerun_deploy):
    store, endpoint = rerun_deploy.store, rerun_deploy.endpoint
    hello = qualified(workflow_dir(rerun_deploy.directory), "HelloAgent")
    name = "child-rerun"
    request_id = submit(recorder, endpoint, name)
    slow_id, slow = _slow_call(store, request_id, hello)

    _restart_replica(recorder, rerun_deploy, "HelloAgent")

    # Workflow's Local Controller sends the same call again, once, and a new process
    # takes it and runs it. The request's records are read before it finishes, since
    # cleanup removes them.
    def ran_again():
        calls = _calls_to(store, request_id, hello)
        taken = calls.get(slow_id, {}).get("taken_started_at")
        if not taken or taken == slow["taken_started_at"]:
            return None
        return calls if _runs(store, slow_id, SLOW_MARKER) >= 2 else None

    calls = poll(ran_again, timeout=RERUN_TIMEOUT, interval=2, what="a rerun")
    assert list(calls) == [slow_id], calls
    assert calls[slow_id].get("reruns") == "1", calls
    # It ran twice: once on the lost process, once on the new one.
    assert _runs(store, slow_id, SLOW_MARKER) == 2
    # Workflow's own call was not run again.
    assert _root(store, request_id).get("reruns") in (None, "0")

    status = finished(
        recorder, endpoint, request_id, timeout=CHILD_SECONDS + RERUN_TIMEOUT
    )
    assert status == {
        "request_id": request_id,
        "status": "done",
        "result": {"slow": f"Hello, {name}! I'm the slow HelloAgent!"},
    }, status


def test_a_redis_outage_neither_fails_nor_reruns_a_running_call(recorder, rerun_deploy):
    store, endpoint = rerun_deploy.store, rerun_deploy.endpoint
    hello = qualified(workflow_dir(rerun_deploy.directory), "HelloAgent")
    name = "outage-one-run"
    # The replicas that run both calls, by the line each logs once per run.
    replicas = {
        f"{OUTAGE_MARKER} {name}": _container(recorder, rerun_deploy, "Workflow"),
        f"{SLOW_MARKER} {name}": _container(recorder, rerun_deploy, "HelloAgent"),
    }
    request_id = submit(recorder, endpoint, name)
    _slow_call(store, request_id, hello)

    redis_container = f"{rerun_deploy.group}-redis-localhost"
    docker(recorder, ["stop", redis_container])
    try:
        time.sleep(OUTAGE_SECONDS)
    finally:
        docker(recorder, ["start", redis_container])
    poll(
        lambda: _status_is_read(recorder, endpoint, request_id),
        timeout=60,
        interval=1,
        what="the API to read the request's status",
    )

    status = finished(
        recorder, endpoint, request_id, timeout=OUTAGE_CALL_SECONDS + RERUN_TIMEOUT
    )
    assert status == {
        "request_id": request_id,
        "status": "done",
        "result": {"slow": f"Hello, {name}! I'm the slow HelloAgent!"},
    }, status
    for line, container in replicas.items():
        logs = docker(recorder, ["logs", container]).output
        assert logs.count(line) == 1, logs[-2000:]


def test_a_restart_past_max_reruns_fails_the_request(recorder, rerun_deploy):
    store, endpoint = rerun_deploy.store, rerun_deploy.endpoint
    request_id = submit(recorder, endpoint, "again")
    _one_question(store, request_id)
    taken_before = _taken_started_at(store, request_id)
    _restart_workflow_replica(recorder, rerun_deploy)
    _one_question(store, request_id, taken_before=taken_before)

    _restart_workflow_replica(recorder, rerun_deploy)

    status = finished(recorder, endpoint, request_id, timeout=RERUN_TIMEOUT)
    assert status["status"] == "error", status
    assert status["error"].endswith(LOST_REPLICA_MESSAGES), status


def test_a_stateful_agents_lost_call_is_not_sent_again(recorder, rerun_deploy):
    store, endpoint = rerun_deploy.store, rerun_deploy.endpoint
    agent = qualified(workflow_dir(rerun_deploy.directory), "StatefulAgent")
    request_id = submit(recorder, endpoint, "stateful-child")
    slow_id, _ = _slow_call(store, request_id, agent)

    _restart_replica(recorder, rerun_deploy, "StatefulAgent")

    _one_question(store, request_id)
    lost = _calls_to(store, request_id, agent)[slow_id]
    assert lost.get("failed") == "1", lost
    assert lost.get("error_name") == "ReplicaRemovedError", lost
    assert lost["error"].endswith(LOST_REPLICA_MESSAGES), lost

    # Workflow is not stateful, so it runs again, and gets the same failure back.
    taken_before = _taken_started_at(store, request_id)
    _restart_workflow_replica(recorder, rerun_deploy)
    _one_question(store, request_id, taken_before=taken_before)
    calls = _calls_to(store, request_id, agent)
    assert list(calls) == [slow_id], calls
    assert _claimed_by_a_rerun(calls[slow_id]), calls
    assert calls[slow_id].get("reruns") in (None, "0"), calls
    assert _runs(store, slow_id, SLOW_MARKER) == 1

    _answer(recorder, endpoint, request_id, "carry on")
    status = finished(recorder, endpoint, request_id, timeout=120)
    assert status == {
        "request_id": request_id,
        "status": "done",
        "result": {"slow": lost["error"], "answer": "carry on"},
    }, status


def test_a_stateful_workflows_lost_request_fails(recorder, stateful_workflow_deploy):
    store, endpoint = stateful_workflow_deploy.store, stateful_workflow_deploy.endpoint
    request_id = submit(recorder, endpoint, "World")
    _one_question(store, request_id)
    root_id = _root_id(store, request_id)

    # Cleanup held off, so the root call's record and logs are still there to read.
    with store.lock(f"request:{request_id}:cleanup_lock", timeout=RERUN_TIMEOUT + 120):
        _restart_workflow_replica(recorder, stateful_workflow_deploy)
        status = finished(recorder, endpoint, request_id, timeout=RERUN_TIMEOUT)
        assert status["status"] == "error", status
        assert status["error"].endswith(LOST_REPLICA_MESSAGES), status
        root = _root(store, request_id)
        assert root.get("error_name") == "ReplicaRemovedError", root
        assert root.get("reruns") in (None, "0"), root
        assert _runs(store, root_id, ASK_MARKER) == 1
