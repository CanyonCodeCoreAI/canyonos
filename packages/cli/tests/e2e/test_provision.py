# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos provision` through the installed command. On a terminal, through its menus
up to the AWS sign-in every AWS provisioner starts with, where it is cancelled, or on
through a ROSA teardown, with stand-ins for AWS, Red Hat, kubectl and Terraform. Without
one, as the desktop app runs it: an action and --yes (or --json) ask nothing, and AWS is
an endpoint that answers nothing. Either way no case can create anything in an AWS
account."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pexpect
import pytest

from canyonos.tools import TERRAFORM, write_program

from .harness import CliCase, short_waits

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
ACTION_MENU = "What do you want to do?"
PROVISIONER_MENU = re.compile(r"What should be (provisioned|torn down)\?")
CREDENTIALS_MENU = "Which AWS credentials should provisioning use?"
ESC = "\x1b"
PROVISION, TEAR_DOWN = "1", "2"
EC2, ROSA, LOCAL = "1", "2", "3"
ACCOUNT = "123456789012"


def _path_with_kubectl(folder: Path) -> str:
    """PATH with a stand-in kubectl first: a cluster provisioner checks kubectl is
    installed before it signs in."""
    kubectl = folder / "kubectl"
    kubectl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    kubectl.chmod(0o755)
    return f"{folder}{os.pathsep}{os.environ.get('PATH', '')}"


def _run(
    case: CliCase,
    action: str,
    provisioner: str,
    *,
    cancel_at_sign_in=True,
    path: str | None = None,
):
    """Choose `action` and `provisioner` from the menus, then back out of the AWS
    sign-in, if asked. Returns what the command showed, without colors, and its exit
    status."""
    terminal = case.spawn_cli(
        ["provision"], timeout=30, env={"PATH": path} if path else None
    )
    child = terminal.child
    child.expect_exact(ACTION_MENU)
    child.send(action)
    child.expect(PROVISIONER_MENU)
    child.send(provisioner)
    if cancel_at_sign_in:
        child.expect_exact(CREDENTIALS_MENU)
        child.send(ESC)
    child.expect(pexpect.EOF)
    shown = child.before
    child.close()
    return " ".join(ANSI.sub("", shown).split()), child.exitstatus


@pytest.mark.parametrize(
    ("action", "provisioner", "stopped"),
    [
        (PROVISION, EC2, "Provisioning stopped."),
        (TEAR_DOWN, EC2, "Nothing removed."),
        (PROVISION, ROSA, "Provisioning stopped."),
    ],
    ids=["provision-ec2", "tear-down-ec2", "provision-rosa"],
)
def test_provision_reaches_the_aws_sign_in_and_cancels(
    cli_case: CliCase, tmp_path: Path, action: str, provisioner: str, stopped: str
):
    shown, status = _run(
        cli_case, action, provisioner, path=_path_with_kubectl(tmp_path)
    )

    assert stopped in shown, shown
    assert status == 1, shown


def test_provisioning_a_cluster_without_kubectl_fails_before_signing_in(
    cli_case: CliCase, tmp_path: Path
):
    shown, status = _run(
        cli_case, PROVISION, ROSA, cancel_at_sign_in=False, path=str(tmp_path)
    )

    assert "kubectl is not installed" in shown, shown
    assert CREDENTIALS_MENU not in shown, shown
    assert status == 1, shown


def test_tearing_down_rosa_with_no_cluster_provisioned_says_so(cli_case: CliCase):
    shown, status = _run(cli_case, TEAR_DOWN, ROSA, cancel_at_sign_in=False)

    assert "No ROSA clusters were provisioned from this machine." in shown, shown
    assert status == 0, shown


def _record_rosa_cluster(case: CliCase) -> Path:
    """Record the ROSA cluster demo as provisioned from this machine. Returns the
    folder that holds the record."""
    folder = case.home / ".canyonos" / "clusters" / "demo"
    folder.mkdir(parents=True)
    (folder / "cluster.json").write_text(
        json.dumps(
            {
                "name": "demo",
                "platform": "rosa",
                "region": "us-east-1",
                "account": ACCOUNT,
                "context": "canyonos-demo",
            }
        )
    )
    return folder


def test_rosa_teardown_dry_run_deletes_nothing(cli_case: CliCase):
    """It lists what goes with the chosen cluster, without signing in to AWS."""
    folder = _record_rosa_cluster(cli_case)
    child = cli_case.spawn_cli(["provision", "--dry-run"], timeout=30).child
    child.expect_exact(ACTION_MENU)
    child.send(TEAR_DOWN)
    child.expect(PROVISIONER_MENU)
    child.send(ROSA)
    child.expect_exact("Which cluster should be torn down?")
    child.send("1")
    child.expect(pexpect.EOF)
    shown = " ".join(ANSI.sub("", child.before).split())
    child.close()

    assert child.exitstatus == 0, shown
    assert f"Would remove cluster demo in account {ACCOUNT}, us-east-1" in shown
    assert "Would remove kubectl context canyonos-demo" in shown
    assert CREDENTIALS_MENU not in shown and folder.is_dir(), shown


