# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos context` and its old names `contexts` and `select-context` where they
need no CanyonOS desktop app, through the installed command. CANYONOS_APP names no
program, so the CLI finds no app."""

from __future__ import annotations

import json
import subprocess

from .harness import CliCase

NO_APP = "Install the CanyonOS desktop app to deploy to other environments."


def _said(result: subprocess.CompletedProcess[str]) -> str:
    return " ".join((result.stdout + result.stderr).split())


def _no_app(case: CliCase) -> None:
    case.env["CANYONOS_APP"] = str(case.root / "missing" / "canyonos-app")


def test_context_without_the_app_lists_only_development(cli_case: CliCase):
    _no_app(cli_case)

    result = cli_case.run_cli(["context", "--json"])

    assert result.returncode == 0, _said(result)
    assert json.loads(result.stdout) == {
        "environments": [
            {"name": "local", "label": "Development", "kind": "local", "selected": True}
        ],
        "selected": "local",
    }


def test_context_set_without_the_app_fails(cli_case: CliCase):
    _no_app(cli_case)

    result = cli_case.run_cli(["context", "--set-env", "stage"])

    assert result.returncode == 1, _said(result)
    assert NO_APP in _said(result)
    assert not (cli_case.home / ".canyonos" / "context.json").exists()


def test_old_names_contexts_and_select_context_still_work(cli_case: CliCase):
    _no_app(cli_case)

    listed = cli_case.run_cli(["contexts", "--json"])
    unnamed = cli_case.run_cli(["select-context"])

    assert listed.returncode == 0, _said(listed)
    assert json.loads(listed.stdout)["selected"] == "local"
    assert unnamed.returncode == 1, _said(unnamed)
    assert "Name the workflow group to select" in _said(unnamed)


def test_context_delete_refuses_development(cli_case: CliCase):
    result = cli_case.run_cli(["context", "--delete", "local", "--yes"])

    assert result.returncode == 1, _said(result)
    assert "Development is this machine. It can't be deleted." in _said(result)


def test_context_delete_does_not_mix_with_set(cli_case: CliCase):
    result = cli_case.run_cli(["context", "--delete", "stage", "--set-env", "stage-2"])

    assert result.returncode == 1, _said(result)
    assert (
        "--delete can't be combined with --set-env, --set-group or --clear."
        in _said(result)
    )


def test_upload_on_development_is_refused(cli_case: CliCase):
    result = cli_case.run_cli(["deploy", "--upload"])

    assert result.returncode == 1, _said(result)
    assert "--upload only works with an environment" in _said(result)
