# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A `CANYONOS_*` variable the CLI can't use is reported like any other invalid input:
its message in the terminal or in the `--json` object, never a Python traceback."""

from __future__ import annotations

import json

import pytest

from .harness import CliCase

# A released CLI, which reports no usage from these tests.
RELEASE = {"CANYONOS_ENV": "", "CANYONOS_USAGE_URL": "off"}
UNKNOWN_ENVIRONMENT = (
    "CANYONOS_ENV=bogus is not a CanyonOS environment. Use one of development, test, "
    "production, or leave it unset for production."
)
DEVELOPMENT_OVERRIDE = (
    "{variable}=local is a development override and must not be set in production. "
    "Unset it (or set it to `prod`), or run with CANYONOS_ENV=development."
)

BAD_VARIABLES = pytest.mark.parametrize(
    ("variables", "message"),
    [
        pytest.param({"CANYONOS_ENV": "bogus"}, UNKNOWN_ENVIRONMENT, id="environment"),
        pytest.param(
            {"CANYONOS_CORE_IMAGE": "local"},
            DEVELOPMENT_OVERRIDE.format(variable="CANYONOS_CORE_IMAGE"),
            id="core-image",
        ),
        pytest.param(
            {"CANYONOS_WEB_IMAGE": "local"},
            DEVELOPMENT_OVERRIDE.format(variable="CANYONOS_WEB_IMAGE"),
            id="web-image",
        ),
        pytest.param(
            {"CANYONOS_ENV": "bogus", "CANYONOS_CORE_IMAGE": "local"},
            UNKNOWN_ENVIRONMENT,
            id="first-of-two",
        ),
    ],
)


@BAD_VARIABLES
def test_a_bad_variable_prints_only_its_message(
    cli_case: CliCase, variables: dict[str, str], message: str
):
    result = cli_case.run_cli(["list"], env={**RELEASE, **variables}, timeout=30)

    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "Traceback" not in output, output
    assert "RuntimeError" not in output, output
    # The terminal may wrap the message.
    shown = " ".join(result.stderr.split())
    assert shown.count(message) == 1, output
    assert "development override" in message or "development override" not in shown
    assert result.stdout.strip() == "", output


@BAD_VARIABLES
def test_a_bad_variable_is_one_json_object(
    cli_case: CliCase, variables: dict[str, str], message: str
):
    result = cli_case.run_cli(
        ["list", "--json"], env={**RELEASE, **variables}, timeout=30
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "Traceback" not in result.stderr, result.stderr
    report = json.loads(result.stdout)
    assert report["ok"] is False, report
    assert report["code"] == "invalid_input", report
    assert report["errors"] == [message], report
