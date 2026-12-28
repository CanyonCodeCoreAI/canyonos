# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos validate` finds package problems in a workflow before anything is built:
pins below the platform's floors, clashing pins in toy mode and Bedrock calls without
boto3 are errors; a git requirement without a commit, a GPU package on an agent with
no GPU and an import no requirement installs are warnings, which do not fail it. With
`--packages` it resolves each agent's requirements for Linux without building any."""

import pytest
import yaml

from ..harness import canyonos, workflow_dir
from .break_manifest import rewrite_manifest

SHA = "0123456789abcdef0123456789abcdef01234567"


def _validate(recorder, cwd, expected_code, *extra):
    call = canyonos(recorder, ["validate", "--json", *extra], cwd=cwd, check=False)
    assert call.code == expected_code, call.output
    return call.json()


def _set_agents(workflow, changes):
    """Overwrite the named agents' keys in the staged `.canyon` manifest."""

    def edit(manifest):
        for agent_spec in manifest["agents"]:
            agent_spec.update(changes.get(agent_spec["name"], {}))

    rewrite_manifest(workflow / ".canyon", edit)


def _text(finding):
    return f"{finding['summary']}\n{finding.get('mechanism') or ''}"


def _mentioning(body, *words):
    return [
        finding
        for finding in body["findings"]
        if all(word in _text(finding) for word in words)
    ]


def _levels(findings):
    return {finding.get("level") for finding in findings}


@pytest.fixture
def portfolio(staged):
    return workflow_dir(staged("portfolio"))


@pytest.mark.parametrize(
    "pin", ["protobuf<5", "grpcio==1.60.0", "redis==3.0.0"], ids=lambda p: p
)
def test_validate_refuses_a_pin_below_the_platform_floor(recorder, portfolio, pin):
    _set_agents(portfolio, {"MetricsAgent": {"requirements": [pin]}})
    body = _validate(recorder, portfolio, 1)
    package = pin.split("<")[0].split("=")[0]
    found = _mentioning(body, "MetricsAgent", package)
    assert found and _levels(found) == {"error"}, body
    assert body["errors"] >= 1, body


def test_validate_refuses_clashing_pins_only_in_toy_mode(recorder, staged):
    group = staged("portfolio")
    portfolio = workflow_dir(group)
    _set_agents(
        portfolio,
        {
            "MetricsAgent": {"requirements": ["lxml==6.0.0"]},
            "RiskAgent": {"requirements": ["lxml==6.0.1"]},
        },
    )
    separate = _validate(recorder, portfolio, 0)
    assert separate["errors"] == 0 and not _mentioning(separate, "lxml"), separate

    group_config = group / "workflow_group.yaml"
    config = yaml.safe_load(group_config.read_text())
    group_config.write_text(yaml.safe_dump({**config, "deploy_mode": "toy"}))
    together = _validate(recorder, portfolio, 1)
    found = _mentioning(together, "lxml")
    assert found and _levels(found) == {"error"}, together


def test_validate_refuses_bedrock_without_boto3(recorder, portfolio):
    # IntentAgent calls boto3.client("bedrock-runtime").
    _set_agents(portfolio, {"IntentAgent": {"requirements": []}})
    body = _validate(recorder, portfolio, 1)
    errors = [
        finding
        for finding in _mentioning(body, "IntentAgent", "boto3")
        if finding.get("level") == "error"
    ]
    assert errors, body


def test_validate_warns_about_a_git_requirement_without_a_commit(recorder, portfolio):
    _set_agents(
        portfolio,
        {
            "MetricsAgent": {
                "requirements": ["requests @ git+https://github.com/psf/requests@main"]
            },
            "RiskAgent": {
                "requirements": [
                    f"requests @ git+https://github.com/psf/requests@{SHA}"
                ]
            },
        },
    )
    body = _validate(recorder, portfolio, 0)
    assert body["errors"] == 0, body
    found = _mentioning(body, "MetricsAgent", "requests")
    assert found and _levels(found) == {"warning"}, body
    assert not _mentioning(body, "RiskAgent"), body


def test_validate_warns_about_a_gpu_package_on_an_agent_without_a_gpu(
    recorder, portfolio
):
    _set_agents(
        portfolio,
        {
            "MetricsAgent": {"requirements": ["torch"]},
            "RiskAgent": {"requirements": ["tensorflow"]},
        },
    )
    body = _validate(recorder, portfolio, 0)
    assert body["errors"] == 0, body
    for agent, package in (("MetricsAgent", "torch"), ("RiskAgent", "tensorflow")):
        found = _mentioning(body, agent, package)
        assert found and _levels(found) == {"warning"}, body


def test_validate_names_the_package_for_an_import_no_requirement_installs(
    recorder, portfolio
):
    with (portfolio / ".canyon" / "agents" / "metrics_agent.py").open("a") as source:
        source.write("\nfrom PIL import Image\nimport cv2\n")
    body = _validate(recorder, portfolio, 0)
    assert body["errors"] == 0, body
    for name, package in (("PIL", "pillow"), ("cv2", "opencv")):
        found = _mentioning(body, "MetricsAgent", name, package)
        assert found and _levels(found) == {"warning"}, body

    # Once the requirement is there, the import is covered.
    _set_agents(
        portfolio,
        {"MetricsAgent": {"requirements": ["pillow", "opencv-python-headless"]}},
    )
    covered = _validate(recorder, portfolio, 0)
    assert not _mentioning(covered, "MetricsAgent", "PIL"), covered
    assert not _mentioning(covered, "MetricsAgent", "cv2"), covered


def test_validate_packages_resolves_a_clean_port_for_linux(recorder, portfolio):
    body = _validate(recorder, portfolio, 0, "--packages")
    assert body["errors"] == 0, body


def test_validate_packages_finds_a_package_without_a_linux_build(recorder, portfolio):
    """numpy 1.24.0 has wheels for Python 3.8 to 3.11 only."""
    (portfolio / ".canyon" / ".python-version").write_text("3.12\n")
    (portfolio / ".python-version").write_text("3.12\n")
    _set_agents(portfolio, {"MetricsAgent": {"requirements": ["numpy==1.24.0"]}})
    body = _validate(recorder, portfolio, 1, "--packages")
    found = _mentioning(body, "numpy", "3.12", "Linux")
    assert found and _levels(found) == {"error"}, body
