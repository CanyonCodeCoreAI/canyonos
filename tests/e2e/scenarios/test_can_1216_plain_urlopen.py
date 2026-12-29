# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""An agent that uses only the standard library reaches its model over HTTPS on the
default agent Python: a plain `urllib.request.urlopen`, with no SSL context of its own,
trusts the certificate the LLM gateway's proxy answers with.

helloworld is staged with a HelloAgent that makes the call and returns what happened.
The gateway sends its OpenRouter calls to the suite's stand-in, so no key is needed."""

import json

from canyonos_shared.agent_image import DEFAULT_IMAGE_PYTHON_VERSION

from .. import fake_openrouter
from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    canyonos,
    deployed_endpoint,
    result_of,
    stop_workflow_group,
    workflow_dir,
)

QUERY_TIMEOUT = 180
AGENT = '''
import json
import sys
import urllib.request


class HelloAgent(object):
    def __init__(self):
        self.tools = [self.hello]

    def hello(self, name: str) -> str:
        """Ask the model about `name` with a plain urlopen and say how it went."""
        outcome = {"python": "%d.%d" % sys.version_info[:2]}
        request = urllib.request.Request(
            "https://openrouter.ai/api/v1/chat/completions",
            data=json.dumps(
                {
                    "model": "stand-in/any-model",
                    "messages": [{"role": "user", "content": name}],
                }
            ).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer not-a-real-key",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                reply = json.load(response)
            outcome["reply"] = reply["choices"][0]["message"]["content"]
        except Exception as error:
            outcome["error"] = repr(error)
        return json.dumps(outcome)
'''


def test_a_plain_urlopen_model_call_is_answered(recorder, staged):
    """The model's answer comes back to an agent that calls it with a plain urlopen, on
    its replica's first call and on the next."""
    workspace = staged("helloworld")
    folder = workflow_dir(workspace)
    (folder / "agents" / "hello_agent.py").write_text(AGENT)
    try:
        canyonos(
            recorder, ["deploy", folder.name], cwd=workspace, timeout=DEPLOY_TIMEOUT
        )
        endpoint = deployed_endpoint(recorder, workspace)
        for query in ("first", "second"):
            _, result = result_of(recorder, endpoint, query, timeout=QUERY_TIMEOUT)
            assert json.loads(result["greeting"]) == {
                "python": DEFAULT_IMAGE_PYTHON_VERSION,
                "reply": fake_openrouter.DEFAULT_REPLY["content"],
            }, result
    finally:
        stop_workflow_group(recorder, workspace, clean=True)
