# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`--dry-run` on `stop`, `clean`, `deploy` and `sync` through the installed command, with a
stand-in `docker` that lists one workflow group's containers, volumes, networks and
images: each reports what it would remove or change, and does nothing."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from .harness import CliCase

GROUP_ID = "8a3f6c1e-2b4d-4e5f-9a7b-1c2d3e4f5a6b"
NAME = "echo-8a3f6c1e"
WORKFLOW_IDS = {
    "echo-5a30382f": "5a30382f-8890-44dc-80f4-bef8f59f9181",
    "other-6b41493a": "6b41493a-8890-44dc-80f4-bef8f59f9181",
}
FAKE_DOCKER = f"""#!/bin/sh
echo "$*" >> "$(dirname "$0")/calls.log"
case "$1 $2" in
  "ps -a") echo "{NAME}-redis canyonos-{NAME}"; echo "theirs canyonos-theirs" ;;
  "volume ls") echo "{NAME}-workspace canyonos-{NAME}" ;;
  "network ls") echo "canyonos-{NAME} canyonos-{NAME}" ;;
  "images --filter")
    case "$3" in
      *-other-6b41493a-*) echo "canyonos-{NAME}-other-6b41493a--myagent:latest" ;;
      *) echo "canyonos-{NAME}-echo:latest" ;;
    esac ;;
esac
"""
STOPPED = [
    f"workflow group {NAME} and its replicas on every machine",
    f"container {NAME}-redis",
    f"volume {NAME}-workspace",
    f"network canyonos-{NAME}",
]


@pytest.fixture
def record(cli_case: CliCase) -> Path:
    """The record of a deployed workflow group with two workflows, with the stand-in
    `docker` first on PATH."""
    bin_dir = cli_case.root / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    cli_case.env["PATH"] = f"{bin_dir}{os.pathsep}{cli_case.env['PATH']}"
    record = cli_case.home / ".canyonos" / "workflows" / NAME
    settings = f"workflow_group_id: {GROUP_ID}\ntarget: docker\nworkflows:\n"
    for workflow, workflow_id in WORKFLOW_IDS.items():
        folder = cli_case.cwd / workflow
        folder.mkdir()
        (record / workflow / "config").mkdir(parents=True)
        settings += (
            f"  {workflow}:\n    path: {folder}\n    workflow_id: {workflow_id}\n"
        )
    (record / "workflow_group.yaml").write_text(settings)
    (record / "state.json").write_text(
        json.dumps({"container_id": "controller", "workflow_group_id": GROUP_ID})
    )
    return record


def _would_remove(case: CliCase, record: Path, command: list[str]) -> list[str]:
    return _preview(case, record, command)["would_remove"]


