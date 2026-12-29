# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos provision` → Tear down → ROSA, through its menus, on a cluster whose API
doesn't answer. `kubectl` and Terraform are stand-ins that log what they were asked, and
the cloud sign-in is replaced, so nothing reaches AWS or Red Hat."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

import pexpect
import pytest
from canyonos import tools

from .harness import CliCase

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
ACCOUNT = "123456789012"
WARNING = "Couldn't reach the cluster to remove its workflows first"
READ_WORKFLOWS = "get canyonprojects"
READ_NAMESPACES = "get namespaces"
DELETE_NAMESPACES = "delete namespace"
KUBECTL = """\
#!/bin/sh
echo "$*" >> "$KUBECTL_LOG"
case "$*" in *"$HANG_ON"*) exec sleep 60 ;; esac
if [ -n "$FAIL_ON" ]; then
  case "$*" in *"$FAIL_ON"*) echo "error: stand-in failure" >&2; exit 1 ;; esac
fi
exit 0
"""
TERRAFORM = """\
#!/bin/sh
echo "$*" >> "$TERRAFORM_LOG"
if [ "$1" = output ]; then echo "{}"; fi
"""
# Loaded by the CLI's interpreter at startup: a wait on kubectl ends after three seconds
# and reports the limit it was given, and the ROSA sign-in asks and calls nothing.
STARTUP = f"""\
import os, subprocess

from canyonos.cluster_provision import Accounts
from canyonos.rosa_provision import RosaPlatform

communicate = subprocess.Popen.communicate


def communicate_briefly(self, input=None, timeout=None):
    argv = self.args if isinstance(self.args, (list, tuple)) else [self.args]
    if timeout is None or os.path.basename(str(argv[0])) != "kubectl":
        return communicate(self, input, timeout)
    try:
        return communicate(self, input, min(timeout, 3))
    except subprocess.TimeoutExpired as error:
        error.timeout = timeout
        raise


class SignedIn(Accounts):
    def terraform_env(self, region):
        return {{}}


subprocess.Popen.communicate = communicate_briefly
RosaPlatform.sign_in = lambda self: SignedIn(account="{ACCOUNT}")
"""


@dataclass
class Teardown:
    """What one teardown showed, its exit status and what it ran."""

    shown: str
    status: int | None
    kubectl: list[str]
    terraform: list[str]
    folder: Path

    def deleted_the_cluster(self) -> bool:
        return any(call.startswith("destroy") for call in self.terraform)

    def deleted_namespaces(self) -> bool:
        return any(DELETE_NAMESPACES in call for call in self.kubectl)


def _write_program(path: Path, contents: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding="utf-8")
    path.chmod(0o755)


def _lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def _tear_down(
    case: CliCase, name: str, *, hang_on: str, fail_on: str = ""
) -> Teardown:
    """Record a ROSA cluster `name` and tear it down through the menus, with a kubectl
    that hangs on the step `hang_on` and exits with an error on `fail_on`."""
    folder = case.home / ".canyonos" / "clusters" / name
    folder.mkdir(parents=True)
    (folder / "cluster.json").write_text(
        json.dumps(
            {
                "name": name,
                "platform": "rosa",
                "region": "us-east-1",
                "account": ACCOUNT,
                "context": f"canyonos-{name}",
            }
        )
    )
    terraform = f"{tools.TERRAFORM.name}-{tools.TERRAFORM.version}"
    _write_program(
        case.home / ".canyonos" / "tools" / terraform / tools.TERRAFORM.name, TERRAFORM
    )
    bin_dir = case.root / "bin"
    _write_program(bin_dir / "kubectl", KUBECTL)
    startup = case.root / "startup"
    startup.mkdir(exist_ok=True)
    (startup / "sitecustomize.py").write_text(STARTUP, encoding="utf-8")
    kubectl_log = case.root / f"{name}-kubectl.log"
    terraform_log = case.root / f"{name}-terraform.log"

    child = case.spawn_cli(
        ["provision"],
        timeout=45,
        env={
            "PATH": f"{bin_dir}{os.pathsep}{case.env['PATH']}",
            "PYTHONPATH": str(startup),
            "KUBECTL_LOG": str(kubectl_log),
            "TERRAFORM_LOG": str(terraform_log),
            "HANG_ON": hang_on,
            "FAIL_ON": fail_on,
        },
    ).child
    child.expect_exact("What do you want to do?")
    child.send("2")
    child.expect_exact("What should be torn down?")
    child.send("2")
    child.expect_exact("Which cluster should be torn down?")
    child.send("1")
    child.expect_exact("Delete it?")
    child.send("1")
    child.expect(pexpect.EOF)
    shown = " ".join(ANSI.sub("", child.before).split())
    child.close()
    return Teardown(
        shown, child.exitstatus, _lines(kubectl_log), _lines(terraform_log), folder
    )


@pytest.mark.parametrize(
    ("hang_on", "fail_on"),
    [(READ_WORKFLOWS, ""), (READ_NAMESPACES, READ_WORKFLOWS)],
    ids=["reading-workflows", "reading-namespaces"],
)
def test_teardown_deletes_a_cluster_whose_api_hangs(
    cli_case: CliCase, hang_on: str, fail_on: str
):
    teardown = _tear_down(cli_case, "demo", hang_on=hang_on, fail_on=fail_on)

    assert any(hang_on in call for call in teardown.kubectl), teardown
    assert teardown.deleted_the_cluster(), teardown
    assert WARNING in teardown.shown, teardown
    assert "Deleted the cluster demo" in teardown.shown, teardown
    assert teardown.status == 0, teardown
    assert not teardown.deleted_namespaces(), teardown
    assert not teardown.folder.exists(), teardown


def test_only_a_hanging_read_lets_the_teardown_go_on(cli_case: CliCase):
    """A namespace delete that hangs still stops it, with the cluster kept."""
    unreachable = _tear_down(cli_case, "unreachable", hang_on=READ_WORKFLOWS)
    slow = _tear_down(cli_case, "slow", hang_on=DELETE_NAMESPACES)

    assert slow.deleted_namespaces(), slow
    assert not slow.deleted_the_cluster(), slow
    assert "Teardown failed: kubectl delete namespace" in slow.shown, slow
    assert slow.status == 1, slow
    assert slow.folder.is_dir(), slow
    assert unreachable.deleted_the_cluster(), unreachable
    assert unreachable.status == 0, unreachable
