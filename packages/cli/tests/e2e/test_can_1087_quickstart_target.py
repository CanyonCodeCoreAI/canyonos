# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Every sample workflow `canyonos quickstart` copies out is set to `target: venv`,
while the example it was bundled from keeps its own target."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from .harness import CliCase

EXAMPLES = Path(__file__).resolve().parents[4] / "examples"
STARTER_MENU = "Select a workflow to get started"
PROMPT = r"canyonos-quickstart \$"
DEPLOY_COMMAND = "canyonos deploy {name}"


def _settings(folder: Path) -> dict:
    return yaml.safe_load((folder / "workflow_group.yaml").read_text())


@pytest.mark.parametrize(
    "key, name", [("1", "helloworld"), ("2", "portfolio")], ids=lambda value: value
)
def test_quickstart_sets_the_copied_workflow_to_venv(
    cli_case: CliCase, key: str, name: str
):
    """Goes up to the deploy's prompt and no further, so nothing is deployed."""
    child = cli_case.spawn_cli(["quickstart"], timeout=60).child
    child.expect(STARTER_MENU)
    child.send(key)
    child.expect(PROMPT)
    child.send("\r")
    child.expect(DEPLOY_COMMAND.format(name=name))

    example = _settings(EXAMPLES / name)
    assert example["target"] == "docker", example
    copied = _settings(cli_case.cwd / name)
    assert copied["target"] == "venv", copied
    assert copied.items() >= {**example, "target": "venv"}.items(), copied
