# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos login` through the installed command against a real Keycloak, started in
Docker with the throwaway `canyonos` realm. `_sign_in` plays the browser: it fills in
Keycloak's sign-in form and follows the redirect back to the CLI, or, for the device
flow, confirms the code. Tests use no keychain, so every session's key lands
in `~/.canyonos/session.key`."""

from __future__ import annotations

import html
import http.cookiejar
import json
import os
import re
import secrets
import socket
import subprocess
import urllib.error
import urllib.request
from collections.abc import Iterator
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import jwt
import pexpect
import pytest

from canyonos.platform import DEFAULT_PLATFORM_URL

from .harness import CliCase, OwnedService, ServiceOwner, TerminalProcess
from .platform_stub import PlatformStub
from .session_files import key_file, mode, old_session_file, read_session, session_file

KEYCLOAK_IMAGE = "quay.io/keycloak/keycloak:26.4.5"
REALM_DIR = Path(__file__).parent / "keycloak"
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
AUTHORIZATION_URL = re.compile(r"http://\S+/protocol/openid-connect/auth\?\S+")
DEVICE_URL = re.compile(r"http://\S+/device\?user_code=\S+")
LOGIN_FORM = re.compile(r'<form\b[^>]*\bid="kc-form-login"[^>]*>')
FORM = re.compile(r"<form\b[^>]*>.*?</form>", re.DOTALL)
FIELD = re.compile(r"<(?:input|button)\b[^>]*>")
FORM_ACTION = re.compile(r'\saction="([^"]+)"')
CLIENT_ID = "canyonos-app"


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


def _attribute(tag: str, name: str) -> str | None:
    found = re.search(rf'\s{name}="([^"]*)"', tag)
    return html.unescape(found.group(1)) if found else None


def _page_text(page: str) -> str:
    """A Keycloak page's forms and visible text, for a failure message."""
    text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page)).split())
    return f"{FORM.findall(page)} {text[:1500]}"


def _confirm_device(url: str, username: str, password: str) -> str:
    """Do what a person does on another device at the device-flow `url`: sign in to
    Keycloak, confirm the code and grant the access; return the last page."""
    cookies = http.cookiejar.CookieJar(
        http.cookiejar.DefaultCookiePolicy(secure_protocols=("http", "https"))
    )
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookies))
    user_code = parse_qs(urlsplit(url).query)["user_code"][0]
    with opener.open(url, timeout=30) as response:
        page, page_url = response.read().decode(), response.url
    for _step in range(5):
        forms = FORM.findall(page)
        fields: dict[str, str] = {}
        form = None
        for candidate in forms:
            inputs = FIELD.findall(candidate)
            names = {_attribute(tag, "name") for tag in inputs}
            if "password" in names:
                fields = {
                    "username": username,
                    "password": password,
                    "credentialId": "",
                }
            elif "device_user_code" in names:
                fields = {"device_user_code": user_code}
            elif "accept" in names:
                fields = {
                    _attribute(tag, "name") or "": _attribute(tag, "value") or ""
                    for tag in inputs
                    if _attribute(tag, "type") == "hidden"
                }
                fields["accept"] = "Yes"
            else:
                continue
            form = candidate
            break
        if form is None:
            assert not forms, _page_text(page)
            return page
        action = _attribute(form.split(">", 1)[0], "action")
        assert action, form
        with opener.open(
            urljoin(page_url, action), urlencode(fields).encode(), timeout=30
        ) as response:
            page, page_url = response.read().decode(), response.url
    raise AssertionError(_page_text(page))


def _authorization_url(terminal_output: str) -> str:
    found = AUTHORIZATION_URL.search(ANSI.sub("", terminal_output))
    assert found, terminal_output
    return found.group(0)


def _said(result: subprocess.CompletedProcess[str]) -> str:
    return " ".join((result.stdout + result.stderr).split())


def _start_login(cli_case: CliCase, issuer: str) -> tuple[TerminalProcess, str]:
    """Spawn `canyonos login` against `issuer` with a browser that does nothing, and
    return the terminal with the sign-in URL it printed."""
    return _spawn_login(cli_case, ["--issuer", issuer, "--client-id", CLIENT_ID])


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
    assert not session_file(cli_case.home).exists()


def _assert_signed_in(terminal: TerminalProcess, cli_case: CliCase) -> dict:
    """Check the login succeeded and kept an encrypted session; return its
    plaintext."""
    terminal.child.expect("Logged in as admin")
    terminal.child.expect(pexpect.EOF)
    assert terminal.child.wait() == 0
    assert mode(session_file(cli_case.home)) == 0o600
    assert mode(key_file(cli_case.home)) == 0o600
    assert not old_session_file(cli_case.home).exists()
    return read_session(cli_case.home)


def _assert_keycloak_session(session: dict, keycloak: str, platform_url: str) -> None:
    assert session["apiUrl"] == platform_url
    assert session["issuer"] == keycloak
    assert session["clientId"] == CLIENT_ID
    assert session["tokenUrl"] == f"{keycloak}/protocol/openid-connect/token"
    assert session["revocationUrl"] == f"{keycloak}/protocol/openid-connect/revoke"
    token = session["token"]
    assert token["refresh_token"]
    assert re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z", token["expiry"]
    ), token
    jwks = jwt.PyJWKClient(f"{keycloak}/protocol/openid-connect/certs")
    claims = jwt.decode(
        token["access_token"],
        jwks.get_signing_key_from_jwt(token["access_token"]).key,
        algorithms=["RS256"],
        issuer=keycloak,
        options={"verify_aud": False},
    )
    assert claims["azp"] == CLIENT_ID
    audiences = [claims["aud"]] if isinstance(claims["aud"], str) else claims["aud"]
    assert "platform-api" in audiences
    identity = jwt.decode(session["idToken"], options={"verify_signature": False})
    assert identity["preferred_username"] == "admin"
    assert identity["email"] == "admin@example.com"


