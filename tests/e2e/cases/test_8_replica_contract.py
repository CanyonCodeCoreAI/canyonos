# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The replica contract on Docker and venv (replica_contract.py, which
scripts/kind/e2e.sh runs on Kubernetes): every replica's record and the keys around it
in the workflow group's Redis, the env its container or process runs with, and the ID
each call of a new request carries."""

import psutil

from ..fleet import store
from ..harness import docker, result_of
from ..replica_contract import contract, problems
from canyonos_core.controller.utils.replica_identity import AGENT_ENV, UID_ENV
from canyonos_core.reconciler.replicas import process_pid

# The env names whose values the check compares; any other shows only its name.
SHOWN_ENV = [*contract()["llm_gateway_env"], AGENT_ENV, UID_ENV]


def _container_env(recorder):
    """Reads a replica's env from its container: every name, and the value only of
    those the check compares, so no secret of its `.env` lands in the run's traces."""
    is_shown = " ".join(f'(eq (index $p 0) "{name}")' for name in SHOWN_ENV)
    template = (
        '{{range .Config.Env}}{{$p := split . "="}}{{index $p 0}}'
        f"{{{{if or {is_shown}}}}}"
        '={{slice . (len (printf "%s=" (index $p 0)))}}{{end}}{{println}}{{end}}'
    )

    def env_of(record):
        call = docker(
            recorder, ["inspect", "-f", template, record["container_name"]], check=False
        )
        if call.code:
            return None
        return dict(
            (line.split("=", 1) + [""])[:2] for line in call.stdout.splitlines() if line
        )

    return env_of


def _process_env(record):
    """Reads a venv replica's env from its process, shown as `_container_env` shows a
    container's."""
    pid = process_pid(record["container_name"])
    if pid is None:
        return None
    return {
        name: value if name in SHOWN_ENV else ""
        for name, value in psutil.Process(pid).environ().items()
    }


def test_replicas_keep_the_contract(recorder, deployed):
    request_id, _ = result_of(
        recorder, deployed.endpoint, deployed.query, timeout=deployed.workflow.timeout
    )
    found = list(
        problems(
            store(recorder, deployed),
            recorder.target,
            _process_env if recorder.target == "venv" else _container_env(recorder),
            request_id=request_id,
        )
    )
    assert not found, "\n".join(found)
