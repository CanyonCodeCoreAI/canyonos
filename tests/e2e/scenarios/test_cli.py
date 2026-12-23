# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos validate` in a workflow folder before anything is deployed: it passes a
clean port, refuses a broken manifest before any image is built, names each key a
retired `type: database` agent gets wrong, warns about agent code that writes inside
the workflow folder without failing, says it checked nothing when there is no
manifest, and runs the same checks inside the core image when the CLI is installed
without CanyonOS Core, as the published one is."""

import shutil

import pytest

from ..harness import REPO_ROOT, canyonos, cli_env, workflow_dir, run
from .break_manifest import MODES, break_manifest, rewrite_manifest

CORE_IMAGE_MODE = "rename"
# What _add_writes gives RiskAgent: a helper it imports that writes to a relative path,
# and, which the check passes, a write to /tmp, a read, a write in a file no agent
# imports and one under `if __name__ == "__main__":`.
REPORT_HELPER = "agents/report.py"
REPORT_HELPER_SOURCE = """import os

REPORTS = "reports"


def save_report(text):
    os.makedirs(REPORTS, exist_ok=True)
    with open(os.path.join(REPORTS, "risk.txt"), "w") as report:
        report.write(text)
"""
REPORT_WRITE_LINES = [7, 8]
RISK_AGENT_WRITES = """

import tempfile as _tempfile

from agents.report import save_report as _save_report


def _scratch(text):
    with open(_tempfile.gettempdir() + "/risk.txt", "w") as scratch:
        scratch.write(text)
    with open("config/prompts.yaml") as prompts:
        return prompts.read()


if __name__ == "__main__":
    open("main.txt", "w").close()
"""


def _validate(recorder, root, cwd, expected_code):
    args = ["validate", *([] if root is None else [str(root)]), "--json"]
    call = canyonos(recorder, args, cwd=cwd, check=False)
    assert call.code == expected_code, call.output
    return call.json()


def _published_cli(recorder, args, cwd):
    """Run `canyonos` from the CLI package alone, built and installed in a throwaway
    environment the way the release installs it, so CanyonOS Core is not importable
    and `canyonos validate` has to run its checks in the core image."""
    argv = [
        "uv",
        "run",
        "--isolated",
        "--no-project",
        "--with",
        str(REPO_ROOT / "packages" / "cli"),
        *args,
    ]
    return run(recorder, argv, cwd=cwd, env=cli_env(), check=False)


def _copy(staged_port, tmp_path):
    broken = tmp_path / "broken" / ".canyon"
    shutil.copytree(staged_port / ".canyon", broken)
    return broken


def _broken_copy(staged_port, tmp_path, mode):
    broken = _copy(staged_port, tmp_path)
    return broken, break_manifest(broken, mode)


def _add_writes(canyon):
    """Give the port's RiskAgent the writes REPORT_HELPER and RISK_AGENT_WRITES describe."""
    (canyon / REPORT_HELPER).write_text(REPORT_HELPER_SOURCE)
    with (canyon / "agents" / "risk_agent.py").open("a") as entrypoint:
        entrypoint.write(RISK_AGENT_WRITES)
    (canyon / "agents" / "unused.py").write_text('open("unused.txt", "w").close()\n')


def _assert_relative_writes(findings):
    assert [
        (finding["code"], finding["level"], finding["path"], finding["line"])
        for finding in findings
    ] == [
        ("CANYON-RELATIVE-WRITE", "warning", REPORT_HELPER, line)
        for line in REPORT_WRITE_LINES
    ], findings
    assert "Read-only file system" in findings[0]["mechanism"], findings


def test_validate_passes_a_clean_port(recorder, staged):
    portfolio = workflow_dir(staged("portfolio"))
    body = _validate(recorder, None, portfolio, 0)
    assert body["errors"] == 0 and body["warnings"] == 0, body
    assert body["findings"] == [], body


@pytest.mark.parametrize("mode", sorted(MODES))
def test_validate_rejects_a_broken_manifest(recorder, staged, tmp_path, mode):
    portfolio = workflow_dir(staged("portfolio"))
    broken, expected = _broken_copy(portfolio, tmp_path, mode)
    findings = _validate(recorder, broken, portfolio, 1)["findings"]
    assert len(findings) == 1, findings
    assert expected in findings[0]["summary"], findings


