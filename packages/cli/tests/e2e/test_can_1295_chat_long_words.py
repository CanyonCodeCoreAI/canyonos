# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos chat` shows the whole of a URL, ID or path longer than the terminal is
wide, wherever it stands in a workflow's answer."""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pexpect
import pytest

from .harness import CliCase

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
BOXES = "tab next box"
WORKFLOW_ID = "0b1f6a52-3c0e-4d1c-9a51-6f3a2f0c1295"
REQUEST_ID = "request-1295"
COLUMNS = 60
URL = "https://example.com/" + "".join(f"part{n:02d}/" for n in range(20)) + "END"
LONG_KEY = "".join(f"key{n:02d}_" for n in range(20)) + "END"


def _workflow_server(result: Any) -> ThreadingHTTPServer:
    """A bound, not yet serving, stand-in for the CanyonOS API whose one workflow
    answers every request with `result`."""

    class Handler(BaseHTTPRequestHandler):
        def _send(self, body: dict) -> None:
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            self._send({"request_id": REQUEST_ID})

        def do_GET(self) -> None:
            self._send({"status": "done", "result": result})

        def log_message(self, *_args: Any) -> None:
            pass

    return ThreadingHTTPServer(("127.0.0.1", 0), Handler)


def _answer_shown(case: CliCase, result: Any) -> str:
    """Ask a workflow that answers `result` in `canyonos chat`, on a terminal of
    COLUMNS columns, and return what it shows of the answer."""
    with _workflow_server(result) as server:
        url = f"http://127.0.0.1:{server.server_port}/{WORKFLOW_ID}"
        remembered = case.home / ".canyonos" / "chat.json"
        remembered.parent.mkdir(parents=True, exist_ok=True)
        remembered.write_text(
            json.dumps([{"url": url, "arguments": {"input": "str"}}]),
            encoding="utf-8",
        )
        child = case.spawn_cli(["chat"], timeout=30).child
        child.setwinsize(40, COLUMNS)
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        try:
            child.expect_exact(BOXES)
            child.send("hi\r")
            child.expect_exact("●")
            child.expect_exact(f"request {REQUEST_ID}")
            shown = ANSI.sub("", child.before)
            child.expect_exact(BOXES)
            child.send("/quit\r")
            child.expect(pexpect.EOF)
        finally:
            server.shutdown()
            serving.join()
    child.close()
    assert child.exitstatus == 0, shown
    return shown


@pytest.mark.parametrize(
    "result",
    [
        pytest.param({"url": URL}, id="value"),
        pytest.param({"links": ["short", URL]}, id="list-item"),
        pytest.param([{"title": "Report", "url": URL}], id="record"),
        pytest.param(f"The report is at {URL}", id="text"),
    ],
)
def test_chat_shows_all_of_a_url_longer_than_the_terminal(
    cli_case: CliCase, result: Any
):
    shown = _answer_shown(cli_case, result)

    assert URL in "".join(shown.split()), shown
    assert max(map(len, shown.splitlines())) <= COLUMNS, shown


def test_chat_shows_all_of_a_key_longer_than_the_terminal(cli_case: CliCase):
    shown = _answer_shown(cli_case, {LONG_KEY: "@"})

    # The value stands beside one of the lines the key takes.
    assert LONG_KEY in "".join(shown.replace("@", "").split()), shown
