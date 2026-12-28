# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A stateful agent's call is never run again when its replica is lost, with
`limits.max_reruns` set: a request whose own agent is stateful fails with the lost
replica's error after one run, whether the replica crashed or its drain timed out, and a
rerun of a stateless caller gets its stateful agent's failure back instead of sending the
call again."""

from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
import signal

import psutil
import pytest
import redis
import yaml

from canyonos_core.reconciler.replicas import (
    DRAIN_TIMEOUT_SECONDS,
    process_pid,
    stop_process,
)
from canyonos_shared.failure_codes import REPLICA_REMOVED_ERROR

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    Endpoint,
    answer,
    canyonos,
    deployed_endpoint,
    docker,
    finished,
    http,
    poll,
    stage,
    stop_workflow_group,
    submit,
    workflow_dir,
    workflow_group_redis,
)
from ..workflows import load_workflow

# Time for a lost replica to be noticed and replaced, and its calls failed or sent again.
LOST_TIMEOUT = 180
# How long a root call runs: past the drain of its replica.
ROOT_SECONDS = DRAIN_TIMEOUT_SECONDS + 300
# How long the stateful agent's call runs: long enough to lose its replica meanwhile.
CHILD_SECONDS = 20
# What each agent logs once per run.
WORKFLOW_MARKER = "workflow run started"
ASK_MARKER = "asking the person"
CHILD_MARKER = "stateful call started"
LOST = "stopped before it finished: its replica"
DRAINED = "was removed (scaled down or replaced)"
SLOW_WORKFLOW = f"""\
import logging
import time

logger = logging.getLogger("e2e.can1307")
logger.setLevel(logging.INFO)


class Workflow:
    def main(self, query: str):
        logger.info("{WORKFLOW_MARKER}")
        time.sleep({ROOT_SECONDS})
        return {{"query": query}}
"""
CALLING_WORKFLOW = f"""\
import logging

from agents.hello_agent import HelloAgent

logger = logging.getLogger("e2e.can1307")
logger.setLevel(logging.INFO)


class Workflow:
    def main(self, query: str):
        logger.info("{WORKFLOW_MARKER}")
        try:
            greeting = str(HelloAgent().hello(name=query))
        except Exception as error:
            greeting = f"failed: {{error}}"
        logger.info("{ASK_MARKER}")
        return {{"greeting": greeting, "answer": input("Go on?")}}
"""
HELLO_AGENT = f'''\
import logging
import time

logger = logging.getLogger("e2e.can1307")
logger.setLevel(logging.INFO)


class HelloAgent(object):
    def __init__(self):
        self.tools = [self.hello]

    def hello(self, name: str) -> str:
        """Greet someone by name."""
        logger.info("{CHILD_MARKER}")
        time.sleep({CHILD_SECONDS})
        return f"Hello, {{name}}!"
'''


@dataclass(frozen=True)
class Deploy:
    endpoint: Endpoint
    store: redis.Redis


@contextmanager
def _deploy(recorder, parent, *, workflow, stateful, max_reruns):
    """helloworld with `workflow` as its Workflow agent, the agent `stateful` marked
    stateful and `max_reruns` set, both agents in one replica on every target."""
    directory = stage(recorder, load_workflow("helloworld"), parent, {})
    folder = workflow_dir(directory)
    (folder / "agents" / "workflow.py").write_text(workflow)
    (folder / "agents" / "hello_agent.py").write_text(HELLO_AGENT)
    config = folder / "config" / "workflow_config.yaml"
    settings = yaml.safe_load(config.read_text())
    [agent] = [agent for agent in settings["agents"] if agent["name"] == stateful]
    agent["stateful"] = True
    config.write_text(yaml.safe_dump(settings, sort_keys=False))
    (folder / "config" / "policy.yaml").write_text(
        yaml.safe_dump({"rules": [], "limits": {"max_reruns": max_reruns}})
    )
    group_config = directory / "workflow_group.yaml"
    settings = yaml.safe_load(group_config.read_text())
    # Each run is counted from its call's log stream.
    settings["logs"] = True
    settings["deploy_mode"] = "toy"
    group_config.write_text(yaml.safe_dump(settings))
    try:
        canyonos(
            recorder, ["deploy", str(folder)], cwd=directory, timeout=DEPLOY_TIMEOUT
        )
        yield Deploy(
            endpoint=deployed_endpoint(recorder, directory),
            store=workflow_group_redis(recorder, directory),
        )
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
        assert stop is None or stop.code == 0, stop.output[-2000:]


@pytest.fixture(scope="module")
def stateful_root(recorder, images, tmp_path_factory):
    """A workflow whose own agent is stateful, with one rerun allowed."""
    with _deploy(
        recorder,
        tmp_path_factory.mktemp("can1307-root"),
        workflow=SLOW_WORKFLOW,
        stateful="Workflow",
        max_reruns=1,
    ) as deploy:
        yield deploy


@pytest.fixture(scope="module")
def stateful_child(recorder, images, tmp_path_factory):
    """A stateless Workflow that calls a stateful HelloAgent, with two reruns allowed."""
    with _deploy(
        recorder,
        tmp_path_factory.mktemp("can1307-child"),
        workflow=CALLING_WORKFLOW,
        stateful="HelloAgent",
        max_reruns=2,
    ) as deploy:
        yield deploy


def _runs(store, future_id, marker):
    """How many runs of call `future_id` logged `marker`: the call keeps its id, so its
    log stream holds the lines of every run."""
    return sum(
        json.loads(fields["e"])["Body"].startswith(marker)
        for _, fields in store.xrange(f"future:{future_id}:logs")
    )


def _wait_for_run(store, future_id, marker, run):
    poll(
        lambda: _runs(store, future_id, marker) >= run,
        timeout=LOST_TIMEOUT,
        interval=1,
        what=f"run {run} of {future_id} to log {marker!r}",
    )


def _root_id(store, request_id):
    return poll(
        lambda: store.get(f"request:{request_id}:future"),
        timeout=30,
        interval=1,
        what=f"the root call of {request_id}",
    )


def _container(store, root_id):
    """The container, or on venv the process, of the replica that took the root call."""
    address = store.hget(f"future:{root_id}", "taken_by")
    [container] = [
        record["container_name"]
        for key in store.scan_iter("agent_instance:*")
        if (record := store.hgetall(key)).get("address") == address
    ]
    return container


def _crash(recorder, container):
    """End the replica at once; the reconciler, or Docker, starts a new process."""
    if recorder.target == "venv":
        stop_process(container)
    else:
        docker(recorder, ["restart", "-t", "0", container])


def _terminate(recorder, container):
    """Send the replica SIGTERM, which starts its drain."""
    if recorder.target != "venv":
        docker(recorder, ["kill", "--signal", "TERM", container])
        return
    pid = process_pid(container)
    assert pid, f"{container} is not running"
    # The output wrapper runs the replica as its child.
    for process in psutil.Process(pid).children() or [psutil.Process(pid)]:
        os.kill(process.pid, signal.SIGTERM)


def _failed_after_one_run(recorder, deploy, request_id, root_id, timeout):
    """The request's status once it failed; fails as soon as its root call runs twice."""
    url = f"{deploy.endpoint.url}/status/{request_id}"

    def settled():
        runs = _runs(deploy.store, root_id, WORKFLOW_MARKER)
        assert runs <= 1, f"the stateful agent's root call ran {runs} times"
        call = http(recorder, "GET", url, headers=deploy.endpoint.headers, check=False)
        if call.code != 200:
            return None
        return call.json() if call.json()["status"] in ("done", "error") else None

    status = poll(settled, timeout=timeout, interval=1, what=f"request {request_id}")
    assert status["status"] == "error", status
    return status


