# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Commands that meet a hanging `kubectl`, a login plugin that isn't installed or a
`state.json` that isn't UTF-8 fail with a message and one `--json` object, and `--all`
lists only recorded workflow groups. `kubectl` and `docker` are stand-ins."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from .harness import CliCase

GROUP_ID = "3f6b1c2d-8e4a-4b7c-9d5e-1a2b3c4d5e6f"
NAME = "echo-3f6b1c2d"
PLUGIN = "e2e-absent-login-plugin"
NO_DOCKER = {"DOCKER_HOST": "unix:///nonexistent.sock"}
KUBECTL = """\
#!/bin/sh
if [ -n "$HANG_ON" ]; then
  case "$*" in *"$HANG_ON"*) exec sleep 60 ;; esac
fi
case "$*" in
  "config view"*) cat "$KUBECONFIG_VIEW" ;;
  "config current-context") echo kind-e2e ;;
  *) echo "error: the stand-in kubectl does not know $*" >&2; exit 1 ;;
esac
"""
# Loaded by the CLI's interpreter at startup: a wait on kubectl ends after a second and
# reports the limit it was given, so a case doesn't sit through the real one.
SHORT_KUBECTL_WAITS = """\
import os, subprocess

communicate = subprocess.Popen.communicate


def communicate_briefly(self, input=None, timeout=None):
    argv = self.args if isinstance(self.args, (list, tuple)) else [self.args]
    if timeout is None or os.path.basename(str(argv[0])) != "kubectl":
        return communicate(self, input, timeout)
    try:
        return communicate(self, input, min(timeout, 1))
    except subprocess.TimeoutExpired as error:
        error.timeout = timeout
        raise


subprocess.Popen.communicate = communicate_briefly
"""


def _output(result: subprocess.CompletedProcess[str]) -> str:
    return " ".join((result.stdout + result.stderr).split())


def _failed_report(result: subprocess.CompletedProcess[str]) -> dict:
    """The one JSON object a failed `--json` command printed."""
    assert "Traceback" not in result.stderr, result.stderr
    assert result.returncode == 1, _output(result)
    report = json.loads(result.stdout)
    assert report["ok"] is False, report
    return report


def _kubernetes_group(case: CliCase, user: dict) -> dict[str, str]:
    """Write a `target: kubernetes` workflow group whose kubeconfig signs in as `user`,
    and return the environment that puts the stand-in `kubectl` on PATH."""
    (case.cwd / "workflow_group.yaml").write_text(
        f"workflow_group_id: {GROUP_ID}\n"
        "target: kubernetes\n"
        "kubernetes:\n  namespace: team-a\n  registry: localhost:5001\n"
    )
    bin_dir = case.root / "bin"
    bin_dir.mkdir()
    kubectl = bin_dir / "kubectl"
    kubectl.write_text(KUBECTL)
    kubectl.chmod(0o755)
    view = case.root / "kubeconfig.json"
    view.write_text(json.dumps({"users": [{"name": "e2e", "user": user}]}))
    return {
        "PATH": f"{bin_dir}{os.pathsep}{case.env['PATH']}",
        "KUBECONFIG_VIEW": str(view),
    }


def _record(case: CliCase, name: str, group_id: str) -> Path:
    """Record a workflow group `name` whose one workflow is the case's own folder."""
    record = case.home / ".canyonos" / "workflows" / name
    record.mkdir(parents=True)
    (record / "workflow_group.yaml").write_text(
        f"workflow_group_id: {group_id}\n"
        "target: docker\n"
        f"workflows:\n  echo-1a2b3c4d:\n    path: {case.cwd}\n"
        "    workflow_id: 1a2b3c4d-0000-4000-8000-000000000001\n"
    )
    return record


@pytest.mark.parametrize(
    ("command", "step"),
    [
        ("query", "config view"),
        ("query", "get svc/canyonos-api"),
        ("status", "config current-context"),
        ("status", "config view"),
    ],
)
def test_a_hanging_kubectl_fails_naming_the_step_and_the_timeout(
    cli_case: CliCase, command: str, step: str
):
    environment = _kubernetes_group(cli_case, {"token": "e2e-token"})
    startup = cli_case.root / "startup"
    startup.mkdir()
    (startup / "sitecustomize.py").write_text(SHORT_KUBECTL_WAITS)

    result = cli_case.run_cli(
        [command, "--json"],
        env={**environment, "PYTHONPATH": str(startup), "HANG_ON": step},
        timeout=45,
    )

    _failed_report(result)
    said = _output(result)
    assert f"kubectl {step}" in said, said
    assert "120" in said, said


@pytest.mark.parametrize("command", ["query", "status"])
def test_a_missing_login_plugin_is_named(cli_case: CliCase, command: str):
    environment = _kubernetes_group(
        cli_case,
        {
            "exec": {
                "apiVersion": "client.authentication.k8s.io/v1",
                "command": PLUGIN,
                "args": ["get-token"],
                "env": None,
                "interactiveMode": "Never",
            }
        },
    )

    result = cli_case.run_cli([command, "--json"], env=environment, timeout=45)

    report = _failed_report(result)
    assert PLUGIN in json.dumps(report), report
    assert "No workflow group" not in _output(result), report


@pytest.mark.parametrize(
    "command", [["query"], ["status"], ["stop", NAME]], ids=["query", "status", "stop"]
)
def test_a_state_file_that_is_not_utf_8_is_named(cli_case: CliCase, command: list[str]):
    state = _record(cli_case, NAME, GROUP_ID) / "state.json"
    contents = b'{"container_id": "\xff\xfe"}'
    state.write_bytes(contents)

    result = cli_case.run_cli([*command, "--json"], env=NO_DOCKER, timeout=45)

    _failed_report(result)
    said = _output(result)
    assert "Could not read CanyonOS state" in said, said
    assert "Move or remove that file" in said, said
    assert state.read_bytes() == contents


@pytest.mark.parametrize(
    "command",
    [
        ["stop", "--all"],
        ["stop", "--all", "--dry-run"],
        ["clean", "--all", "--dry-run"],
    ],
    ids=["stop", "stop-dry-run", "clean-dry-run"],
)
def test_all_lists_only_recorded_workflow_groups(cli_case: CliCase, command: list[str]):
    configured = _record(cli_case, NAME, GROUP_ID)
    # Deployed by an older CLI: a state file and no config.
    deployed = configured.parent / "older-7a8b9c0d"
    deployed.mkdir()
    (deployed / "state.json").write_text(json.dumps({"container_id": "gone"}))
    staging = _record(cli_case, ".new-x1y2z3", "9d8c7b6a-0000-4000-8000-000000000002")
    stray = configured.parent / "stray-folder"
    stray.mkdir()
    (stray / "notes.txt").write_text("not a workflow group\n")

    result = cli_case.run_cli([*command, "--json"], env=NO_DOCKER, timeout=60)

    report = json.loads(result.stdout)
    assert sorted(report["workflow_groups"]) == [NAME, deployed.name], report
    listed = json.dumps(report.get("would_remove", []))
    assert staging.name not in listed and stray.name not in listed, report
