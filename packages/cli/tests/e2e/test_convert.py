# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos convert` through the installed command: the skill `--install-only`
installs without launching an agent, the verdict on a port an agent finished, and
where an unattended agent's output goes."""

from __future__ import annotations

import json
import os
from pathlib import Path

from .harness import CliCase

HELLOWORLD = (
    Path(__file__).resolve().parents[4] / "examples" / "helloworld" / "helloworld"
)


def test_install_only_installs_the_skill_and_launches_no_agent(cli_case: CliCase):
    bin_dir = cli_case.root / "bin"
    bin_dir.mkdir()
    launched = cli_case.root / "claude-was-launched"
    claude = bin_dir / "claude"
    claude.write_text(f"#!/bin/sh\ntouch '{launched}'\n")
    claude.chmod(0o755)

    result = cli_case.run_cli(
        ["convert", "--install-only", "--agent", "claude", "--scope", "local"],
        env={
            "CANYONOS_SKILL_SOURCE": "local",
            "PATH": f"{bin_dir}{os.pathsep}{cli_case.env['PATH']}",
        },
    )

    assert result.returncode == 0, result.stderr
    skill = cli_case.cwd / ".claude" / "skills" / "converting-to-canyonos"
    assert (skill / "SKILL.md").is_file()
    assert not launched.exists()


def test_convert_reports_the_port_the_agent_left_as_complete(cli_case: CliCase):
    bin_dir = cli_case.root / "bin"
    bin_dir.mkdir()
    claude = bin_dir / "claude"
    claude.write_text(
        f"#!/bin/sh\necho 'porting the workflow'\nmkdir .canyon\n"
        f"cp -R '{HELLOWORLD}/config' '{HELLOWORLD}/agents' .canyon/\n"
    )
    claude.chmod(0o755)

    result = cli_case.run_cli(
        ["convert", "--agent", "claude", "--scope", "local", "--json"],
        env={
            "CANYONOS_SKILL_SOURCE": "local",
            "PATH": f"{bin_dir}{os.pathsep}{cli_case.env['PATH']}",
        },
        timeout=120,
    )

    output = " ".join((result.stdout + result.stderr).split())
    assert result.returncode == 0, output
    printed = json.loads(result.stdout)
    assert printed["ok"] is True and printed["agent"] == "claude", output
    assert Path(printed["log"]).is_file(), output
    assert (cli_case.cwd / ".canyon" / "config" / "workflow_config.yaml").is_file()
    assert not (cli_case.cwd / "config").exists()
    # -y runs the agent unattended, its output in a log named after the folder, not in
    # the folder an older CLI kept workflow groups' records in.
    canyonos_home = cli_case.home / ".canyonos"
    log = canyonos_home / "convert" / f"{cli_case.cwd.name}.log"
    assert "porting the workflow" in log.read_text()
    assert not (canyonos_home / "deployments").exists()


def test_convert_json_without_the_choices_names_the_flags(cli_case: CliCase):
    result = cli_case.run_cli(["convert", "--json"])

    assert result.returncode == 1, result.stdout + result.stderr
    printed = json.loads(result.stdout)
    assert printed["code"] == "needs_terminal"
    assert "--agent" in printed["errors"][0] and "-y" in printed["errors"][0]
