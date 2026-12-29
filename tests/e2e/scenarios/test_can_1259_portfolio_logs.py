# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A portfolio query that succeeds leaves an INFO line from IntentAgent in the CanyonOS
API's logs, with the tickers and lookback it parsed. Both copies of the agent do so: the
port the E2E cases deploy, and the example itself. No failing query is sent."""

import json
import re
import threading
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlencode

import pytest

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    Api,
    api_url,
    canyonos,
    deployed_endpoint,
    deployed_workflow_id,
    poll,
    query_for,
    result_of,
    session_api_key,
    stage,
    stop_workflow_group,
    workflow_dir,
    workflow_group_id,
)
from ..workflows import load_check, load_workflow

LOGS_TIMEOUT = 90
# What the stand-in for OpenAI parses every request into.
OPENAI_HOLDINGS = {"TSLA": 0.6, "AMZN": 0.4}
OPENAI_LOOKBACK_DAYS = 123


class _OpenAI(BaseHTTPRequestHandler):
    """Answers every chat completion with OPENAI_HOLDINGS and OPENAI_LOOKBACK_DAYS."""

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        content = json.dumps(
            {"holdings": OPENAI_HOLDINGS, "lookback_days": OPENAI_LOOKBACK_DAYS}
        )
        payload = json.dumps(
            {
                "id": "chatcmpl-e2e",
                "object": "chat.completion",
                "created": 0,
                "model": "gpt-4o-mini",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": content},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 10,
                    "total_tokens": 20,
                },
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):
        """Skip the default line per request on stderr."""


@pytest.fixture
def openai_port():
    """The port of a running stand-in for OpenAI."""
    server = ThreadingHTTPServer(("0.0.0.0", 0), _OpenAI)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()


@contextmanager
def _deployed(recorder, workspace):
    """Deploy the staged workflow, and clean it up afterwards."""
    folder = workflow_dir(workspace)
    try:
        canyonos(
            recorder, ["deploy", folder.name], cwd=workspace, timeout=DEPLOY_TIMEOUT
        )
        yield
    finally:
        stop = stop_workflow_group(recorder, workspace, clean=True)
        assert stop is None or stop.code == 0, stop.output[-2000:]


def _assert_info_line(recorder, workspace, request_id, tickers, lookback_days):
    """Fail unless request `request_id` stores one INFO line that names every one of
    `tickers` and `lookback_days`."""
    api = Api(recorder, api_url(recorder), session_api_key(recorder))
    path = (
        f"/v1/workflow-groups/{workflow_group_id(workspace)}/workflows/"
        f"{deployed_workflow_id(api, workspace)}/monitoring/logs"
    )
    seen = []

    def info_lines():
        now = datetime.now(timezone.utc)
        window = urlencode(
            {
                "from": (now - timedelta(hours=1)).isoformat(timespec="milliseconds"),
                "to": (now + timedelta(minutes=5)).isoformat(timespec="milliseconds"),
                "limit": 500,
            }
        )
        seen[:] = api.get(f"{path}?{window}").json()["logs"]
        return [
            log
            for log in seen
            if log["trace_id"] == request_id
            and log["severity"] == "INFO"
            and all(
                re.search(rf"\b{re.escape(str(word))}\b", log["body"])
                for word in [*tickers, lookback_days]
            )
        ]

    try:
        lines = poll(
            info_lines, timeout=LOGS_TIMEOUT, what="IntentAgent's INFO line in the logs"
        )
    except AssertionError as error:
        raise AssertionError(f"{error}; the logs stored: {seen}") from None
    assert len(lines) == 1, lines


def test_a_successful_query_of_the_e2e_portfolio_logs_what_it_parsed(
    recorder, images, staged
):
    workflow = load_workflow("portfolio")
    check = load_check(workflow)
    workspace = staged("portfolio")
    with _deployed(recorder, workspace):
        query = query_for(workflow, workflow_dir(workspace))
        request_id, result = result_of(
            recorder,
            deployed_endpoint(recorder, workspace),
            query,
            timeout=workflow.timeout,
        )
        assert not list(check.problems(result, query=query, request_id=request_id))
        _assert_info_line(
            recorder,
            workspace,
            request_id,
            check.EXPECTED_TICKERS,
            result["lookback_days"],
        )


def test_a_successful_query_of_the_example_portfolio_logs_what_it_parsed(
    recorder, images, tmp_path, openai_port
):
    # The example as a user deploys it, without the E2E port, which calls Bedrock.
    workflow = replace(load_workflow("portfolio"), port=None, overlay={}, env={})
    workspace = stage(
        recorder, workflow, tmp_path, {"OPENAI_API_KEY": "not-a-real-openai-key"}
    )
    host = "127.0.0.1" if recorder.target == "venv" else "host.docker.internal"
    env_file = workflow_dir(workspace) / ".env"
    env_file.write_text(
        re.sub(
            r"http://[^,\s]+/openai\b",
            f"http://{host}:{openai_port}",
            env_file.read_text(),
        )
    )
    with _deployed(recorder, workspace):
        request_id, result = result_of(
            recorder,
            deployed_endpoint(recorder, workspace),
            "Analyze 60% Tesla and 40% Amazon over the last 123 days",
            timeout=workflow.timeout,
        )
        assert result["holdings"] == OPENAI_HOLDINGS, result
        assert result["lookback_days"] == OPENAI_LOOKBACK_DAYS, result
        _assert_info_line(
            recorder, workspace, request_id, OPENAI_HOLDINGS, OPENAI_LOOKBACK_DAYS
        )
