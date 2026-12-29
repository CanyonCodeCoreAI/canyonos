# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos chat` on a terminal through the installed command: its `/switch` menu
deletes the workflow under the cursor or picks one, and `chat` remembers what is left
for next time; and what it shows of a workflow's answer."""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pexpect
import pytest

from .harness import CliCase

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
BOXES = "tab next box"
SWITCH_MENU = "Switch to"
WORKFLOWS = [
    {"url": f"http://127.0.0.1:9/v1/workflows/{name}", "arguments": {"input": "str"}}
    for name in ("first", "second", "third")
]
# Longer than the 80 columns of the terminal a case runs in.
LONG_URL = f"https://example.com/{'a' * 80}/END"


def _opened(workflow: dict) -> str:
    """What `chat` shows of the workflow its boxes call."""
    return f"endpoint  {workflow['url']}"


def test_switch_deletes_the_workflow_under_the_cursor_and_picks_another(
    cli_case: CliCase,
):
    first, second, third = WORKFLOWS
    remembered = cli_case.home / ".canyonos" / "chat.json"
    remembered.parent.mkdir(parents=True, exist_ok=True)
    remembered.write_text(json.dumps(WORKFLOWS), encoding="utf-8")
    terminal = cli_case.spawn_cli(["chat"], timeout=30)
    child = terminal.child

    child.expect_exact(_opened(first))
    child.expect_exact(BOXES)
    child.send("/switch\r")
    # The cursor starts on the workflow in use, the first.
    child.expect_exact(SWITCH_MENU)
    child.send("d")
    child.expect_exact(_opened(second))
    child.expect_exact(BOXES)
    child.send("/switch\r")
    child.expect_exact(SWITCH_MENU)
    child.send("2")
    child.expect_exact(_opened(third))
    child.expect_exact(BOXES)
    child.send("/quit\r")
    child.expect(pexpect.EOF)
    shown = " ".join(ANSI.sub("", child.before).split())
    child.close()

    assert child.exitstatus == 0, shown
    # The deleted workflow is gone; the picked one is remembered first.
    assert json.loads(remembered.read_text(encoding="utf-8")) == [third, second]


def _shown_answer(cli_case: CliCase, answer: dict | list | str) -> str:
    """What `chat` shows, once a message is sent, of a workflow that answers
    `answer`."""

    class Api(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self._send({"request_id": "r-1"})

        def do_GET(self):
            self._send({"status": "done", "result": answer})

        def _send(self, payload):
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    api = ThreadingHTTPServer(("127.0.0.1", 0), Api)
    url = f"http://127.0.0.1:{api.server_port}/7e2a9c41-5b3d-4f6e-8a1c-2d4e6f8a0b1c"
    remembered = cli_case.home / ".canyonos" / "chat.json"
    remembered.parent.mkdir(parents=True, exist_ok=True)
    remembered.write_text(json.dumps([{"url": url, "arguments": {"input": "str"}}]))
    child = cli_case.spawn_cli(["chat"], timeout=30).child
    threading.Thread(target=api.serve_forever, daemon=True).start()
    try:
        child.expect_exact(BOXES)
        child.send("hello\r")
        child.expect_exact("request r-1")
    finally:
        api.shutdown()

    return ANSI.sub("", child.before)


@pytest.mark.parametrize(
    "answer",
    [
        {"url": LONG_URL},
        f"| name | url |\n| --- | --- |\n| report | {LONG_URL} |",
    ],
    ids=["dict", "markdown-table"],
)
def test_an_answer_shows_all_of_a_url_longer_than_the_terminal(
    cli_case: CliCase, answer: dict | str
):
    shown = _shown_answer(cli_case, answer)

    assert LONG_URL in "".join(shown.split()), shown


def test_an_answer_shows_a_card_with_only_a_name_without_braces(cli_case: CliCase):
    shown = _shown_answer(cli_case, [{"name": "first"}, {"name": "second"}])

    assert "first" in shown and "second" in shown, shown
    assert "{}" not in shown, shown


def test_an_answer_shows_an_empty_dict_in_a_list_as_braces(cli_case: CliCase):
    shown = _shown_answer(cli_case, [{"name": "first"}, {}])

    assert "first" in shown, shown
    assert shown.count("{}") == 1, shown
