# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos login` through the installed command against a real Keycloak, started in
Docker with the throwaway `canyonos` realm. `_sign_in` plays the browser: it fills in
Keycloak's sign-in form and follows the redirect back to the CLI."""

from __future__ import annotations

import html
import http.cookiejar
import json
import os
import re
import secrets
import socket
import stat
import subprocess
import urllib.error
import urllib.request
from collections.abc import Iterator
from datetime import datetime
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import jwt
import pexpect
import pytest

from canyonos.platform import DEFAULT_PLATFORM_URL

from .harness import CliCase, OwnedService, ServiceOwner, TerminalProcess
from .platform_stub import PlatformStub

KEYCLOAK_IMAGE = "quay.io/keycloak/keycloak:26.4.5"
REALM_DIR = Path(__file__).parent / "keycloak"
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
AUTHORIZATION_URL = re.compile(r"http://\S+/protocol/openid-connect/auth\?\S+")
LOGIN_FORM = re.compile(r'<form\b[^>]*\bid="kc-form-login"[^>]*>')
FORM_ACTION = re.compile(r'\saction="([^"]+)"')


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _answers_ok(url: str):
    def probe(_service: OwnedService) -> str | None:
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                return url if response.status == 200 else None
        except (OSError, ValueError):
            return None

    return probe


@pytest.fixture(scope="module")
def keycloak(artifact_run_dir: Path) -> Iterator[str]:
    """Run Keycloak with the `canyonos` realm on a free port; yield the realm's
    issuer."""
    port = _free_port()
    name = f"canyonos-e2e-keycloak-{secrets.token_hex(4)}"
    issuer = f"http://127.0.0.1:{port}/realms/canyonos"
    artifact_dir = artifact_run_dir / "keycloak"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["docker", "pull", KEYCLOAK_IMAGE], check=True, timeout=600)
    owner = ServiceOwner(artifact_dir)
    try:
        owner.start(
            "keycloak",
            [
                "docker",
                "run",
                "--rm",
                "--name",
                name,
                "-p",
                f"127.0.0.1:{port}:8080",
                "-e",
                "KC_BOOTSTRAP_ADMIN_USERNAME=bootstrap",
                "-e",
                f"KC_BOOTSTRAP_ADMIN_PASSWORD={secrets.token_hex(16)}",
                "-v",
                f"{REALM_DIR}:/opt/keycloak/data/import:ro",
                KEYCLOAK_IMAGE,
                "start-dev",
                "--import-realm",
            ],
            cwd=artifact_dir,
            env=os.environ,
            ready=_answers_ok(f"{issuer}/.well-known/openid-configuration"),
            timeout=240,
        )
        yield issuer
    finally:
        owner.close()
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)


def _sign_in(url: str, username: str, password: str) -> None:
    """Do what the browser does at the authorization `url`: fill in Keycloak's sign-in
    form, post it and follow the redirect to the CLI's callback."""
    # Keycloak may mark its cookies Secure on 127.0.0.1, a secure context to browsers;
    # cookiejar would otherwise keep them off plain HTTP.
    cookies = http.cookiejar.CookieJar(
        http.cookiejar.DefaultCookiePolicy(secure_protocols=("http", "https"))
    )
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookies))
    with opener.open(url, timeout=30) as response:
        page = response.read().decode()
        page_url = response.url
    form = LOGIN_FORM.search(page)
    assert form, page
    action = FORM_ACTION.search(form.group(0))
    assert action, form.group(0)
    credentials = urlencode(
        {"username": username, "password": password, "credentialId": ""}
    ).encode()
    with opener.open(
        urljoin(page_url, html.unescape(action.group(1))), credentials, timeout=30
    ) as response:
        response.read()


def _authorization_url(terminal_output: str) -> str:
    found = AUTHORIZATION_URL.search(ANSI.sub("", terminal_output))
    assert found, terminal_output
    return found.group(0)


def _said(result: subprocess.CompletedProcess[str]) -> str:
    return " ".join((result.stdout + result.stderr).split())


