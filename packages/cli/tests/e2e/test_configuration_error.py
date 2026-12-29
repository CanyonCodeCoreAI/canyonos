# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A `CANYONOS_*` variable the CLI refuses fails the installed command with the message
that says how to fix it, in the terminal or as the `--json` object, never a traceback."""

from __future__ import annotations

import json

import pytest

from .harness import CliCase

BAD_ENVIRONMENT = (
    "CANYONOS_ENV=bogus is not a CanyonOS environment. Use one of development, test, "
    "production, or leave it unset for production."
)


def _override_refused(variable: str) -> str:
    return (
        f"{variable}=local is a development override and must not be set in production. "
        "Unset it (or set it to `prod`), or run with CANYONOS_ENV=development."
    )


REFUSED = [
    pytest.param({"CANYONOS_ENV": "bogus"}, BAD_ENVIRONMENT, id="environment"),
    *(
        pytest.param(
            {"CANYONOS_ENV": "", variable: "local"},
            _override_refused(variable),
            id=variable,
        )
        for variable in (
            "CANYONOS_CORE_IMAGE",
            "CANYONOS_API_IMAGE",
            "CANYONOS_WEB_IMAGE",
            "CANYONOS_SKILL_SOURCE",
        )
    ),
    pytest.param(
        {"CANYONOS_ENV": "bogus", "CANYONOS_CORE_IMAGE": "local"},
        BAD_ENVIRONMENT,
        id="the first of two",
    ),
]


@pytest.mark.parametrize(("variables", "message"), REFUSED)
def test_a_refused_variable_shows_only_how_to_fix_it(
    cli_case: CliCase, variables: dict[str, str], message: str
):
    result = cli_case.run_cli(["list"], env=variables)

    assert result.returncode == 1, result.stderr
    assert result.stdout == ""
    assert " ".join(result.stderr.split()) == f"✗ {message}"


@pytest.mark.parametrize(("variables", "message"), REFUSED)
def test_a_refused_variable_with_json_prints_one_object(
    cli_case: CliCase, variables: dict[str, str], message: str
):
    result = cli_case.run_cli(["list", "--json"], env=variables)

    assert result.returncode == 1, result.stderr
    assert "Traceback" not in result.stderr, result.stderr
    assert json.loads(result.stdout) == {
        "ok": False,
        "code": "invalid_input",
        "errors": [message],
    }


def test_a_refused_variable_stops_the_command_before_it_changes_anything(
    cli_case: CliCase,
):
    result = cli_case.run_cli(["new-app"], env={"CANYONOS_ENV": "bogus"})

    assert result.returncode == 1, result.stdout
    assert " ".join(result.stderr.split()) == f"✗ {BAD_ENVIRONMENT}"
    assert list(cli_case.cwd.iterdir()) == []
    assert not (cli_case.home / ".canyonos").exists()


def test_help_still_opens_with_a_refused_variable(cli_case: CliCase):
    result = cli_case.run_cli(["list", "--help"], env={"CANYONOS_ENV": "bogus"})

    assert result.returncode == 0, result.stderr
    assert "usage: canyonos list" in result.stdout