def test_login_keeps_an_encrypted_session(cli_case: CliCase, keycloak: str):
    with PlatformStub(issuer=keycloak) as platform:
        terminal, url = _spawn_login(cli_case, ["--platform-url", platform.url])
        _sign_in(url, "admin", "admin")
        session = _assert_signed_in(terminal, cli_case)
    _assert_keycloak_session(session, keycloak, platform.url)
    assert "scope=openid+profile+email" in url


def test_login_with_a_device_code(cli_case: CliCase, keycloak: str):
    with PlatformStub(issuer=keycloak) as platform:
        terminal = cli_case.spawn_cli(
            ["login", "--platform-url", platform.url, "--device", "--json"], timeout=60
        )
        terminal.child.expect("Waiting for the sign-in")
        printed = ANSI.sub("", terminal.child.before)
        found = DEVICE_URL.search(printed)
        assert found, printed
        user_code = parse_qs(urlsplit(found.group(0)).query)["user_code"][0]
        assert user_code in " ".join(printed.split()).replace(found.group(0), "")
        _confirm_device(found.group(0), "admin", "admin")
        session = _assert_signed_in(terminal, cli_case)
    _assert_keycloak_session(session, keycloak, platform.url)


def test_login_reports_an_unreachable_issuer(cli_case: CliCase):
    issuer = f"http://127.0.0.1:{_free_port()}/realms/canyonos"
    result = cli_case.run_cli(["login", "--issuer", issuer], timeout=30)
    assert result.returncode == 1, _said(result)
    assert f"Could not reach the sign-in server at {issuer}:" in _said(result)
    assert "openid-connect/auth" not in result.stdout + result.stderr
    assert not session_file(cli_case.home).exists()


def test_login_uses_the_platform_the_it_file_sets(cli_case: CliCase):
    issuer = f"http://127.0.0.1:{_free_port()}/realms/canyonos"
    with PlatformStub(issuer=issuer) as platform:
        managed = cli_case.home / ".canyonos" / "config.json"
        managed.parent.mkdir(parents=True, exist_ok=True)
        managed.write_text(
            json.dumps({"platform": {"url": platform.url, "locked": True}})
        )
        result = cli_case.run_cli(["login"], timeout=30)
        asked = platform.calls("/config")
    assert result.returncode == 1, _said(result)
    assert len(asked) == 1
    assert f"Could not reach the sign-in server at {issuer}" in _said(result)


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
    assert not session_file(cli_case.home).exists()


def test_login_again_replaces_the_session(cli_case: CliCase, keycloak: str):
    tokens = []
    keys = []
    for _attempt in range(2):
        terminal, url = _start_login(cli_case, keycloak)
        _sign_in(url, "admin", "admin")
        session = _assert_signed_in(terminal, cli_case)
        assert session["apiUrl"] == DEFAULT_PLATFORM_URL
        tokens.append(session["token"]["access_token"])
        keys.append(key_file(cli_case.home).read_bytes())
    assert tokens[0] != tokens[1]
    assert keys[0] == keys[1]
    assert list(session_file(cli_case.home).parent.glob(".session.*.tmp")) == []


def test_login_discovers_the_platform_sign_in(cli_case: CliCase, keycloak: str):
    with PlatformStub(issuer=keycloak) as platform:
        terminal, url = _spawn_login(cli_case, ["--platform-url", platform.url])
        _sign_in(url, "admin", "admin")
        session = _assert_signed_in(terminal, cli_case)
    (config_call,) = platform.calls("/config")
    assert config_call.method == "GET"
    assert "authorization" not in config_call.headers
    assert session["issuer"] == keycloak
    assert session["clientId"] == CLIENT_ID
    assert session["apiUrl"] == platform.url


def test_login_uses_the_default_client_when_the_platform_names_none(
    cli_case: CliCase, keycloak: str
):
    with PlatformStub(issuer=keycloak, app_client_id=None) as platform:
        cli_case.env["BROWSER"] = "true"
        terminal = cli_case.spawn_cli(
            ["login", "--platform-url", platform.url], timeout=30
        )
        terminal.child.expect("Waiting for the browser sign-in")
        before_sign_in = terminal.child.before
        assert "names no app client; using canyonos-app." in " ".join(
            ANSI.sub("", before_sign_in).split()
        ), before_sign_in
        _sign_in(_authorization_url(before_sign_in), "admin", "admin")
        session = _assert_signed_in(terminal, cli_case)
    assert session["clientId"] == CLIENT_ID


def test_login_reports_an_unreachable_platform(cli_case: CliCase):
    platform_url = f"http://127.0.0.1:{_free_port()}"
    result = cli_case.run_cli(
        ["login", "--platform-url", platform_url, "--json"], timeout=30
    )
    assert result.returncode == 1, _said(result)
    assert json.loads(result.stdout)["code"] == "unreachable", result.stdout
    assert f"Could not reach the platform at {platform_url}:" in _said(result)
    assert "openid-connect/auth" not in result.stdout + result.stderr
    assert not session_file(cli_case.home).exists()