def _session_file(cli_case: CliCase) -> Path:
    return cli_case.home / ".canyonos" / "session.json"


def _start_login(cli_case: CliCase, issuer: str) -> tuple[TerminalProcess, str]:
    """Spawn `canyonos login` against `issuer` with a browser that does nothing, and
    return the terminal with the sign-in URL it printed."""
    return _spawn_login(cli_case, ["--issuer", issuer, "--client-id", "canyonos-cli"])


def _spawn_login(cli_case: CliCase, args: list[str]) -> tuple[TerminalProcess, str]:
    """Spawn `canyonos login` with `args` and a browser that does nothing, and return
    the terminal with the sign-in URL it printed."""
    cli_case.env["BROWSER"] = "true"
    terminal = cli_case.spawn_cli(["login", *args], timeout=30)
    terminal.child.expect("Waiting for the browser sign-in")
    return terminal, _authorization_url(terminal.child.before)


def _callback(url: str, query: dict[str, str] | None = None) -> int:
    """GET the CLI's callback server the way a browser would; return the HTTP
    status."""
    target = f"{url}?{urlencode(query)}" if query is not None else url
    try:
        with urllib.request.urlopen(target, timeout=10) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def _redirect(authorization_url: str) -> tuple[str, str]:
    """The `redirect_uri` and `state` the CLI put in its sign-in URL."""
    query = parse_qs(urlsplit(authorization_url).query)
    return query["redirect_uri"][0], query["state"][0]


def _assert_failed(terminal: TerminalProcess, cli_case: CliCase, message: str) -> None:
    terminal.child.expect(message)
    terminal.child.expect(pexpect.EOF)
    assert terminal.child.wait() == 1
    assert not _session_file(cli_case).exists()


def _assert_signed_in(terminal: TerminalProcess, cli_case: CliCase) -> Path:
    terminal.child.expect("Logged in as admin")
    terminal.child.expect(pexpect.EOF)
    assert terminal.child.wait() == 0
    session_file = _session_file(cli_case)
    assert _mode(session_file) == 0o600
    return session_file


def test_login_saves_a_keycloak_session(cli_case: CliCase, keycloak: str):
    terminal, url = _start_login(cli_case, keycloak)
    _sign_in(url, "admin", "admin")
    session_file = _assert_signed_in(terminal, cli_case)
    session = json.loads(session_file.read_text())
    assert set(session) == {
        "issuer",
        "client_id",
        "access_token",
        "expires_at",
        "username",
        "platform_url",
    }
    assert session["issuer"] == keycloak
    assert session["client_id"] == "canyonos-cli"
    assert session["username"] == "admin"
    assert session["platform_url"] == DEFAULT_PLATFORM_URL

    jwks = jwt.PyJWKClient(f"{keycloak}/protocol/openid-connect/certs")
    claims = jwt.decode(
        session["access_token"],
        jwks.get_signing_key_from_jwt(session["access_token"]).key,
        algorithms=["RS256"],
        issuer=keycloak,
        options={"verify_aud": False},
    )
    assert claims["azp"] == "canyonos-cli"
    audiences = [claims["aud"]] if isinstance(claims["aud"], str) else claims["aud"]
    assert "platform-api" in audiences
    assert claims["exp"] - claims["iat"] == 3600
    expires = datetime.fromisoformat(session["expires_at"])
    assert expires.tzinfo is not None
    assert abs(expires.timestamp() - claims["exp"]) < 60


def test_login_reports_an_unreachable_issuer(cli_case: CliCase):
    issuer = f"http://127.0.0.1:{_free_port()}/realms/canyonos"
    result = cli_case.run_cli(["login", "--issuer", issuer], timeout=30)
    assert result.returncode == 1, _said(result)
    assert f"Could not reach the sign-in server at {issuer}:" in _said(result)
    assert "openid-connect/auth" not in result.stdout + result.stderr
    assert not _session_file(cli_case).exists()


