# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos validate` in a workflow folder before anything is deployed: it passes a
clean port, refuses a broken manifest before any image is built, names each key a
retired `type: database` agent gets wrong, warns about agent code that writes inside
the workflow folder without failing, says it checked nothing when there is no
manifest, and runs the same checks inside the core image when the CLI is installed
without CanyonOS Core, as the published one is. It checks each agent's packages: a pin
below CanyonOS's floor, a Bedrock call without boto3 and, in toy mode, two agents
pinning different versions of one package are errors; a git branch, torch without a
GPU and an import no requirement names are warnings, which leave it exiting 0. With
`--packages` it finds a package with no wheel for the image's Python on Linux. An upload
that passes them has every call in its graph, whatever encoding its files are in."""

import shutil
import tarfile

import pytest
import yaml

from ..harness import REPO_ROOT, canyonos, cli_env, workflow_dir, run
from .break_manifest import MODES, break_manifest, rewrite_manifest

CORE_IMAGE_MODE = "rename"
# What _add_writes gives RiskAgent: a helper it imports that writes to relative paths,
# and, which the check passes, writes to /tmp, a read, a write in a file no agent
# imports and one under `if __name__ == "__main__":`.
REPORT_HELPER = "agents/report.py"
REPORT_HELPER_SOURCE = """import os

REPORTS = "reports"


def save_report(text):
    os.makedirs(REPORTS, exist_ok=True)
    with open(os.path.join(REPORTS, "risk.txt"), "w") as report:
        report.write(text)
    with open("reports/latest.txt", "w") as latest:
        latest.write(text)
"""
REPORT_WRITE_LINES = [7, 8, 10]
RISK_AGENT_WRITES = """

import tempfile as _tempfile

from agents.report import save_report as _save_report


def _scratch(text):
    with open(_tempfile.gettempdir() + "/risk.txt", "w") as scratch:
        scratch.write(text)
    with open("/tmp/latest.txt", "w") as latest:
        latest.write(text)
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
    assert (body["errors"], body["warnings"]) == (0, len(REPORT_WRITE_LINES)), body
    assert (body["ok"], body["code"]) == (True, None), body
    _assert_relative_writes(body["findings"])

    text = canyonos(recorder, ["validate", str(canyon)], cwd=portfolio, check=False)
    assert text.code == 0, text.output
    assert (
        f"warning: CANYON-RELATIVE-WRITE  {REPORT_HELPER}:{REPORT_WRITE_LINES[0]}"
        in text.output
    ), text.output
    warnings = f"no errors, {len(REPORT_WRITE_LINES)} warning(s)."
    assert warnings in text.output, text.output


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


def _uploaded_graph(recorder, canyon, workspace):
    """The agent graph the CanyonOS API stores for the workflow at `canyon`: uploaded to
    a workflow group in the new folder `workspace` as the API does it."""
    workspace.mkdir()
    (workspace / "workflow_group.yaml").write_text("target: docker\n")
    archive = workspace / "upload.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for entry in canyon.iterdir():
            tar.add(entry, entry.name)
    command = "python -m canyonos_core.cli put-workflow portfolio --archive"
    argv = ["uv", "run", "--project", str(REPO_ROOT), "--frozen", *command.split()]
    call = run(recorder, [*argv, str(archive)], cwd=workspace, env=cli_env())
    return call.json()["graph"]


@pytest.mark.parametrize(
    "encoding, first_line",
    [
        pytest.param("utf-8-sig", "# é", id="byte-order-mark"),
        pytest.param("latin-1", "# é -*- coding: latin-1 -*-", id="latin-1"),
    ],
)
def test_a_graph_has_the_same_calls_in_any_encoding(
    recorder, staged, tmp_path, encoding, first_line
):
    canyon = _copy(workflow_dir(staged("portfolio")), tmp_path)
    sources = {path: path.read_text("utf-8") for path in canyon.rglob("*.py")}
    for path, source in sources.items():
        path.write_text(f"# é\n{source}", "utf-8")
    expected = _uploaded_graph(recorder, canyon, tmp_path / "utf-8")
    assert expected["calls"] and expected["notes"] == [], expected

    for path, source in sources.items():
        path.write_text(f"{first_line}\n{source}", encoding, errors="replace")
    assert _uploaded_graph(recorder, canyon, tmp_path / encoding) == expected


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


def _requirements(canyon, requirements):
    """Give each agent named in `requirements` that list as its `requirements`."""

    def edit(manifest):
        for agent in manifest["agents"]:
            if agent["name"] in requirements:
                agent["requirements"] = requirements[agent["name"]]

    rewrite_manifest(canyon, edit)


def _found(body):
    return sorted(
        (finding["level"], finding["code"], finding["summary"])
        for finding in body["findings"]
    )


