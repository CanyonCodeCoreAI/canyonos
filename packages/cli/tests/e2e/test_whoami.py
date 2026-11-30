# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos whoami` through the installed command, with a saved session and a stub
platform in this process standing in for the Canyon Code API."""

from __future__ import annotations

import json
import socket
import subprocess
from datetime import datetime, timedelta, timezone

from canyonos.usage.settings import write_private_json

from .harness import CliCase
from .platform_stub import DEFAULT_ACCOUNT, PlatformStub


def _closed_url() -> str:
    """A URL on 127.0.0.1 where nothing listens."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}"


def _said(result: subprocess.CompletedProcess[str]) -> str:
    return " ".join((result.stdout + result.stderr).split())


def _write_session(
    cli_case: CliCase,
    platform_url: str,
    *,
    expires_in: int = 3600,
    token: str = "t0ken",
) -> None:
    session_file = cli_case.home / ".canyonos" / "session.json"
    session_file.parent.mkdir(parents=True, exist_ok=True)
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
    write_private_json(
        session_file,
        {
            "issuer": "http://127.0.0.1:1/realms/canyonos",
            "client_id": "canyonos-cli",
            "access_token": token,
            "expires_at": expires_at.isoformat(),
            "username": "felipe",
            "platform_url": platform_url,
        },
    )


def test_whoami_prints_the_account(cli_case: CliCase):
    with PlatformStub(issuer="http://unused") as platform:
        _write_session(cli_case, platform.url)
        result = cli_case.run_cli(["whoami"], timeout=30)
    assert result.returncode == 0, _said(result)
    assert "Felipe Augustos <felipe@example.com>" in result.stdout
    assert "Acting in: Individual (personal, owner)" in result.stdout
    assert "Also in:   Canyon Code (team, owner)" in result.stdout
    assert f"signed in through {platform.url}" in result.stdout
    (call,) = [r for r in platform.requests if r.path == "/v1/account/get"]
    assert call.method == "POST"
    assert call.headers["authorization"] == "Bearer t0ken"
    assert call.headers["user-agent"].startswith("canyonos/")
    assert "x-org-id" not in call.headers
    assert json.loads(call.body) == {}


def test_whoami_needs_a_session(cli_case: CliCase):
    result = cli_case.run_cli(["whoami"], timeout=30)
    assert result.returncode == 1, _said(result)
    assert "Not signed in. Run `canyonos login`." in _said(result)


def test_whoami_reports_an_expired_session(cli_case: CliCase):
    _write_session(cli_case, _closed_url(), expires_in=-60)
    result = cli_case.run_cli(["whoami"], timeout=30)
    assert result.returncode == 1, _said(result)
    assert "Your session expired at" in _said(result)
    assert "Run `canyonos login`." in _said(result)
    assert "Could not reach the platform" not in _said(result)


def test_whoami_reports_a_refused_session(cli_case: CliCase):
    refusal = (
        401,
        {"code": "auth.invalid_token", "message": "Invalid or expired token"},
    )
    with PlatformStub(issuer="http://unused", account=refusal) as platform:
        _write_session(cli_case, platform.url)
        result = cli_case.run_cli(["whoami"], timeout=30)
    assert result.returncode == 1, _said(result)
    assert (
        "The platform did not accept your session: Invalid or expired token. "
        "Run `canyonos login`."
    ) in _said(result)


def test_whoami_reports_a_closed_route(cli_case: CliCase):
    with PlatformStub(issuer="http://unused", account=401) as platform:
        _write_session(cli_case, platform.url)
        result = cli_case.run_cli(["whoami"], timeout=30)
    assert result.returncode == 1, _said(result)
    assert f"The platform at {platform.url} answered 401 without saying why." in _said(
        result
    )


def test_whoami_prefers_the_platform_flag(cli_case: CliCase):
    with PlatformStub(issuer="http://unused") as platform:
        _write_session(cli_case, _closed_url())
        result = cli_case.run_cli(
            ["whoami", "--platform-url", platform.url], timeout=30
        )
    assert result.returncode == 0, _said(result)
    assert f"signed in through {platform.url}" in result.stdout
    assert [r.path for r in platform.requests] == ["/v1/account/get"]


def test_whoami_shows_an_account_without_email(cli_case: CliCase):
    account = {**DEFAULT_ACCOUNT, "email": None}
    with PlatformStub(issuer="http://unused", account=account) as platform:
        _write_session(cli_case, platform.url)
        result = cli_case.run_cli(["whoami"], timeout=30)
    assert result.returncode == 0, _said(result)
    assert result.stdout.splitlines()[0] == "Felipe Augustos"
    assert "<" not in result.stdout