class _Accounts(BaseHTTPRequestHandler):
    """AWS and Red Hat, which accept any credentials."""

    def do_GET(self):
        self._answer("{}")

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/red-hat":
            self._answer(json.dumps({"access_token": "e2e"}))
        else:
            self._answer(
                "<GetCallerIdentityResponse><GetCallerIdentityResult>"
                f"<Arn>arn:aws:iam::{ACCOUNT}:user/e2e</Arn><Account>{ACCOUNT}</Account>"
                "</GetCallerIdentityResult></GetCallerIdentityResponse>"
            )

    def _answer(self, text: str):
        body = text.encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@pytest.fixture
def accounts_url() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Accounts)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def _tear_down_rosa(
    case: CliCase, accounts_url: str, kubectl_cases: str
) -> tuple[str, int | None, str]:
    """Tear down the recorded ROSA cluster from the menus, with a stand-in kubectl that
    follows `kubectl_cases`, the cases of a shell `case` on its arguments. Returns what
    the command showed, its exit status and the kubectl and terraform calls it made."""
    bin_dir = case.root / "bin"
    bin_dir.mkdir()
    calls = case.root / "calls.log"
    kubectl = bin_dir / "kubectl"
    kubectl.write_text(
        f'#!/bin/sh\necho "kubectl $*" >> {calls}\n'
        f'case "$*" in\n{kubectl_cases}\nesac\n'
    )
    kubectl.chmod(0o755)
    write_program(
        case.home
        / ".canyonos/tools"
        / f"{TERRAFORM.name}-{TERRAFORM.version}"
        / TERRAFORM.name,
        f'#!/bin/sh\necho "terraform $*" >> {calls}\n'
        'if [ "$1" = output ]; then echo "{}"; fi\n'.encode(),
    )
    shim = short_waits(case, "kubectl")
    with (Path(shim["PYTHONPATH"]) / "sitecustomize.py").open("a") as file:
        file.write(
            "from canyonos import rosa_provision\n"
            f"rosa_provision.SSO_URL = {accounts_url + '/red-hat'!r}\n"
            f"rosa_provision.OCM_URL = {accounts_url!r}\n"
        )
    child = case.spawn_cli(
        ["provision"],
        timeout=60,
        env={
            **_no_aws(),
            **shim,
            "AWS_ENDPOINT_URL": accounts_url,
            "RHCS_TOKEN": "e2e",
            "PATH": f"{bin_dir}{os.pathsep}{case.env['PATH']}",
        },
    ).child
    child.expect_exact(ACTION_MENU)
    child.send(TEAR_DOWN)
    child.expect(PROVISIONER_MENU)
    child.send(ROSA)
    child.expect_exact("Which cluster should be torn down?")
    child.send("1")
    child.expect_exact(CREDENTIALS_MENU)
    child.send("1")
    child.expect_exact("Delete it?")
    child.send("1")
    child.expect(pexpect.EOF)
    shown = " ".join(ANSI.sub("", child.before).split())
    child.close()
    return shown, child.exitstatus, calls.read_text()


@pytest.mark.parametrize(
    "kubectl_cases",
    [
        '*"get canyonprojects"*) exec sleep 600 ;;',
        '*"get canyonprojects"*) exit 1 ;;\n*"get namespaces"*) exec sleep 600 ;;',
    ],
    ids=["get-canyonprojects", "get-namespaces"],
)
def test_rosa_teardown_deletes_a_cluster_whose_api_hangs(
    cli_case: CliCase, accounts_url: str, kubectl_cases: str
):
    folder = _record_rosa_cluster(cli_case)

    shown, status, calls = _tear_down_rosa(cli_case, accounts_url, kubectl_cases)

    assert status == 0, shown
    assert "Couldn't reach the cluster to remove its workflows first" in shown, shown
    assert "Deleted the cluster demo" in shown, shown
    assert "terraform destroy -auto-approve" in calls, calls
    assert "delete namespace" not in calls, calls
    assert not folder.exists(), shown


