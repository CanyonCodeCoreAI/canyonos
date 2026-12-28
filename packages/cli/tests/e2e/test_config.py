# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos config` through the installed command: its menus on a terminal show every
value whole, delete a value, go into a section and quit from there; `get`, `set` and
`unset` read and change one value without a terminal; and `workflow_group.yaml` keeps
what was saved."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pexpect
import pytest
import yaml

from .harness import CliCase

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
ACTION_MENU = "What do you want to do?"
FIELD_MENU = "Select a field (d to delete)"
VIEW = "1"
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


def test_view_shows_all_of_values_longer_than_the_terminal(cli_case: CliCase):
    endpoint = f"https://collector.example.com/{'a' * 80}/END"
    key_path = f"/home/{'b' * 80}/END"
    config = {
        "ssh_private_key_path": key_path,
        "otel": {"destinations": [{"name": "collector", "endpoint": endpoint}]},
    }
    (cli_case.cwd / "workflow_group.yaml").write_text(yaml.safe_dump(config))
    child = cli_case.spawn_cli(["config"], timeout=30).child

    child.expect_exact(ACTION_MENU)
    child.send(VIEW)
    child.expect(pexpect.EOF)
    shown = ANSI.sub("", child.before)

    rows = [line.split("│")[1:-1] for line in shown.splitlines() if line[:1] == "│"]
    destinations = [row for row in rows if len(row) == 5]
    settings = [row for row in rows if len(row) == 2]
    assert "".join(row[2].strip() for row in destinations) == endpoint, shown
    assert "".join(row[1].strip() for row in settings) == key_path, shown


@pytest.mark.parametrize("choice", [VIEW, CHANGE], ids=["view", "change"])
def test_the_menus_name_a_config_that_is_not_utf_8(cli_case: CliCase, choice: str):
    (cli_case.cwd / "workflow_group.yaml").write_bytes(b"name: caf\xe9\n")
    child = cli_case.spawn_cli(["config"], timeout=30).child

    child.expect_exact(ACTION_MENU)
    child.send(choice)
    child.expect(pexpect.EOF)
    shown = " ".join(ANSI.sub("", child.before).split())
    child.close()

    assert child.exitstatus == 1, shown
    assert "workflow_group.yaml is not UTF-8 text" in shown, shown
    assert "Traceback" not in shown, shown


SECRET = "Bearer s3cret"
COMMENTED = f"""\
# Which group this is.
workflow_group_id: 5c1d2e3f-4a5b-4c6d-8e7f-9a0b1c2d3e4f
https: false # Off until the domain is ready.
otel:
  destinations:
    - name: collector
      endpoint: http://collector:4318
      headers:
        Authorization: {SECRET}
"""


@pytest.fixture
def config_path(cli_case: CliCase) -> Path:
    """The case's `workflow_group.yaml`, holding COMMENTED."""
    path = cli_case.cwd / "workflow_group.yaml"
    path.write_text(COMMENTED, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "key, text, value",
    [
        ("https", "false", False),
        (
            "otel.destinations.0.endpoint",
            "http://collector:4318",
            "http://collector:4318",
        ),
    ],
)
def test_get_prints_one_value(cli_case: CliCase, config_path, key, text, value):
    shown = cli_case.run_cli(["config", "get", key])
    assert (shown.returncode, shown.stdout) == (0, f"{text}\n"), shown.stderr

    # --json works before the action too.
    for args in (["config", "get", key, "--json"], ["config", "--json", "get", key]):
        result = json.loads(cli_case.run_cli(args).stdout)
        assert result == {"ok": True, "code": None, "errors": [], "value": value}


@pytest.mark.parametrize(
    "key", [[], ["otel"], ["otel.destinations.0.headers.Authorization"]]
)
def test_get_hides_header_values(cli_case: CliCase, config_path, key):
    for flags in ([], ["--json"]):
        shown = cli_case.run_cli(["config", "get", *key, *flags])
        assert shown.returncode == 0, shown.stderr
        assert "<hidden>" in shown.stdout, shown.stdout
        assert "s3cret" not in shown.stdout + shown.stderr


def test_set_saves_typed_values_and_keeps_comments(cli_case: CliCase, config_path):
    result = cli_case.run_cli(["config", "set", "https", "true"])
    assert result.returncode == 0, result.stderr
    assert "canyonos sync" in result.stdout, result.stdout
    # The comment stays in its column.
    changed = COMMENTED.replace("https: false", "https: true ")
    assert config_path.read_text(encoding="utf-8") == changed

    # A new key in a section that is there.
    key = "otel.destinations.0.timeout"
    result = cli_case.run_cli(["config", "set", key, "3", "--json"])
    assert json.loads(result.stdout) == {
        "ok": True,
        "code": None,
        "errors": [],
        "key": key,
        "value": 3,
    }
    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert saved["otel"]["destinations"][0]["timeout"] == 3, saved


def test_set_a_date_prints_it_in_json(cli_case: CliCase, config_path):
    result = cli_case.run_cli(["config", "set", "retired", "2026-12-22", "--json"])

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["value"] == "2026-12-22", result.stdout


def test_unset_removes_one_value(cli_case: CliCase, config_path):
    result = cli_case.run_cli(["config", "unset", "otel.destinations.0", "--json"])

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["key"] == "otel.destinations.0"
    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert saved["otel"] == {"destinations": []}, saved
    assert saved["https"] is False, saved


@pytest.mark.parametrize(
    "args, code, next_step",
    [
        (["get", "nope"], "not_found", "canyonos config get"),
        (["get", "otel.destinations.7"], "not_found", "canyonos config get"),
        (["unset", "nope"], "not_found", "canyonos config get"),
        (["set", "nope.deeper", "1"], "not_found", "canyonos config get"),
        (["set", "https", "[a"], "invalid_input", "Quote text"),
        ([], "needs_terminal", "canyonos config set KEY VALUE"),
    ],
)
def test_failures_name_the_next_step(
    cli_case: CliCase, config_path, args, code, next_step
):
    shown = cli_case.run_cli(["config", *args])
    assert shown.returncode == 1, shown.stdout
    assert next_step in shown.stderr, shown.stderr

    result = json.loads(cli_case.run_cli(["config", *args, "--json"]).stdout)
    assert (result["ok"], result["code"]) == (False, code), result
    assert config_path.read_text(encoding="utf-8") == COMMENTED