def _preview(case: CliCase, record: Path, command: list[str]) -> dict:
    """What `command` with `--dry-run --json` prints, after checking that the records are
    as they were and Docker was only asked to list."""
    records = record.parent
    before = {path: path.stat().st_mtime_ns for path in records.rglob("*")}
    result = case.run_cli([*command, "--dry-run", "--json"], timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert {path: path.stat().st_mtime_ns for path in records.rglob("*")} == before
    log = case.root / "bin" / "calls.log"
    calls = log.read_text().splitlines() if log.exists() else []
    assert not [c for c in calls if {"rm", "stop", "down", "up"} & set(c.split())]
    printed = json.loads(result.stdout)
    assert printed["ok"] is True and printed["dry_run"] is True
    return printed


@pytest.mark.parametrize("which", [NAME, "--all"])
def test_stop(cli_case: CliCase, record: Path, which: str):
    assert _would_remove(cli_case, record, ["stop", which]) == STOPPED


def test_all_lists_only_workflow_groups(cli_case: CliCase, record: Path):
    """What a deploy still making its record, or one that crashed, leaves beside the
    records is no workflow group, and neither is any other folder there."""
    staging = record.parent / ".new-abc123"
    staging.mkdir()
    (staging / "workflow_group.yaml").write_text("target: docker\n")
    (record.parent / "stray").mkdir()

    printed = _preview(cli_case, record, ["stop", "--all"])

    assert printed["workflow_groups"] == [NAME]
    assert printed["would_remove"] == STOPPED


def test_clean(cli_case: CliCase, record: Path):
    skill = cli_case.cwd / "echo-5a30382f" / ".claude/skills/converting-to-canyonos"
    skill.mkdir(parents=True)

    listed = _would_remove(cli_case, record, ["clean", NAME])

    assert listed[: len(STOPPED)] == STOPPED
    assert {str(record), f"image canyonos-{NAME}-echo:latest"} <= set(listed)
    assert any(entry.endswith("skills/converting-to-canyonos") for entry in listed)
    assert skill.is_dir()


def test_clean_all_needs_no_yes(cli_case: CliCase, record: Path):
    listed = _would_remove(cli_case, record, ["clean", "--all"])

    assert listed[: len(STOPPED)] == STOPPED
    assert str(cli_case.home / ".canyonos") in listed


def test_clean_one_workflow(cli_case: CliCase, record: Path):
    listed = _would_remove(
        cli_case, record, ["clean", NAME, "--workflow", "other-6b41493a"]
    )

    assert listed == [
        f"workflow other-6b41493a and its replicas from {NAME}",
        str(record / "other-6b41493a"),
        f"image canyonos-{NAME}-other-6b41493a--myagent:latest",
    ]


@pytest.mark.parametrize("others", [["--all"], [NAME, "another"]])
def test_clean_one_workflow_takes_one_workflow_group(
    cli_case: CliCase, record: Path, others: list[str]
):
    result = cli_case.run_cli(["clean", *others, "--workflow", "other", "--json"])

    assert result.returncode == 1, result.stdout + result.stderr
    assert json.loads(result.stdout)["code"] == "invalid_input"
    assert record.is_dir()


def test_clean_with_an_empty_workflow_cleans_nothing(cli_case: CliCase, record: Path):
    result = cli_case.run_cli(["clean", NAME, "--workflow", "", "--json"])

    assert json.loads(result.stdout)["code"] == "ambiguous", result.stdout
    assert all((record / workflow).is_dir() for workflow in WORKFLOW_IDS)


def _workflow(case: CliCase, name: str) -> Path:
    folder = case.cwd / name
    (folder / "config").mkdir(parents=True)
    (folder / "config" / "workflow_config.yaml").write_text("agents: []\n")
    return folder


def test_deploy_replaces_and_adds(cli_case: CliCase, record: Path):
    _workflow(cli_case, "other-6b41493a")
    echo, fresh = _workflow(cli_case, "echo-5a30382f"), _workflow(cli_case, "fresh")

    printed = _preview(
        cli_case,
        record,
        ["deploy", str(echo), str(fresh), "--workflow-group", NAME, "--no-api-key"],
    )

    assert printed["workflow_group"] == NAME and printed["target"] == "docker"
    assert printed["would_change"] == [
        f"deploy {NAME} on docker",
        f"replace workflow echo-5a30382f with {echo}",
        f"add a workflow from {fresh}",
        "remove the workflow group's API key",
    ]


def test_deploy_makes_no_workflow_group(cli_case: CliCase, record: Path):
    fresh = _workflow(cli_case, "fresh")

    printed = _preview(cli_case, record, ["deploy", str(fresh)])

    assert printed["workflow_group"] is None
    assert printed["would_change"] == [
        f"deploy a new workflow group on {printed['target']}",
        f"add a workflow from {fresh}",
    ]


def test_deploy_refuses_a_folder_that_is_no_workflow(cli_case: CliCase, record: Path):
    (cli_case.cwd / "empty").mkdir()

    result = cli_case.run_cli(["deploy", "empty", "--dry-run", "--json"])

    assert result.returncode == 1, result.stdout + result.stderr
    assert json.loads(result.stdout)["code"] == "invalid_input"


def test_sync(cli_case: CliCase, record: Path):
    echo = _workflow(cli_case, "echo-5a30382f")

    printed = _preview(cli_case, record, ["sync", str(echo)])

    assert printed["would_change"][0] == f"upload the settings of {NAME}"
    [uploaded] = printed["would_change"][1:]
    assert uploaded.endswith(f"from {echo}"), uploaded
