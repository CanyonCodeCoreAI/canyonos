# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Change in `canyonos config`, on a terminal through the installed command: its menus
delete a value, go into a section and quit from there, and `workflow_group.yaml`
keeps what was saved."""

from __future__ import annotations

import re

import pexpect
import yaml

from .harness import CliCase

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
ACTION_MENU = "What do you want to do?"
FIELD_MENU = "Select a field (d to delete)"
CHANGE = "2"
YES = "1"
CONFIG = {
    "retired": True,
    "workflow_group_id": "5c1d2e3f-4a5b-4c6d-8e7f-9a0b1c2d3e4f",
    "otel": {"destinations": [{"name": "collector"}]},
}


def test_change_deletes_a_value_and_quits_from_a_section(cli_case: CliCase):
    config_path = cli_case.cwd / "workflow_group.yaml"
    config_path.write_text(yaml.safe_dump(CONFIG, sort_keys=False), encoding="utf-8")
    terminal = cli_case.spawn_cli(["config"], timeout=30)
    child = terminal.child

    child.expect_exact(ACTION_MENU)
    child.send(CHANGE)
    # The cursor starts on the first value, `retired`.
    child.expect_exact(FIELD_MENU)
    child.send("d")
    child.expect_exact("Delete 'retired'")
    child.send(YES)
    # Saved; back at the top: workflow_group_id, otel, Back.
    child.expect_exact(FIELD_MENU)
    child.send("2")
    # In `otel`: q leaves every level, not just this one.
    child.expect_exact("config \u203a otel")
    child.expect_exact(FIELD_MENU)
    child.send("q")
    child.expect(pexpect.EOF)
    shown = " ".join(ANSI.sub("", child.before).split())
    child.close()

    assert child.exitstatus == 0, shown
    assert "Saved 1 change(s)" in shown, shown
    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert saved == {key: CONFIG[key] for key in ("workflow_group_id", "otel")}, saved