def test_validate_checks_each_agents_packages(recorder, staged, tmp_path):
    portfolio = workflow_dir(staged("portfolio"))
    broken = _copy(portfolio, tmp_path)
    _requirements(
        broken,
        {
            # Drops boto3, which IntentAgent imports to call Bedrock.
            "IntentAgent": ["protobuf<5"],
            "MetricsAgent": [
                "torch",
                "requests @ git+https://github.com/psf/requests@main",
                "google-auth",
            ],
        },
    )
    with (broken / "agents" / "metrics_agent.py").open("a") as source:
        # google-auth installs google.oauth2, though it isn't named for it.
        source.write("\nimport yaml\nfrom google.oauth2 import service_account\n")

    body = _validate(recorder, broken, portfolio, 1)
    assert (body["errors"], body["warnings"]) == (2, 4), body
    assert _found(body) == [
        (
            "error",
            "CANYON-REQUIREMENT-BEDROCK",
            '`IntentAgent` calls Bedrock ("bedrock-runtime"), but its `requirements` '
            "don't install `boto3`",
        ),
        (
            "error",
            "CANYON-REQUIREMENT-FLOOR",
            "`IntentAgent` requires `protobuf<5`, but CanyonOS only supports "
            "`protobuf>=6.31.1`",
        ),
        (
            "warning",
            "CANYON-REQUIREMENT-GIT",
            "`MetricsAgent` installs `requests` from git at `main`, not at a commit",
        ),
        (
            "warning",
            "CANYON-REQUIREMENT-GPU",
            "`MetricsAgent` installs `torch` but asks for no GPU",
        ),
        (
            "warning",
            "CANYON-REQUIREMENT-IMPORT",
            "`IntentAgent` imports `boto3`, which no package in its `requirements` "
            "is named for",
        ),
        (
            "warning",
            "CANYON-REQUIREMENT-IMPORT",
            "`MetricsAgent` imports `yaml`, which no package in its `requirements` "
            "is named for",
        ),
    ], body
    imports = [f for f in body["findings"] if "`yaml`" in f["summary"]]
    assert "Add `pyyaml` to its `requirements`." in imports[0]["mechanism"], imports


def test_validate_exits_0_on_warnings_alone(recorder, staged, tmp_path):
    portfolio = workflow_dir(staged("portfolio"))
    broken = _copy(portfolio, tmp_path)
    _requirements(broken, {"MetricsAgent": ["torch"]})
    body = _validate(recorder, broken, portfolio, 0)
    assert (body["errors"], body["warnings"]) == (0, 1), body


def test_validate_rejects_clashing_versions_in_toy_mode(recorder, staged, tmp_path):
    """Each agent has its own image, so its pins are its own, until toy mode installs
    a workflow's agents' packages together. Validate reads `deploy_mode` from the
    `workflow_group.yaml` the first deploy starts from, in the workflow group folder."""
    group = staged("portfolio")
    portfolio = workflow_dir(group)
    broken = _copy(portfolio, tmp_path)
    _requirements(
        broken,
        {
            "PriceAgent": ["yfinance>=0.2.40,<2.0", "lxml<6.2.1"],
            "MetricsAgent": ["lxml==6.2.1"],
        },
    )
    assert _validate(recorder, broken, portfolio, 0)["findings"] == []

    group_config = group / "workflow_group.yaml"
    config = yaml.safe_load(group_config.read_text())
    group_config.write_text(yaml.safe_dump({**config, "deploy_mode": "toy"}))
    findings = _validate(recorder, broken, portfolio, 1)["findings"]
    assert [(f["code"], f["summary"]) for f in findings] == [
        (
            "CANYON-REQUIREMENT-TOY",
            "`MetricsAgent` requires `lxml==6.2.1`, but `PriceAgent` requires "
            "`lxml<6.2.1`",
        )
    ], findings


def test_validate_packages_finds_a_package_without_wheels(
    recorder, images, staged, tmp_path
):
    """Run as the published CLI runs it, in the core image, which has no uv of its
    own: numpy 1.24.0 has wheels for Python 3.8 to 3.11 only."""
    portfolio = workflow_dir(staged("portfolio"))
    broken = _copy(portfolio, tmp_path)
    (broken / ".python-version").write_text("3.12\n")
    _requirements(broken, {"MetricsAgent": ["numpy==1.24.0"]})
    call = _published_cli(
        recorder,
        ["canyonos", "validate", str(broken), "--json", "--packages"],
        portfolio,
    )
    assert call.code == 1, call.output
    summaries = [
        finding["summary"]
        for finding in call.json()["findings"]
        if finding["code"] == "CANYON-PACKAGES"
    ]
    assert (
        "`MetricsAgent` needs `numpy==1.24.0`, which has no build for Python 3.12 on "
        "Linux x86_64 and arm64"
    ) in summaries, call.stdout
