# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""An agent's default cpu and memory and the dashboard's default port are each written
once, in `canyonos_shared/config_defaults.py`: with other numbers there, the installed
command and core both use those."""

from __future__ import annotations

import ast
import contextlib
import json
import os
import shutil
import socket
from pathlib import Path

import canyonos_shared
import yaml

from .harness import CliCase, ServiceStartError

CPU, MEMORY, PORT = 1, 512, 8081
OTHER_CPU, OTHER_MEMORY, OTHER_PORT = 3, 777, 9321
WORKFLOW_GROUP_ID = "7f1c9d2e-4a5b-4c6d-8e7f-1a2b3c4d5e6f"
AGENTS = """\
agents:
  - name: Echo
    entrypoint: agents/echo.py
    functions:
      - name: echo
        arguments:
          - name: query
            type: str
        returns:
          type: str
"""
ENDPOINT = """\
endpoint:
  routes:
    - agent: Echo
      method: echo
"""
CODE = "class Echo:\n    def echo(self, query: str):\n        return query\n"
CORE_DEFAULTS = """\
import json, sys
from canyonos_core.reconciler.providers.shared_utils.resource_limits import (
    resource_limit_args,
)
from canyonos_core.schema import check_workflow_group
from canyonos_core.schema.manifest import Manifest

manifest, violations = check_workflow_group(sys.argv[1])
assert not violations, violations
[agent] = manifest.agents
print(json.dumps({
    "cpu": agent.resources.cpu,
    "memory": agent.resources.memory,
    "docker_run": resource_limit_args(),
    "config_port": manifest.dashboard_port,
    "manifest_port": Manifest(agents=()).dashboard_port,
}))
"""


def _change_defaults(case: CliCase, port: int = OTHER_PORT) -> dict[str, str]:
    """Copy canyonos_shared with other default cpu, memory and dashboard port, and
    return the environment in which every Python process imports the copy."""
    source = Path(canyonos_shared.__file__).parent
    assert (source / "config_defaults.py").is_file(), (
        "canyonos_shared has no config_defaults.py for the CLI and core to share"
    )
    copy = case.root / "changed" / "canyonos_shared"
    shutil.copytree(source, copy, ignore=shutil.ignore_patterns("__pycache__"))

    others = {CPU: OTHER_CPU, MEMORY: OTHER_MEMORY, PORT: port}
    tree = ast.parse((copy / "config_defaults.py").read_text(encoding="utf-8"))
    changed: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            for value, other in others.items():
                if node.value == value:
                    changed.append(value)
                    node.value = other
                    break
    assert sorted(changed) == [CPU, MEMORY, PORT], changed
    (copy / "config_defaults.py").write_text(ast.unparse(tree), encoding="utf-8")
    return {"PYTHONPATH": str(copy.parent), "PYTHONDONTWRITEBYTECODE": "1"}


def _write_workflow_group(folder: Path, target: str) -> None:
    """A workflow group whose one agent sets no resources, and which sets no
    `dashboard_port`."""
    (folder / "workflow_group.yaml").write_text(
        f"workflow_group_id: {WORKFLOW_GROUP_ID}\ntarget: {target}\n"
    )
    workflow = folder / "alpha"
    (workflow / "config").mkdir(parents=True)
    (workflow / "config" / "workflow_config.yaml").write_text(AGENTS + ENDPOINT)
    (workflow / "agents").mkdir()
    (workflow / "agents" / "echo.py").write_text(CODE)


def _stand_ins(case: CliCase, **scripts: str) -> dict[str, str]:
    """Put a shell script per tool first on PATH."""
    bin_dir = case.root / "bin"
    bin_dir.mkdir()
    for tool, script in scripts.items():
        path = bin_dir / tool.replace("_", "-")
        path.write_text(f"#!/bin/sh\n{script}\n")
        path.chmod(0o755)
    return {"PATH": f"{bin_dir}{os.pathsep}{case.env['PATH']}"}


def _deployed_resources(case: CliCase) -> dict | None:
    """The agent's `resources` in the config the deploy saved, once it has any."""
    records = case.home / ".canyonos" / "workflows"
    for path in records.glob("*/alpha*/config/workflow_config.yaml"):
        config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for agent in config.get("agents") or []:
            if agent.get("resources"):
                return agent["resources"]
    return None


def test_deploy_fills_in_the_shared_cpu_and_memory(cli_case: CliCase):
    environment = _change_defaults(cli_case)
    _write_workflow_group(cli_case.cwd, "venv")
    # The deploy saves the agents' resources before it starts these.
    environment |= _stand_ins(
        cli_case, bun="exit 1", redis_server="exit 1", docker="exit 1"
    )

    with contextlib.suppress(ServiceStartError):
        cli_case.services.start(
            "deploy",
            [cli_case.cli, "deploy", "alpha", "--yes", "--detach", "--no-api-key"],
            cwd=cli_case.cwd,
            env={**cli_case.env, **environment},
            ready=lambda _: _deployed_resources(cli_case),
            timeout=60,
        )

    resources = _deployed_resources(cli_case)
    log = (cli_case.artifact_dir / "service-deploy.log").read_text()
    assert resources, log
    assert (resources["cpu"], resources["memory"]) == (OTHER_CPU, OTHER_MEMORY)


def test_serve_starts_the_dashboard_on_the_shared_port(cli_case: CliCase):
    with socket.socket() as probe:
        probe.bind(("0.0.0.0", 0))
        port = probe.getsockname()[1]
    environment = _change_defaults(cli_case, port)
    _write_workflow_group(cli_case.cwd, "docker")
    # A Docker that works but starts nothing, and records the port it is given.
    given = cli_case.root / "web-ports"
    environment |= _stand_ins(
        cli_case,
        docker=f'echo "$CANYONOS_WEB_PORT" >> "{given}"\n'
        'case "$1 $2" in "info "|"compose version") exit 0 ;; esac\nexit 1',
    )

    result = cli_case.run_cli(["serve"], env=environment, timeout=60)

    ports = set(given.read_text().split()) if given.exists() else set()
    assert ports == {str(port)}, result.stdout + result.stderr


def test_core_uses_the_shared_defaults(cli_case: CliCase):
    environment = _change_defaults(cli_case)
    _write_workflow_group(cli_case.cwd, "docker")
    script = cli_case.root / "core_defaults.py"
    script.write_text(CORE_DEFAULTS)

    result = cli_case.run_python(script, str(cli_case.cwd), env=environment, timeout=60)

    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout) == {
        "cpu": OTHER_CPU,
        "memory": OTHER_MEMORY,
        "docker_run": ["--cpus", str(OTHER_CPU), "--memory", f"{OTHER_MEMORY}m"],
        "config_port": OTHER_PORT,
        "manifest_port": OTHER_PORT,
    }