def test_a_stateful_root_call_fails_when_its_replica_crashes(recorder, stateful_root):
    store = stateful_root.store
    request_id = submit(recorder, stateful_root.endpoint, "crash")
    root_id = _root_id(store, request_id)
    _wait_for_run(store, root_id, WORKFLOW_MARKER, 1)

    _crash(recorder, _container(store, root_id))

    status = _failed_after_one_run(
        recorder, stateful_root, request_id, root_id, LOST_TIMEOUT
    )
    assert LOST in status["error"], status


def test_a_stateful_root_call_fails_when_its_replicas_drain_times_out(
    recorder, stateful_root
):
    """The draining replica fails the call itself, with the error of a removed replica,
    instead of leaving it to be found lost later."""
    store = stateful_root.store
    request_id = submit(recorder, stateful_root.endpoint, "drain")
    root_id = _root_id(store, request_id)
    _wait_for_run(store, root_id, WORKFLOW_MARKER, 1)

    _terminate(recorder, _container(store, root_id))

    status = _failed_after_one_run(
        recorder,
        stateful_root,
        request_id,
        root_id,
        DRAIN_TIMEOUT_SECONDS + LOST_TIMEOUT,
    )
    assert DRAINED in status["error"], status


def test_a_rerun_does_not_send_a_lost_stateful_call_again(recorder, stateful_child):
    """The first crash loses the stateful call and its caller. The caller's second run
    sees the call fail. The second crash loses only the caller, whose third run makes
    the same call and must get that failure back."""
    store, endpoint = stateful_child.store, stateful_child.endpoint
    request_id = submit(recorder, endpoint, "Ada")
    root_id = _root_id(store, request_id)

    def started():
        for future_id in store.smembers(f"request:{request_id}:futures"):
            if _runs(store, future_id, CHILD_MARKER):
                return future_id
        return None

    child_id = poll(
        started, timeout=LOST_TIMEOUT, interval=1, what="the stateful call to start"
    )
    _crash(recorder, _container(store, root_id))
    _wait_for_run(store, root_id, ASK_MARKER, 1)
    assert _runs(store, root_id, WORKFLOW_MARKER) == 2
    lost = store.hgetall(f"future:{child_id}")
    assert lost.get("error_name") == REPLICA_REMOVED_ERROR, lost
    assert _runs(store, child_id, CHILD_MARKER) == 1

    _crash(recorder, _container(store, root_id))
    _wait_for_run(store, root_id, ASK_MARKER, 2)

    assert _runs(store, root_id, WORKFLOW_MARKER) == 3
    assert _runs(store, child_id, CHILD_MARKER) == 1, "the stateful call ran again"
    again = store.hgetall(f"future:{child_id}")
    assert again.get("reruns") in (None, "0"), f"the call was sent again: {again}"
    assert again.get("error") == lost["error"], again

    poll(
        lambda: (
            answer(recorder, endpoint, request_id, {"input": "yes"}, check=False).code
            == 202
        ),
        timeout=LOST_TIMEOUT,
        interval=2,
        what="an accepted answer",
    )
    status = finished(recorder, endpoint, request_id, timeout=LOST_TIMEOUT)
    assert status["status"] == "done", status
    assert status["result"]["answer"] == "yes", status
    assert status["result"]["greeting"].startswith("failed: "), status
    assert LOST in status["result"]["greeting"], status
