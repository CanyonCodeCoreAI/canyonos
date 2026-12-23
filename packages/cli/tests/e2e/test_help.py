# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos -h` through the installed command, piped as a coding agent reads it."""

from __future__ import annotations

import json

from utils.help_screen import DESCRIPTIONS, EXAMPLES

from .harness import CliCase


def test_piped_help_lists_every_command_whole(cli_case: CliCase):
    result = cli_case.run_cli(["-h"])

    assert result.returncode == 0, result.stderr
    assert "validate" in DESCRIPTIONS, DESCRIPTIONS
    lines = result.stdout.splitlines()
    cut = [
        name
        for name, description in DESCRIPTIONS.items()
        if not any(f" {name} " in line and description in line for line in lines)
    ]
    assert not cut, result.stdout


def test_command_help_prints_each_example_whole_on_its_own_line(cli_case: CliCase):
    for command in ("deploy", "stop", "query"):
        result = cli_case.run_cli([command, "--help"])

        assert result.returncode == 0, result.stderr
        shown = result.stdout.partition("Examples:\n")[2].splitlines()
        assert shown == [f"  {example}" for example in EXAMPLES[command]], result.stdout


def test_a_mistyped_flag_says_where_to_look(cli_case: CliCase):
    text = cli_case.run_cli(["stop", "--al-groups"])
    as_json = cli_case.run_cli(["stop", "--al-groups", "--json"])
    unknown = cli_case.run_cli(["stopp", "--json"])

    assert (text.returncode, as_json.returncode, unknown.returncode) == (2, 2, 2)
    assert text.stdout == "" and "See `canyonos stop --help`." in text.stderr
    printed = json.loads(as_json.stdout)
    assert printed["ok"] is False and printed["code"] == "invalid_input"
    assert "--al-groups" in printed["errors"][0]
    assert "See `canyonos stop --help`." in printed["errors"][0]
    assert "See `canyonos --help`." in json.loads(unknown.stdout)["errors"][0]


def test_a_shortened_flag_is_refused(cli_case: CliCase):
    """`list --no-stat` stands in for `stop --al`, which must never mean `--all`."""
    result = cli_case.run_cli(["list", "--no-stat", "--json"])

    assert result.returncode == 2, result.stdout + result.stderr
    assert "--no-stat" in json.loads(result.stdout)["errors"][0]


def test_contact_and_feedback_json_ask_nothing(cli_case: CliCase):
    usage = cli_case.run_cli(["usage", "off", "--json"])
    feedback = cli_case.run_cli(
        ["feedback", "hello", "--json"],
        env={"CANYONOS_USAGE_URL": "http://127.0.0.1:9"},
    )

    assert json.loads(usage.stdout)["usage_reporting"] is False, usage.stderr
    assert feedback.returncode == 1, feedback.stderr
    assert json.loads(feedback.stdout)["code"] == "needs_terminal", feedback.stdout
