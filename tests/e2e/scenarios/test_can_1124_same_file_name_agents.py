# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Two agents whose files share a name in different folders, `agents/first/agent.py`
and `agents/second/agent.py`, deploy as one workflow, and a call to each from a third
agent is a CanyonOS call to that agent, recorded in the request's trace, answered by
that agent's own code: not the other's, and not the real class run in the caller."""

import shutil
from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import pytest

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    Api,
    CallFailed,
    api_url,
    canyonos,
    deployed_workflow_id,
    poll,
    session_api_key,
    workflow_group_id,
    deployed_endpoint,
    qualified,
    result_of,
    stage,
    stop_workflow_group,
    workflow_dir,
)
from ..workflows import load_workflow

QUERY_TIMEOUT = 180
TRACE_TIMEOUT = 120

MANIFEST = """\
agents:
  - name: FirstAgent
    entrypoint: agents/first/agent.py
    functions:
      - name: who
        arguments:
          - name: query
            type: str
        returns:
          type: str

  - name: SecondAgent
    entrypoint: agents/second/agent.py
    functions:
      - name: who
        arguments:
          - name: query
            type: str
        returns:
          type: str

  - name: Workflow
    entrypoint: agents/workflow.py
    functions:
      - name: main
        arguments:
          - name: query
            type: str
        returns:
          type: dict

endpoint:
  routes:
    - agent: Workflow
      method: main
"""

# Each agent says which class answered, so a call answered by the other's code shows.
AGENT = """\
class {name}(object):
    def who(self, query: str) -> str:
        return "{name}:" + query
"""

POLICY = """\
rules:
  - match: {}
    access: all
"""

WORKFLOW = """\
from agents.first.agent import FirstAgent
from agents.second.agent import SecondAgent


class Workflow(object):
    def main(self, query: str = "x"):
        return {
            "first": FirstAgent().who(query=query),
            "second": SecondAgent().who(query=query),
        }
"""


@pytest.fixture
def twins(recorder, images, tmp_path):
    """helloworld's workflow group with its agents replaced by FirstAgent and
    SecondAgent, both in a file named `agent.py`, and a Workflow calling both;
    stopped and cleaned afterwards."""
    directory = stage(recorder, load_workflow("helloworld"), tmp_path, {})
    folder = workflow_dir(directory)
    shutil.rmtree(folder / "agents")
    for name, sub in (("FirstAgent", "first"), ("SecondAgent", "second")):
        (folder / "agents" / sub).mkdir(parents=True)
        (folder / "agents" / sub / "agent.py").write_text(AGENT.format(name=name))
    (folder / "agents" / "workflow.py").write_text(WORKFLOW)
    (folder / "config" / "workflow_config.yaml").write_text(MANIFEST)
    (folder / "config" / "policy.yaml").write_text(POLICY)
    try:
        yield directory
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
        assert stop is None or stop.code == 0, stop.output[-2000:]


def _trace_labels(recorder, workspace, request_id, wanted):
    """The labels of the request's calls, as the CanyonOS API's trace of it counts
    them, once it holds at least `wanted` calls."""
    api = Api(recorder, api_url(recorder), session_api_key(recorder))
    workflow_id = deployed_workflow_id(api, workspace)
    path = (
        f"/v1/workflow-groups/{workflow_group_id(workspace)}"
        f"/workflows/{workflow_id}/requests/{request_id}"
    )

    seen = {}

    def recorded():
        now = datetime.now(timezone.utc)
        window = urlencode(
            {
                "from": (now - timedelta(hours=1)).isoformat(),
                "to": (now + timedelta(minutes=5)).isoformat(),
            }
        )
        call = api.get(f"{path}?{window}", check=False)
        if call.code == 404:
            return None
        if call.code != 200:
            raise CallFailed(call)
        labels = Counter(block["label"] for block in call.json()["blocks"])
        seen["labels"] = dict(labels)
        return labels if sum(labels.values()) >= wanted else None

    try:
        return poll(recorded, timeout=TRACE_TIMEOUT, interval=3, what="the calls")
    except AssertionError:
        raise AssertionError(
            f"the trace never held {wanted} calls, only {seen.get('labels')}"
        ) from None


def test_agents_with_the_same_file_name_each_answer_their_own_calls(recorder, twins):
    """The deploy succeeds, each agent's own code answers the call to it, and each
    of the three agents' calls is a CanyonOS call in the request's trace."""
    folder = workflow_dir(twins)
    deploy = canyonos(
        recorder,
        ["deploy", str(folder)],
        cwd=twins,
        timeout=DEPLOY_TIMEOUT,
        check=False,
    )
    assert deploy.code == 0, deploy.output[-3000:]

    endpoint = deployed_endpoint(recorder, twins)
    request_id, result = result_of(recorder, endpoint, "ping", timeout=QUERY_TIMEOUT)
    assert result == {"first": "FirstAgent:ping", "second": "SecondAgent:ping"}, result

    expected = {
        qualified(folder, call): 1
        for call in ("Workflow.main", "FirstAgent.who", "SecondAgent.who")
    }
    labels = _trace_labels(recorder, twins, request_id, sum(expected.values()))
    assert dict(labels) == expected, dict(labels)
