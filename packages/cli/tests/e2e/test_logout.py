# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos logout` through the installed command, with a session in the shared store
and a stub standing in for the sign-in server's revocation endpoint."""

from __future__ import annotations

import socket
import subprocess
from urllib.parse import parse_qs

from .harness import CliCase
from .platform_stub import PlatformStub
from .session_files import key_file, session_file, write_session


def _closed_url() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}"


def _said(result: subprocess.CompletedProcess[str]) -> str:
    return " ".join((result.stdout + result.stderr).split())


def test_logout_revokes_and_forgets(cli_case: CliCase):
    with PlatformStub(issuer="http://unused") as platform:
        write_session(
            cli_case.home, platform.url, revocation_url=f"{platform.url}/revoke"
        )
        result = cli_case.run_cli(["logout"], timeout=30)
    assert result.returncode == 0, _said(result)
    assert "Signed out." in _said(result)
    (revocation,) = platform.calls("/revoke")
    assert revocation.method == "POST"
    assert "authorization" not in revocation.headers
    assert parse_qs(revocation.body) == {
        "client_id": ["canyonos-app"],
        "token": ["r3fresh"],
        "token_type_hint": ["refresh_token"],
    }
    assert not session_file(cli_case.home).exists()
    assert key_file(cli_case.home).exists()
    after = cli_case.run_cli(["whoami"], timeout=30)
    assert after.returncode == 1, _said(after)
    assert "Not signed in. Run `canyonos login`." in _said(after)


def test_logout_without_a_session_is_fine(cli_case: CliCase):
    result = cli_case.run_cli(["logout"], timeout=30)
    assert result.returncode == 0, _said(result)
    assert "Not signed in." in _said(result)


def test_logout_forgets_even_when_revocation_fails(cli_case: CliCase):
    write_session(
        cli_case.home, "http://unused", revocation_url=f"{_closed_url()}/revoke"
    )
    result = cli_case.run_cli(["logout"], timeout=30)
    assert result.returncode == 0, _said(result)
    assert "Signed out." in _said(result)
    assert not session_file(cli_case.home).exists()