def test_rosa_teardown_stops_when_deleting_the_workflows_hangs(
    cli_case: CliCase, accounts_url: str
):
    folder = _record_rosa_cluster(cli_case)

    shown, status, calls = _tear_down_rosa(
        cli_case, accounts_url, '*"delete namespace"*) exec sleep 600 ;;'
    )

    assert status == 1, shown
    assert "Teardown failed: kubectl delete namespace" in shown, shown
    assert "timed out after 660s" in shown, shown
    assert "terraform destroy" not in calls, calls
    assert folder.is_dir(), shown


def test_provision_without_a_terminal_fails(cli_case: CliCase):
    result = cli_case.run_cli(["provision"])

    assert result.returncode == 1, result.stdout
    assert "needs a terminal" in result.stdout + result.stderr, result.stdout


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _no_aws() -> dict[str, str]:
    """Credentials AWS would refuse, sent to an endpoint that answers nothing."""
    return {
        "AWS_ACCESS_KEY_ID": "e2e",
        "AWS_SECRET_ACCESS_KEY": "e2e",
        "AWS_DEFAULT_REGION": "us-east-1",
        "AWS_ENDPOINT_URL": f"http://127.0.0.1:{_closed_port()}",
        "AWS_MAX_ATTEMPTS": "1",
    }


def _said(result: subprocess.CompletedProcess[str]) -> str:
    return " ".join((result.stdout + result.stderr).split())


def test_provision_without_a_terminal_says_how_to_run_it_without_one(
    cli_case: CliCase,
):
    result = cli_case.run_cli(["provision", "aws"])

    assert result.returncode != 0, _said(result)
    assert "pass `aws`, `local` or `teardown <aws|local>`, and --yes" in _said(result)


def test_teardown_without_a_terminal_must_name_what_to_remove(cli_case: CliCase):
    result = cli_case.run_cli(["provision", "teardown", "--yes", "--json"])

    assert result.returncode == 1, _said(result)
    answer = json.loads(result.stdout)
    assert answer["code"] == "invalid_input", answer
    assert "teardown aws" in answer["errors"][0], answer
    assert "teardown local" in answer["errors"][0], answer


def test_the_menus_offer_the_local_cluster(cli_case: CliCase, tmp_path: Path):
    """Torn down with no cluster there, so nothing is deleted."""
    kind = tmp_path / "kind"
    kind.write_text("#!/bin/sh\nexit 0\n")
    kind.chmod(0o755)

    shown, status = _run(
        cli_case,
        TEAR_DOWN,
        LOCAL,
        cancel_at_sign_in=False,
        path=f"{tmp_path}:/usr/bin:/bin",
    )

    assert "No kind or k3d cluster canyonos" in shown, shown
    assert status == 0, shown


def test_each_provisioned_thing_has_its_own_help(cli_case: CliCase):
    local = cli_case.run_cli(["provision", "local", "--help"])
    teardown = cli_case.run_cli(["provision", "teardown", "aws", "--help"])

    assert "--k3d" in local.stdout and "--vpc" not in local.stdout, _said(local)
    assert "--machine" in teardown.stdout and "--vpc" not in teardown.stdout, _said(
        teardown
    )


def test_provision_json_without_an_action_fails_and_names_both(cli_case: CliCase):
    result = cli_case.run_cli(["provision", "--json"])

    assert result.returncode != 0, _said(result)
    answer = json.loads(result.stdout)
    assert answer["ok"] is False and answer["code"] == "invalid_input", answer
    for command in ("provision aws", "provision local", "provision teardown"):
        assert command in answer["errors"][0], answer


def test_provision_json_asks_nothing_and_reports_refused_credentials(
    cli_case: CliCase,
):
    result = cli_case.run_cli(["provision", "aws", "--json"], env=_no_aws(), timeout=60)

    assert result.returncode != 0, _said(result)
    answer = json.loads(result.stdout)
    assert answer["ok"] is False
    assert "AWS did not accept your default credentials" in answer["errors"][0]
    assert not (cli_case.home / ".ssh").exists()


def test_provision_dry_run_only_goes_with_teardown(cli_case: CliCase):
    result = cli_case.run_cli(
        ["provision", "aws", "--dry-run", "--json"], env=_no_aws(), timeout=60
    )

    assert result.returncode == 1, _said(result)
    [error] = json.loads(result.stdout)["errors"]
    assert "canyonos provision teardown --dry-run" in error


def test_teardown_json_asks_nothing_and_reports_refused_credentials(
    cli_case: CliCase,
):
    result = cli_case.run_cli(
        ["provision", "teardown", "aws", "--yes", "--json", "--region", "us-east-1"],
        env=_no_aws(),
        timeout=60,
    )

    assert result.returncode != 0, _said(result)
    answer = json.loads(result.stdout)
    assert answer["ok"] is False
    assert "AWS did not accept your default credentials" in answer["errors"][0]
