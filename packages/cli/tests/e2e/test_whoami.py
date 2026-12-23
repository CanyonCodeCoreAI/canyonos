# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos whoami` through the installed command, with a session in the shared
store and a stub platform in this process standing in for the Canyon Code API and
the sign-in server's token endpoint."""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
from http import HTTPStatus
from urllib.parse import parse_qs

from .harness import CliCase
from .platform_stub import DEFAULT_ACCOUNT, PlatformStub
from .session_files import (
    VECTORS,
    key_file,
    mode,
    old_session_file,
    read_session,
    session_file,
    write_session,
)


def _closed_url() -> str:
    """A URL on 127.0.0.1 where nothing listens."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}"


def _said(result: subprocess.CompletedProcess[str]) -> str:
    return " ".join((result.stdout + result.stderr).split())


def test_whoami_prints_the_account(cli_case: CliCase):
    with PlatformStub(issuer="http://unused") as platform:
        write_session(cli_case.home, platform.url)
        result = cli_case.run_cli(["whoami"], timeout=30)
    assert result.returncode == 0, _said(result)
    assert "Felipe Augustos <felipe@example.com>" in result.stdout
    assert "Acting in: Individual (personal, owner)" in result.stdout
    assert "Also in:   Canyon Code (team, owner)" in result.stdout
    assert f"Signed in through {platform.url}" in result.stdout
    assert "Environment: Development (local)" in result.stdout
    assert platform.calls("/token") == []
    (call,) = platform.calls("/v1/account/get")
    assert call.method == "POST"
    assert call.headers["authorization"] == "Bearer t0ken"
    assert call.headers["user-agent"].startswith("canyonos/")
    assert "x-org-id" not in call.headers
    assert json.loads(call.body) == {}


def test_whoami_json_gives_the_account(cli_case: CliCase):
    with PlatformStub(issuer="http://unused") as platform:
        write_session(cli_case.home, platform.url)
        result = cli_case.run_cli(["whoami", "--json"], timeout=30)
    assert result.returncode == 0, _said(result)
    shown = json.loads(result.stdout)
    assert shown["ok"] is True
    assert shown["account"] == DEFAULT_ACCOUNT
    assert (shown["platform"], shown["environment"]) == (platform.url, "local")


def test_whoami_needs_a_session(cli_case: CliCase):
    result = cli_case.run_cli(["whoami"], timeout=30)
    assert result.returncode == 1, _said(result)
    assert "Not signed in. Run `canyonos login`." in _said(result)


def test_whoami_json_says_why_it_failed(cli_case: CliCase):
    signed_out = cli_case.run_cli(["whoami", "--json"], timeout=30)
    write_session(cli_case.home, "http://127.0.0.1:1")
    no_answer = cli_case.run_cli(["whoami", "--json"], timeout=30)

    assert signed_out.returncode == no_answer.returncode == 1, _said(no_answer)
    assert json.loads(signed_out.stdout)["code"] == "not_signed_in"
    assert json.loads(no_answer.stdout)["code"] == "unreachable", _said(no_answer)


def test_whoami_retires_the_old_session_file(cli_case: CliCase):
    old = old_session_file(cli_case.home)
    old.parent.mkdir(mode=0o700)
    old.write_text(
        json.dumps(
            {
                "issuer": "http://127.0.0.1:1/realms/canyonos",
                "client_id": "canyonos-cli",
                "access_token": "t0ken",
                "expires_at": "2030-01-01T00:00:00+00:00",
                "username": "felipe",
                "platform_url": "https://app.canyonos.ai/api",
            }
        )
    )
    result = cli_case.run_cli(["whoami"], timeout=30)
    assert result.returncode == 1, _said(result)
    assert "The old session file was removed; run `canyonos login` again." in _said(
        result
    )
    assert not old.exists()
    again = cli_case.run_cli(["whoami"], timeout=30)
    assert "Not signed in. Run `canyonos login`." in _said(again)


def test_whoami_refreshes_an_expiring_token(cli_case: CliCase):
    with PlatformStub(issuer="http://unused") as platform:
        write_session(
            cli_case.home,
            platform.url,
            expiry_in=5,
            token_url=f"{platform.url}/token",
            extra={"webUrl": "https://app.example"},
        )
        result = cli_case.run_cli(["whoami"], timeout=30)
    assert result.returncode == 0, _said(result)
    (refresh,) = platform.calls("/token")
    assert refresh.headers["content-type"] == "application/x-www-form-urlencoded"
    assert "authorization" not in refresh.headers
    assert parse_qs(refresh.body) == {
        "grant_type": ["refresh_token"],
        "refresh_token": ["r3fresh"],
        "client_id": ["canyonos-app"],
    }
    (call,) = platform.calls("/v1/account/get")
    assert call.headers["authorization"] == "Bearer fr3sh"
    saved = read_session(cli_case.home)
    assert saved["token"]["access_token"] == "fr3sh"
    assert saved["token"]["refresh_token"] == "r3fresh"
    assert saved["apiUrl"] == platform.url
    assert saved["webUrl"] == "https://app.example"
    assert mode(session_file(cli_case.home)) == 0o600


def test_whoami_reports_an_ended_session(cli_case: CliCase):
    ended = (400, {"error": "invalid_grant", "error_description": "Session not active"})
    with PlatformStub(issuer="http://unused", tokens=ended) as platform:
        write_session(
            cli_case.home,
            platform.url,
            expiry_in=-60,
            token_url=f"{platform.url}/token",
        )
        result = cli_case.run_cli(["whoami"], timeout=30)
    assert result.returncode == 1, _said(result)
    assert "Your session has ended. Run `canyonos login`." in _said(result)
    assert platform.calls("/v1/account/get") == []
    assert not session_file(cli_case.home).exists()
    assert key_file(cli_case.home).exists()


def test_whoami_keeps_the_session_when_refresh_cannot_reach_keycloak(
    cli_case: CliCase,
):
    token_url = f"{_closed_url()}/token"
    with PlatformStub(issuer="http://unused") as platform:
        write_session(cli_case.home, platform.url, expiry_in=-60, token_url=token_url)
        before = session_file(cli_case.home).read_bytes()
        result = cli_case.run_cli(["whoami"], timeout=30)
    assert result.returncode == 1, _said(result)
    assert f"Could not refresh the session at {token_url}" in _said(result)
    assert platform.calls("/v1/account/get") == []
    assert session_file(cli_case.home).read_bytes() == before


def test_whoami_reads_a_session_the_desktop_app_wrote(cli_case: CliCase):
    session_dir = cli_case.home / ".canyonos"
    session_dir.mkdir(mode=0o700)
    for name in ("session.enc", "session.key"):
        shutil.copy(VECTORS / "from-desktop" / name, session_dir / name)
    with PlatformStub(issuer="http://unused") as platform:
        result = cli_case.run_cli(
            ["whoami", "--platform-url", platform.url], timeout=30
        )
    assert result.returncode == 1, _said(result)
    assert (
        f"The saved session is for https://platform.example/api, not {platform.url}. "
        f"Run `canyonos login --platform-url {platform.url}`."
    ) in _said(result)
    assert platform.requests == []


def test_whoami_reports_a_refused_session(cli_case: CliCase):
    refusal = (
        401,
        {"error": "auth.invalid_token", "message": "Invalid or expired token"},
    )
    with PlatformStub(issuer="http://unused", account=refusal) as platform:
        write_session(cli_case.home, platform.url)
        result = cli_case.run_cli(["whoami"], timeout=30)
    assert result.returncode == 1, _said(result)
    assert (
        "The platform did not accept your session: Invalid or expired token. "
        "Run `canyonos login`."
    ) in _said(result)


def test_whoami_reports_a_closed_route(cli_case: CliCase):
    with PlatformStub(issuer="http://unused", account=401) as platform:
        write_session(cli_case.home, platform.url)
        result = cli_case.run_cli(["whoami"], timeout=30)
    assert result.returncode == 1, _said(result)
    assert f"The platform at {platform.url} answered 401 without saying why." in _said(
        result
    )


def test_whoami_prefers_the_platform_flag(cli_case: CliCase):
    with PlatformStub(issuer="http://unused") as platform:
        write_session(cli_case.home, platform.url)
        spelled_otherwise = platform.url.replace("http://", "HTTP://") + "/"
        result = cli_case.run_cli(
            ["whoami", "--platform-url", spelled_otherwise], timeout=30
        )
    assert result.returncode == 0, _said(result)
    assert [r.path for r in platform.requests] == ["/v1/account/get"]


def test_whoami_shows_an_account_without_email(cli_case: CliCase):
    account = {**DEFAULT_ACCOUNT, "email": None}
    with PlatformStub(issuer="http://unused", account=account) as platform:
        write_session(cli_case.home, platform.url)
        result = cli_case.run_cli(["whoami"], timeout=30)
    assert result.returncode == 0, _said(result)
    assert result.stdout.splitlines()[0] == "Felipe Augustos"
    assert "<" not in result.stdout


def test_whoami_names_the_cli_and_shows_the_platforms_advice_to_update(
    cli_case: CliCase,
):
    warning = "A newer version of the canyonos CLI is available. Run canyonos upgrade."
    with PlatformStub(issuer="http://unused", client_warning=warning) as platform:
        write_session(cli_case.home, platform.url)
        result = cli_case.run_cli(["whoami"], timeout=30)
        sent = platform.calls("/v1/account/get")[0].headers
    assert result.returncode == 0, _said(result)
    assert sent["x-client"].startswith("canyonos-cli/")
    assert warning in _said(result)


def test_whoami_says_how_to_update_a_cli_the_platform_refuses(cli_case: CliCase):
    too_old = (
        HTTPStatus.UPGRADE_REQUIRED,
        {
            "error": "client.too_old",
            "message": "Update the canyonos CLI to 9.0.0 or later. Run canyonos upgrade.",
        },
    )
    with PlatformStub(issuer="http://unused", account=too_old) as platform:
        write_session(cli_case.home, platform.url)
        result = cli_case.run_cli(["whoami"], timeout=30)
    assert result.returncode == 1, _said(result)
    assert "Update the canyonos CLI to 9.0.0 or later. Run canyonos upgrade." in _said(
        result
    )