def test_validate_rejects_a_database_agent(recorder, staged, tmp_path):
    portfolio = workflow_dir(staged("portfolio"))
    broken = _copy(portfolio, tmp_path)
    index = []

    def add_database_agent(manifest):
        index.append(len(manifest["agents"]))
        manifest["agents"].append(
            {
                "name": "StateDB",
                "type": "database",
                "image": "postgres:16-alpine",
                "db_port": 5432,
            }
        )

    rewrite_manifest(broken, add_database_agent)
    findings = _validate(recorder, broken, portfolio, 1)["findings"]
    agent = f"agents[{index[0]}]"
    assert sorted(finding["summary"] for finding in findings) == sorted(
        [
            f"{agent}.entrypoint: is required but missing",
            f"{agent}.type: unknown key 'type'",
            f"{agent}.image: unknown key 'image'",
            f"{agent}.db_port: unknown key 'db_port'",
        ]
    ), findings


def test_validate_warns_about_writes_inside_the_workflow_folder(
    recorder, staged, tmp_path
):
    """A relative path lands in /app, read-only on Kubernetes: validate warns about
    each write to one in code an agent imports, and still exits 0, as the deploy
    still builds."""
    portfolio = workflow_dir(staged("portfolio"))
    canyon = _copy(portfolio, tmp_path)
    _add_writes(canyon)
    body = _validate(recorder, canyon, portfolio, 0)
    assert (body["errors"], body["warnings"]) == (0, 2), body
    assert (body["ok"], body["code"]) == (True, None), body
    _assert_relative_writes(body["findings"])

    text = canyonos(recorder, ["validate", str(canyon)], cwd=portfolio, check=False)
    assert text.code == 0, text.output
    assert (
        f"warning: CANYON-RELATIVE-WRITE  {REPORT_HELPER}:{REPORT_WRITE_LINES[0]}"
        in text.output
    ), text.output
    assert "no errors, 2 warning(s)." in text.output, text.output


def test_validate_says_it_checked_nothing_without_a_manifest(recorder, tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    body = _validate(recorder, empty, tmp_path, 2)
    assert body["errors"] is None and body["warnings"] is None, body
    assert body["findings"] == [], body
    assert "config/workflow_config.yaml not found" in body["error"], body


def test_validate_expands_a_variable_from_the_workflow_env(recorder, staged):
    """Deploy hands the Global Controller the `.env` of the workflow folder, so
    validate has to expand `${VAR}` from that same file, not from one beside
    `.canyon/config`."""
    portfolio = workflow_dir(staged("portfolio"))
    with (portfolio / ".env").open("a") as env:
        env.write("CANYONOS_E2E_AGENTS=agents\n")

    def edit(manifest):
        agent = manifest["agents"][0]
        directory, file = agent["entrypoint"].split("/", 1)
        assert directory == "agents", agent
        agent["entrypoint"] = "${CANYONOS_E2E_AGENTS}/" + file

    rewrite_manifest(portfolio / ".canyon", edit)
    _validate(recorder, None, portfolio, 0)


def test_validate_runs_in_the_core_image_without_core_installed(
    recorder, images, staged, tmp_path
):
    portfolio = workflow_dir(staged("portfolio"))
    core = _published_cli(recorder, ["python", "-c", "import canyonos_core"], tmp_path)
    assert core.code != 0 and "No module named 'canyonos_core'" in core.output, (
        core.output
    )
    clean = _published_cli(recorder, ["canyonos", "validate", "--json"], portfolio)
    assert clean.code == 0, clean.output
    assert clean.json()["findings"] == [], clean.stdout
    broken, expected = _broken_copy(portfolio, tmp_path, CORE_IMAGE_MODE)
    call = _published_cli(
        recorder, ["canyonos", "validate", str(broken), "--json"], portfolio
    )
    assert call.code == 1, call.output
    findings = call.json()["findings"]
    assert len(findings) == 1 and expected in findings[0]["summary"], findings
    writes = _copy(portfolio, tmp_path / "writes")
    _add_writes(writes)
    call = _published_cli(
        recorder, ["canyonos", "validate", str(writes), "--json"], portfolio
    )
    assert call.code == 0, call.output
    _assert_relative_writes(call.json()["findings"])
