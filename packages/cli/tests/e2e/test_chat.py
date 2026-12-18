# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`/switch` in `canyonos chat`, on a terminal through the installed command: its menu
deletes the workflow under the cursor or picks one, and `chat` remembers what is left
for next time."""

from __future__ import annotations

import json
import re

import pexpect

from .harness import CliCase

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
BOXES = "tab next box"
SWITCH_MENU = "Switch to"
WORKFLOWS = [
    {"url": f"http://127.0.0.1:9/v1/workflows/{name}", "arguments": {"input": "str"}}
    for name in ("first", "second", "third")
]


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
