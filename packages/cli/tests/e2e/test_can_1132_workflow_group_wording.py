# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The config files users read call a workflow group a workflow group: the
workflow_group.yaml `canyonos deploy` writes for a new one, the examples' and the
Compose file of the local stack."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from .harness import CliCase

REPO = Path(__file__).resolve().parents[4]
EXAMPLES = sorted((REPO / "examples").glob("*/workflow_group.yaml"))
COMPOSE_FILES = sorted((REPO / "packages" / "cli" / "canyonos").glob("*.compose.yml"))


def _lines_saying_deployment(text: str) -> list[str]:
    return [line for line in text.splitlines() if "deployment" in line.lower()]


def test_deploy_writes_a_config_that_says_workflow_group(cli_case: CliCase):
    created = cli_case.run_cli(["new-app"])
    assert created.returncode == 0, created.stdout + created.stderr
    # Stand-ins that fail stop the deploy once it has written the config.
    bin_dir = cli_case.root / "bin"
    bin_dir.mkdir()
    for tool in ("bun", "redis-server", "docker"):
        (bin_dir / tool).write_text("#!/bin/sh\nexit 1\n")
        (bin_dir / tool).chmod(0o755)

    deployed = cli_case.run_cli(
        ["deploy", "."],
        env={"PATH": f"{bin_dir}{os.pathsep}{cli_case.env['PATH']}"},
        timeout=120,
    )

    records = cli_case.home / ".canyonos" / "workflows"
    configs = list(records.glob("*/workflow_group.yaml"))
    assert len(configs) == 1, deployed.stdout + deployed.stderr
    written = configs[0].read_text(encoding="utf-8")
    assert "target:" in written
    assert _lines_saying_deployment(written) == []


@pytest.mark.parametrize(
    "config", EXAMPLES, ids=[config.parent.name for config in EXAMPLES]
)
def test_example_config_says_workflow_group(config: Path):
    assert _lines_saying_deployment(config.read_text(encoding="utf-8")) == []


def test_the_stack_compose_file_says_workflow_group():
    assert COMPOSE_FILES
    said = {
        path.name: _lines_saying_deployment(path.read_text(encoding="utf-8"))
        for path in COMPOSE_FILES
    }
    assert not any(said.values()), said
