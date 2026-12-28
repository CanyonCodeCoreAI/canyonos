# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The config files users read call a workflow group a workflow group: the
workflow_group.yaml `canyonos deploy` writes for a new one, the examples' and the
Compose file of the local stack."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path

import pytest

from .harness import CliCase, ServiceStartError

REPO = Path(__file__).resolve().parents[4]
EXAMPLES = sorted((REPO / "examples").glob("*/workflow_group.yaml"))
COMPOSE_FILES = sorted((REPO / "packages" / "cli" / "canyonos").glob("*.compose.yml"))


def _lines_saying_deployment(text: str) -> list[str]:
    return [line for line in text.splitlines() if "deployment" in line.lower()]


def test_deploy_writes_a_config_that_says_workflow_group(cli_case: CliCase):
    created = cli_case.run_cli(["new-app"])
    assert created.returncode == 0, created.stdout + created.stderr
    # Stand-ins that fail stop the deploy once it has written the config. `bun` starts the
    # CanyonOS API, which the deploy would wait for: the case ends the deploy there.
    bin_dir = cli_case.root / "bin"
    bin_dir.mkdir()
    api_started = cli_case.root / "api-started"
    fails = "#!/bin/sh\nexit 1\n"
    starts = f"#!/bin/sh\ntouch '{api_started}'\n"
    for tool, script in (("bun", starts), ("redis-server", fails), ("docker", fails)):
        (bin_dir / tool).write_text(script)
        (bin_dir / tool).chmod(0o755)
    with contextlib.suppress(ServiceStartError):
        cli_case.services.start(
            "deploy",
            [cli_case.cli, "deploy", "."],
            cwd=cli_case.cwd,
            env={
                **cli_case.env,
                "PATH": f"{bin_dir}{os.pathsep}{cli_case.env['PATH']}",
            },
            ready=lambda _: True if api_started.exists() else None,
            timeout=120,
        )

    records = cli_case.home / ".canyonos" / "workflows"
    configs = list(records.glob("*/workflow_group.yaml"))
    log = cli_case.artifact_dir / "service-deploy.log"
    assert len(configs) == 1, log.read_text()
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
