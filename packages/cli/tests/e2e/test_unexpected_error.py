# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""An error no command expects ends the installed command with a short message, what to
do about one this machine causes, a `canyonos feedback` command to copy and the
traceback in a file, never a traceback in the terminal. `canyonos new-app` in a
read-only folder stands in for all of them."""

from __future__ import annotations

import json
import os
import re
import shlex
import stat

import pexpect
import pytest

from .harness import CliCase

ERROR_ID = re.compile(r"Error ID ([0-9a-f]{8})\b")


@pytest.fixture
def crashing_case(cli_case: CliCase) -> CliCase:
    """A case whose own folder can't be written to, so `canyonos new-app` crashes."""
    cli_case.cwd.chmod(0o500)
    return cli_case


def _command_to_copy(output: str) -> str:
    [command] = [
        line for line in output.splitlines() if line.startswith("canyonos feedback ")
    ]
    return command


def test_a_crash_shows_a_message_and_a_command_that_reports_it(crashing_case: CliCase):
    result = crashing_case.run_cli(["new-app"])

    assert result.returncode == 1, result.stderr
    assert "Traceback" not in result.stdout + result.stderr, result.stderr
    assert "canyonos new-app hit an unexpected error" in result.stderr, result.stderr
    assert "PermissionError: [Errno 13]" in result.stderr, result.stderr
    [error_id] = ERROR_ID.findall(result.stderr)

    saved = crashing_case.home / ".canyonos" / "errors" / f"{error_id}.log"
    assert str(saved) in result.stderr, result.stderr
    assert "Traceback (most recent call last)" in saved.read_text()
    assert stat.S_IMODE(saved.parent.stat().st_mode) == 0o700

    program, subcommand, message = shlex.split(_command_to_copy(result.stderr))
    assert (program, subcommand) == ("canyonos", "feedback")
    assert error_id in message and "canyonos new-app" in message, message
    assert re.search(r"PermissionError at canyonos\.new_app:\d+", message), message
    assert str(crashing_case.root) not in message, message


def test_a_folder_the_user_cannot_write_to_is_named_with_what_to_do(
    crashing_case: CliCase,
):
    result = crashing_case.run_cli(["new-app"])

    assert (
        f"What to do: your user can't write to {crashing_case.cwd}. Give it access to "
        "that folder, or run the command in another one." in result.stderr
    ), result.stderr
    assert "If that doesn't fix it, report it" in result.stderr, result.stderr


def test_a_file_the_user_cannot_open_is_named_with_what_to_do(cli_case: CliCase):
    records = cli_case.home / ".canyonos" / "workflows"
    records.mkdir(parents=True)
    records.chmod(0)

    result = cli_case.run_cli(["list"])

    records.chmod(0o700)
    assert result.returncode == 1, result.stdout
    assert (
        f"What to do: give your user access to {records}, then run the command again."
        in result.stderr
    ), result.stderr


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="Linux only")
@pytest.mark.parametrize("command", ["list", "list --json", "query --json"])
def test_a_full_disk_says_once_to_free_up_space(cli_case: CliCase, command: str):
    result = cli_case.run(["sh", "-c", f"'{cli_case.cli}' {command} > /dev/full"])

    assert result.returncode == 1, result.stderr
    assert "Traceback" not in result.stderr, result.stderr
    assert result.stderr.count("What to do: free up space on the disk") == 1, (
        result.stderr
    )
    assert result.stderr.splitlines()[-1] == _command_to_copy(result.stderr)


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="Linux only")
def test_a_failure_whose_json_cannot_be_written_is_still_shown(cli_case: CliCase):
    result = cli_case.run(
        ["sh", "-c", f"'{cli_case.cli}' stop nope --json > /dev/full"]
    )

    assert result.returncode == 1, result.stderr
    assert "No workflow group is named `nope`" in result.stderr, result.stderr
    assert "What to do: free up space on the disk" in result.stderr, result.stderr


def test_a_deleted_folder_says_to_go_to_another(cli_case: CliCase):
    result = cli_case.run(
        [
            "sh",
            "-c",
            f"mkdir gone && cd gone && rmdir ../gone && '{cli_case.cli}' status",
        ]
    )

    assert result.returncode == 1, result.stdout
    assert (
        "What to do: the folder this command runs in no longer exists. Go to another "
        "one, then run it again." in result.stderr
    ), result.stderr


def test_a_crash_with_json_prints_one_object(crashing_case: CliCase):
    result = crashing_case.run_cli(["new-app", "--json"])

    assert result.returncode == 1, result.stderr
    assert "Traceback" not in result.stderr, result.stderr
    report = json.loads(result.stdout)
    assert (report["ok"], report["code"]) == (False, "unexpected_error"), report
    assert "PermissionError" in report["errors"][0], report
    assert report["error_id"] in shlex.split(report["feedback_command"])[2], report
    saved = crashing_case.home / ".canyonos" / "errors" / f"{report['error_id']}.log"
    assert saved.is_file(), report


def test_a_crash_in_a_narrow_terminal_keeps_the_command_on_one_line(
    crashing_case: CliCase,
):
    terminal = crashing_case.spawn_cli(["new-app"], env={"COLUMNS": "40"})
    terminal.child.expect(pexpect.EOF)

    shown = re.sub(r"\x1b\[[0-9;]*m", "", terminal.child.before)
    [error_id] = ERROR_ID.findall(shown)
    assert _command_to_copy(shown).endswith(f"error ID {error_id}'"), shown


def test_a_crash_that_cannot_be_saved_shows_its_traceback(crashing_case: CliCase):
    (crashing_case.home / ".canyonos").write_text("not a folder")

    result = crashing_case.run_cli(["new-app", "--json"])

    assert result.returncode == 1, result.stderr
    assert "Traceback (most recent call last)" in result.stderr, result.stderr
    assert json.loads(result.stdout)["code"] == "unexpected_error", result.stdout


def test_only_the_newest_saved_errors_are_kept(crashing_case: CliCase):
    errors = crashing_case.home / ".canyonos" / "errors"
    errors.mkdir(parents=True)
    for number in range(25):
        (errors / f"{number:08x}.log").write_text("an older error")

    result = crashing_case.run_cli(["new-app"])

    [error_id] = ERROR_ID.findall(result.stderr)
    kept = {path.stem for path in errors.glob("*.log")}
    assert len(kept) == 20 and error_id in kept, kept


def test_a_reader_that_stops_reading_is_no_crash(cli_case: CliCase):
    result = cli_case.run(["sh", "-c", f"'{cli_case.cli}' list --json | true"])

    assert result.stderr == ""
    assert not (cli_case.home / ".canyonos" / "errors").exists()
