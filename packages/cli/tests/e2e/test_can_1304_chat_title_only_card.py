# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos chat` shows a dict in a list that has only a title as that title alone, and
shows `{}` only where the workflow's answer has an empty dict."""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from .harness import CliCase

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _shown_answer(cli_case: CliCase, answer: object) -> list[str]:
    """Return the words `chat` shows for a workflow's `answer`, after its ●."""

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
        child.expect_exact("tab next box")
        child.send("hello\r")
        child.expect_exact("request r-1")
    finally:
        api.shutdown()
        api.server_close()

    shown = ANSI.sub("", child.before)
    assert "●" in shown, shown
    return re.findall(r"[\w{}]+", shown.rpartition("●")[2])


@pytest.mark.parametrize(
    ("answer", "words"),
    [
        ([{"name": "first"}, {"name": "second"}], ["first", "second"]),
        ([{"title": "first"}, {"title": "second"}], ["first", "second"]),
        ({"items": [{"name": "first"}, {"name": "second"}]}, ["first", "second"]),
    ],
    ids=["names", "titles", "list-in-a-dict"],
)
def test_a_card_with_only_a_title_shows_only_the_title(
    cli_case: CliCase, answer: object, words: list[str]
):
    shown = _shown_answer(cli_case, answer)

    assert "{}" not in shown, shown
    assert [word for word in shown if word in words] == words, shown


def test_an_empty_dict_in_the_answer_still_shows_beside_title_only_cards(
    cli_case: CliCase,
):
    answer = [{"name": "first"}, {}, {"name": "second", "extra": {}}]

    shown = _shown_answer(cli_case, answer)

    assert shown == ["first", "{}", "second", "extra", "{}"], shown
