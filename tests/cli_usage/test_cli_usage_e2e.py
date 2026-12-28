# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
End-to-end tests of CLI usage reporting and feedback: the installed `canyonos` command
runs as a real process with its home in a temporary folder, records events in its
outbox, and its background sender delivers them to the real usage API, read back from
the moto server standing in for Firehose and S3. `canyonos feedback` sends to the same API
right away.
Run with `bun run cli:usage:test:cli-e2e`; it needs Docker and Bun.
"""

import fcntl
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pexpect
import pytest

from cli_usage_stack import free_port, wait_until

pytestmark = pytest.mark.skipif(
    os.environ.get("CANYONOS_CLI_USAGE_E2E") != "1",
    reason="needs Docker and Bun; run with `bun run cli:usage:test:cli-e2e`",
)

# A built binary can stand in for the checkout's CLI, such as the release build.
CANYONOS = Path(
    os.environ.get("CANYONOS_CLI_USAGE_E2E_BINARY")
    or Path(sys.executable).with_name("canyonos")
)
CONTRACT_KEYS = {
    "event_id",
    "installation_id",
    "command",
    "succeeded",
    "occurred_at",
    "cli_version",
}
STORED_KEYS = CONTRACT_KEYS | {"received_at"}
FEEDBACK_KEYS = {"feedback_id", "message", "cli_version", "os", "arch", "received_at"}
NOTICE = "No sensitive information is sent."
DOCS_URL = (
    "https://github.com/CanyonCodeCoreAI/canyonos/blob/main/docs/guides/CLI.md"
    "#usage-reporting"
)
NOT_REPORTED = [
    ["-v"],
    ["-h"],
    ["usage"],
    ["status", "--help"],
    ["validate", "--help"],
    ["no-such-command"],
]


class Cli:
    """The `canyonos` command of this checkout, run with its own temporary home."""

    def __init__(self, home, usage_url):
        self.home = home
        self.usage_url = usage_url
        self.usage = home / ".canyonos" / "usage"
        self.outbox = self.usage / "outbox"
        self.lock = self.usage / "delivery.lock"

    def environment(self, usage_url=None, extra_env=None):
        environment = {
            key: value
            for key, value in os.environ.items()
            if key != "CANYONOS_USAGE_URL"
        }
        environment.update({"HOME": str(self.home), **(extra_env or {})})
        url = self.usage_url if usage_url is None else usage_url
        environment["CANYONOS_USAGE_URL"] = url or ""
        return environment

    def run(self, *argv, usage_url=None, cwd=None, extra_env=None):
        return subprocess.run(
            [str(CANYONOS), *argv],
            cwd=cwd or self.home,
            env=self.environment(usage_url, extra_env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def answer(self, *argv, keys):
        """Run the CLI at a terminal, press `keys` at its first menu and return how it
        exited."""
        child = pexpect.spawn(
            str(CANYONOS),
            list(argv),
            cwd=str(self.home),
            env=self.environment(),
            encoding="utf-8",
            timeout=60,
        )
        child.expect("Yes, send it")
        child.send(keys)
        child.expect(pexpect.EOF)
        child.close()
        return child.exitstatus, child.before

    def run_and_settle(self, *argv, **options):
        """Run the CLI and wait until the background sender it starts has finished."""
        self.lock.unlink(missing_ok=True)
        result = self.run(*argv, **options)
        assert wait_until(self._sender_finished), "the usage sender never finished"
        return result

    def _sender_finished(self):
        try:
            with open(self.lock, "rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def settings(self):
        return json.loads((self.usage / "settings.json").read_text())

    def pending(self):
        if not self.outbox.is_dir():
            return []
        return sorted(self.outbox.glob("*.json"))

    def pending_events(self):
        return [json.loads(path.read_text()) for path in self.pending()]


def new_app(cli, **options):
    """`canyonos new-app` in a fresh empty folder: a command that succeeds without
    Docker."""
    folder = cli.home / f"app-{len(list(cli.home.glob('app-*')))}"
    folder.mkdir()
    return cli.run("new-app", cwd=folder, **options)


def failing_validate(cli, **options):
    """`canyonos validate` on a folder that doesn't exist: a command that fails without
    Docker."""
    return cli.run("validate", str(cli.home / "missing.canyon"), **options)


def stored(stack, installation_id, count):
    """Wait until the store holds `count` events of this installation and return them."""

    def enough():
        items = stack.store.events_where("installation_id", installation_id)
        return items if len(items) >= count else None

    items = wait_until(enough)
    assert items is not None, f"expected {count} stored events"
    return items


@pytest.fixture
def cli(tmp_path, usage_stack):
    home = tmp_path / "home"
    home.mkdir()
    return Cli(home, usage_stack.url)


@pytest.fixture
def closed_url():
    return f"http://127.0.0.1:{free_port()}"


def opt_in(cli):
    result = cli.run("usage", "on")
    assert result.returncode == 0, result.stderr
    return cli.settings()["installation_id"]


def test_reporting_is_on_by_default_and_announced_once_before_the_first_event(
    cli, usage_stack
):
    for argv in NOT_REPORTED:
        assert NOTICE not in cli.run(*argv).stderr
    assert "on by default" in cli.run("usage").stdout
    assert not cli.usage.exists()

    first = cli.run("validate", "--json", str(cli.home / "missing.canyon"))
    second = new_app(cli)

    assert first.returncode != 0
    json.loads(first.stdout)
    for detail in (
        NOTICE,
        "`validate` run that just finished",
        "command name, whether it succeeded, when it ran, the CLI version",
        "random installation id",
        "Never sent:",
        DOCS_URL,
        "canyonos usage off",
    ):
        assert detail in first.stderr
    assert second.returncode == 0
    assert NOTICE not in second.stderr

    installation_id = cli.settings()["installation_id"]
    items = stored(usage_stack, installation_id, 2)
    outcomes = sorted((item["command"], item["succeeded"]) for item in items)
    assert outcomes == [("new-app", True), ("validate", False)]


def test_turning_it_off_right_after_the_notice_sends_nothing(cli, usage_stack):
    cli.lock.unlink(missing_ok=True)
    first = new_app(cli)
    assert NOTICE in first.stderr
    [held] = cli.pending_events()
    assert not wait_until(cli.lock.exists, timeout=3), "the notice run started a sender"

    for argv in (["usage"], ["usage", "-h"], ["usage", "of"], ["-v"]):
        cli.run(*argv)
        assert not wait_until(cli.lock.exists, timeout=3), f"{argv} started a sender"
    assert cli.run("usage", "off").returncode == 0

    assert not wait_until(cli.lock.exists, timeout=3), "turning it off started a sender"
    assert cli.pending() == []
    assert cli.settings() == {"usage_reporting": False, "installation_id": None}
    assert usage_stack.store.events_where("event_id", held["event_id"]) == []


def test_two_first_runs_at_once_share_one_notice_and_hold_both_events(cli):
    cli.lock.unlink(missing_ok=True)
    runs = [
        subprocess.Popen(
            [str(CANYONOS), "validate", str(cli.home / f"missing-{n}")],
            cwd=cli.home,
            env=cli.environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        for n in range(2)
    ]
    errors = [run.communicate(timeout=120)[1] for run in runs]

    assert sum(NOTICE in error for error in errors) == 1
    assert not wait_until(cli.lock.exists, timeout=3), "a first run started a sender"
    events = cli.pending_events()
    assert len(events) == 2
    assert {event["installation_id"] for event in events} == {
        cli.settings()["installation_id"]
    }


def test_turning_it_off_first_records_nothing_and_shows_no_notice(cli):
    assert cli.run("usage", "off").returncode == 0
    new_app(cli)
    result = failing_validate(cli)

    assert NOTICE not in result.stderr
    assert cli.settings() == {"usage_reporting": False, "installation_id": None}
    assert cli.pending() == []


def test_opting_in_keeps_one_installation_id(cli, usage_stack):
    installation_id = opt_in(cli)
    assert opt_in(cli) == installation_id

    new_app(cli)
    failing_validate(cli)

    items = stored(usage_stack, installation_id, 2)
    assert {item["installation_id"] for item in items} == {installation_id}
    assert cli.settings()["installation_id"] == installation_id


def test_changing_the_preference_purges_and_starts_a_new_id(
    cli, usage_stack, closed_url
):
    first_id = opt_in(cli)
    new_app(cli, usage_url=closed_url)
    assert len(cli.pending()) == 1

    assert cli.run("usage", "off").returncode == 0
    assert cli.pending() == []
    assert cli.settings() == {"usage_reporting": False, "installation_id": None}

    second_id = opt_in(cli)
    new_app(cli)

    assert second_id != first_id
    assert len(stored(usage_stack, second_id, 1)) == 1
    assert usage_stack.store.events_where("installation_id", first_id) == []


@pytest.mark.parametrize("usage_url", ["off", ""])
def test_without_a_usage_api_no_event_is_recorded(cli, usage_url):
    before_settings = failing_validate(cli, usage_url=usage_url)
    assert NOTICE not in before_settings.stderr
    assert not cli.usage.exists()

    opt_in(cli)
    assert new_app(cli, usage_url=usage_url).returncode == 0
    assert failing_validate(cli, usage_url=usage_url).returncode != 0

    assert cli.pending() == []


def test_only_commands_that_act_on_an_app_are_reported(cli, usage_stack):
    installation_id = opt_in(cli)
    for argv in NOT_REPORTED:
        cli.run(*argv)
    assert cli.pending() == []

    assert new_app(cli).returncode == 0
    assert failing_validate(cli).returncode != 0

    items = stored(usage_stack, installation_id, 2)
    outcomes = sorted((item["command"], item["succeeded"]) for item in items)
    assert outcomes == [("new-app", True), ("validate", False)]
    assert wait_until(lambda: cli.pending() == [])
    assert len(usage_stack.store.events_where("installation_id", installation_id)) == 2


def test_an_unreachable_api_changes_nothing_and_keeps_the_events(
    cli, usage_stack, closed_url
):
    without_reporting = failing_validate(cli, usage_url="")
    installation_id = opt_in(cli)

    unreachable = cli.run_and_settle(
        "validate", str(cli.home / "missing.canyon"), usage_url=closed_url
    )

    assert (unreachable.returncode, unreachable.stdout, unreachable.stderr) == (
        without_reporting.returncode,
        without_reporting.stdout,
        without_reporting.stderr,
    )
    [queued] = cli.pending_events()
    assert queued["command"] == "validate"

    failing_validate(cli)

    items = stored(usage_stack, installation_id, 2)
    assert queued["event_id"] in {item["event_id"] for item in items}
    assert wait_until(lambda: cli.pending() == [])


def test_events_wait_while_the_api_cannot_store_them(cli, usage_stack, closed_url):
    installation_id = opt_in(cli)
    for _ in range(2):
        cli.run_and_settle(
            "validate", str(cli.home / "missing.canyon"), usage_url=closed_url
        )
    usage_stack.stop_store()
    try:
        cli.run_and_settle("validate", str(cli.home / "missing.canyon"))
        queued = {event["event_id"] for event in cli.pending_events()}
        assert len(queued) == 3
    finally:
        usage_stack.start_store()

    failing_validate(cli)

    items = stored(usage_stack, installation_id, 4)
    assert queued < {item["event_id"] for item in items}
    assert wait_until(lambda: cli.pending() == [])


def test_a_resent_event_is_stored_again_under_the_same_id(cli, usage_stack, closed_url):
    installation_id = opt_in(cli)
    cli.run_and_settle(
        "validate", str(cli.home / "missing.canyon"), usage_url=closed_url
    )
    [path] = cli.pending()
    contents = path.read_bytes()
    resent_id = json.loads(contents)["event_id"]

    failing_validate(cli)
    stored(usage_stack, installation_id, 2)
    assert wait_until(lambda: cli.pending() == [])

    path.write_bytes(contents)
    cli.run_and_settle("validate", str(cli.home / "missing.canyon"))

    assert cli.pending() == []
    items = stored(usage_stack, installation_id, 4)
    event_ids = [item["event_id"] for item in items]
    assert event_ids.count(resent_id) == 2
    assert len(set(event_ids)) == 3


def test_only_the_contract_fields_are_stored(cli, usage_stack):
    installation_id = opt_in(cli)
    secret_dir = cli.home / "acme-secret-project" / "sk-live-path-token"
    result = cli.run(
        "validate",
        str(secret_dir),
        extra_env={"ACME_API_KEY": "sk-env-do-not-send"},
    )
    assert result.returncode != 0

    [item] = stored(usage_stack, installation_id, 1)
    assert set(item) == STORED_KEYS
    raw = json.dumps(item)
    for private in (
        "acme-secret-project",
        "sk-live-path-token",
        "sk-env-do-not-send",
        str(cli.home),
        os.environ.get("USER") or "no-user",
        shutil.which("canyonos") or str(CANYONOS),
    ):
        assert private not in raw


def test_feedback_while_reporting_is_on_carries_the_installation_id(cli, usage_stack):
    installation_id = opt_in(cli)

    result = cli.run("feedback", "deploy hangs at step 3")

    assert result.returncode == 0, result.stderr
    [item] = usage_stack.store.feedback_where("installation_id", installation_id)
    assert set(item) == FEEDBACK_KEYS | {"installation_id"}
    assert item["message"] == "deploy hangs at step 3"


def test_feedback_before_the_first_event_asks_first_and_sends_no_id(cli, usage_stack):
    message = f"sent after yes {uuid.uuid4()}"

    status, output = cli.answer("feedback", message, keys="\r")

    assert status == 0
    assert "Thanks, your feedback was sent." in output
    [item] = usage_stack.store.feedback_where("message", message)
    assert set(item) == FEEDBACK_KEYS


def test_feedback_declined_or_without_a_terminal_sends_nothing(cli, usage_stack):
    declined = f"declined {uuid.uuid4()}"
    no_terminal = f"no terminal {uuid.uuid4()}"

    status, output = cli.answer("feedback", declined, keys="\x1b[B\r")
    result = cli.run("feedback", no_terminal)

    assert status == 0
    assert "Nothing was sent." in output
    assert result.returncode == 1
    assert "--yes" in result.stderr
    for message in (declined, no_terminal):
        assert usage_stack.store.feedback_where("message", message) == []


def test_feedback_outside_the_length_limit_names_the_limit(cli, usage_stack):
    for message in ("", "x" * 4001):
        result = cli.run("feedback", "--yes", message)

        assert result.returncode == 1
        assert "1 to 4000 characters" in result.stderr


def test_feedback_with_yes_sends_without_asking_and_without_an_id(cli, usage_stack):
    message = f"sent with --yes {uuid.uuid4()}"

    result = cli.run("feedback", "--yes", message)

    assert result.returncode == 0, result.stderr
    [item] = usage_stack.store.feedback_where("message", message)
    assert set(item) == FEEDBACK_KEYS