def test_login_reports_a_keycloak_error(cli_case: CliCase, keycloak: str):
    terminal, url = _start_login(cli_case, keycloak)
    redirect_uri, state = _redirect(url)
    status = _callback(
        redirect_uri,
        {
            "error": "access_denied",
            "error_description": "User cancelled",
            "state": state,
        },
    )
    assert status == HTTPStatus.BAD_REQUEST
    _assert_failed(terminal, cli_case, "Sign-in failed: access_denied: User cancelled")


def test_login_refuses_a_foreign_state(cli_case: CliCase, keycloak: str):
    terminal, url = _start_login(cli_case, keycloak)
    redirect_uri, _state = _redirect(url)
    status = _callback(redirect_uri, {"code": "anything", "state": "not-this-login"})
    assert status == HTTPStatus.BAD_REQUEST
    _assert_failed(terminal, cli_case, "does not belong to this login")


def test_login_ignores_other_paths(cli_case: CliCase, keycloak: str):
    terminal, url = _start_login(cli_case, keycloak)
    redirect_uri, _state = _redirect(url)
    callback = urlsplit(redirect_uri)
    favicon = f"{callback.scheme}://{callback.netloc}/favicon.ico"
    assert _callback(favicon) == HTTPStatus.NOT_FOUND
    _sign_in(url, "admin", "admin")
    _assert_signed_in(terminal, cli_case)


def test_login_cancels_on_ctrl_c(cli_case: CliCase, keycloak: str):
    terminal, _url = _start_login(cli_case, keycloak)
    terminal.child.sendintr()
    terminal.child.expect("Cancelled.")
    terminal.child.expect(pexpect.EOF)
    assert terminal.child.wait() == 130
    assert not _session_file(cli_case).exists()


def test_login_again_replaces_the_session(cli_case: CliCase, keycloak: str):
    tokens = []
    for _attempt in range(2):
        terminal, url = _start_login(cli_case, keycloak)
        _sign_in(url, "admin", "admin")
        session_file = _assert_signed_in(terminal, cli_case)
        tokens.append(json.loads(session_file.read_text())["access_token"])
    assert tokens[0] != tokens[1]
    assert list(session_file.parent.glob(".session.json.*.tmp")) == []


def test_login_discovers_the_platform_sign_in(cli_case: CliCase, keycloak: str):
    with PlatformStub(issuer=keycloak) as platform:
        terminal, url = _spawn_login(cli_case, ["--platform-url", platform.url])
        _sign_in(url, "admin", "admin")
        session_file = _assert_signed_in(terminal, cli_case)
    (config_call,) = [r for r in platform.requests if r.path == "/config"]
    assert config_call.method == "GET"
    assert "authorization" not in config_call.headers
    session = json.loads(session_file.read_text())
    assert session["issuer"] == keycloak
    assert session["client_id"] == "canyonos-cli"
    assert session["platform_url"] == platform.url


def test_login_uses_the_default_client_when_the_platform_names_none(
    cli_case: CliCase, keycloak: str
):
    with PlatformStub(issuer=keycloak, cli_client_id=None) as platform:
        cli_case.env["BROWSER"] = "true"
        terminal = cli_case.spawn_cli(
            ["login", "--platform-url", platform.url], timeout=30
        )
        terminal.child.expect("Waiting for the browser sign-in")
        before_sign_in = terminal.child.before
        assert "names no CLI client; using canyonos-cli." in " ".join(
            ANSI.sub("", before_sign_in).split()
        ), before_sign_in
        _sign_in(_authorization_url(before_sign_in), "admin", "admin")
        session_file = _assert_signed_in(terminal, cli_case)
    assert json.loads(session_file.read_text())["client_id"] == "canyonos-cli"


def test_login_reports_an_unreachable_platform(cli_case: CliCase):
    platform_url = f"http://127.0.0.1:{_free_port()}"
    result = cli_case.run_cli(["login", "--platform-url", platform_url], timeout=30)
    assert result.returncode == 1, _said(result)
    assert f"Could not reach the platform at {platform_url}:" in _said(result)
    assert "openid-connect/auth" not in result.stdout + result.stderr
    assert not _session_file(cli_case).exists()
