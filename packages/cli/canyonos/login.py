# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos login`: sign in to the Canyon Code platform in the browser. The CLI asks
the sign-in server, through OpenID Connect, for an authorization code with PKCE,
receives it on a one-off server on 127.0.0.1, trades it for an access token and keeps
that token in `~/.canyonos/session.json`. The sign-in server and client come from the
platform's `/config` unless `--issuer` names them. There is no refresh token: once it
expires, log in again.
"""

import base64
import contextlib
import hashlib
import http.client
import json
import os
import queue
import secrets
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

import jwt

from canyonos import ui
from canyonos.env import VERSION
from canyonos.platform import PlatformError, fetch_config, platform_url
from canyonos.usage.settings import write_private_json

DEFAULT_ISSUER = "https://auth.canyonos.ai/realms/canyonos"
DEFAULT_CLIENT_ID = "canyonos-cli"
ISSUER_ENV = "CANYONOS_LOGIN_ISSUER"
CLIENT_ID_ENV = "CANYONOS_LOGIN_CLIENT_ID"
REQUEST_TIMEOUT_SECONDS = 10
SIGN_IN_TIMEOUT_SECONDS = 5 * 60
ANSWER_POLL_SECONDS = 0.5
CALLBACK_PATH = "/callback"
SIGNED_IN_PAGE = "Signed in to CanyonOS. You can close this tab."
FAILED_PAGE = "Sign-in failed. Return to the terminal."
RUN_AGAIN = "Run `canyonos login` again."
_CONFIGURATION_KEYS = ("issuer", "authorization_endpoint", "token_endpoint")
_SESSION_KEYS = (
    "issuer",
    "client_id",
    "access_token",
    "expires_at",
    "username",
    "platform_url",
)


def session_path() -> Path:
    """Where `canyonos login` keeps the signed-in session."""
    return Path.home() / ".canyonos" / "session.json"


@dataclass(frozen=True)
class Session:
    """The signed-in session `canyonos login` saved."""

    issuer: str
    client_id: str
    access_token: str
    expires_at: datetime
    username: str
    platform_url: str


def load_session() -> Session | None:
    """The saved session, or None when nobody has logged in."""
    path = session_path()
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise RuntimeError(
            f"Could not read the session in {path}: {error}. {RUN_AGAIN}"
        ) from error
    incomplete = RuntimeError(f"The session in {path} is incomplete. {RUN_AGAIN}")
    if not isinstance(saved, dict) or not all(
        isinstance(saved.get(key), str) for key in _SESSION_KEYS
    ):
        raise incomplete
    try:
        expires_at = datetime.fromisoformat(saved["expires_at"])
    except ValueError as error:
        raise incomplete from error
    if expires_at.tzinfo is None:
        raise incomplete
    return Session(
        issuer=saved["issuer"],
        client_id=saved["client_id"],
        access_token=saved["access_token"],
        expires_at=expires_at,
        username=saved["username"],
        platform_url=saved["platform_url"],
    )


class _SignInFailed(Exception):
    """A sign-in step failed; the message says why, for the terminal."""


def _failure(error: str, description: str | None) -> str:
    if description:
        return f"Sign-in failed: {error}: {description}"
    return f"Sign-in failed: {error}"


def _unreachable(issuer: str, error: Exception) -> _SignInFailed:
    if isinstance(error, urllib.error.HTTPError):
        reason = f"HTTP {error.code} {error.reason}"
    elif isinstance(error, urllib.error.URLError):
        reason = str(error.reason)
    else:
        reason = str(error)
    return _SignInFailed(f"Could not reach the sign-in server at {issuer}: {reason}")


def _request(url: str, form: dict | None = None) -> urllib.request.Request:
    return urllib.request.Request(
        url,
        data=urlencode(form).encode() if form is not None else None,
        headers={"Accept": "application/json", "User-Agent": f"canyonos/{VERSION}"},
    )


def _discover(issuer: str) -> tuple[str, str]:
    """Read the authorization and token endpoints from the issuer's OpenID
    configuration."""
    url = f"{issuer}/.well-known/openid-configuration"
    try:
        with urllib.request.urlopen(
            _request(url), timeout=REQUEST_TIMEOUT_SECONDS
        ) as response:
            configuration = json.load(response)
    except (OSError, http.client.HTTPException, ValueError) as error:
        raise _unreachable(issuer, error) from error
    if not isinstance(configuration, dict) or not all(
        isinstance(configuration.get(key), str) for key in _CONFIGURATION_KEYS
    ):
        raise _unreachable(issuer, ValueError(f"no OpenID configuration at {url}"))
    if configuration["issuer"].rstrip("/") != issuer.rstrip("/"):
        raise _SignInFailed(
            f"The sign-in server at {issuer} reports itself as "
            f"{configuration['issuer']}."
        )
    return configuration["authorization_endpoint"], configuration["token_endpoint"]


def _pkce_pair() -> tuple[str, str]:
    """A PKCE code verifier and its S256 challenge."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


class _CallbackServer(ThreadingHTTPServer):
    """Listens on a free port of 127.0.0.1 for the browser's return from the sign-in
    server, and puts each answer's query parameters on `answers`."""

    def __init__(self, state: str):
        super().__init__(("127.0.0.1", 0), _CallbackHandler)
        self.state = state
        self.answers: queue.Queue[dict[str, str]] = queue.Queue()

    @property
    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}{CALLBACK_PATH}"


class _CallbackHandler(BaseHTTPRequestHandler):
    server: _CallbackServer

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path != CALLBACK_PATH:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        answer = dict(parse_qsl(url.query))
        signed_in = "code" in answer and answer.get("state") == self.server.state
        # The page goes out before the answer: once it is on the queue the CLI may
        # shut down and exit, and the browser would be left without a reply.
        if signed_in:
            self._show(HTTPStatus.OK, SIGNED_IN_PAGE)
        else:
            self._show(HTTPStatus.BAD_REQUEST, FAILED_PAGE)
        self.server.answers.put(answer)

    def _show(self, status: HTTPStatus, message: str) -> None:
        body = (
            '<!doctype html><html><head><meta charset="utf-8"><title>CanyonOS</title>'
            f"</head><body><p>{message}</p></body></html>"
        ).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        """Keep the browser's requests out of the terminal."""


def _open_browser(url: str) -> None:
    ui.say(
        "Opening the browser to sign in. If it does not open, go to this URL in a "
        "browser on this machine:"
    )
    ui.command(url)
    ui.say("Waiting for the browser sign-in…")
    with contextlib.suppress(webbrowser.Error):
        webbrowser.open(url)


def _next_answer(server: _CallbackServer) -> dict[str, str]:
    # A long blocking get() ignores Ctrl+C on Windows until it returns: short waits
    # let the signal through between them.
    deadline = time.monotonic() + SIGN_IN_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        with contextlib.suppress(queue.Empty):
            return server.answers.get(timeout=ANSWER_POLL_SECONDS)
    raise _SignInFailed(
        f"No sign-in after {SIGN_IN_TIMEOUT_SECONDS // 60} minutes. {RUN_AGAIN}"
    )


def _wait_for_code(server: _CallbackServer) -> str:
    answer = _next_answer(server)
    if answer.get("state") != server.state:
        raise _SignInFailed(
            f"The browser's answer does not belong to this login. {RUN_AGAIN}"
        )
    if "error" in answer or "code" not in answer:
        raise _SignInFailed(
            _failure(answer.get("error", "no code"), answer.get("error_description"))
        )
    return answer["code"]


def _refusal(error: urllib.error.HTTPError) -> dict:
    try:
        body = json.load(error)
    except (OSError, http.client.HTTPException, ValueError):
        return {}
    return body if isinstance(body, dict) else {}


def _exchange(issuer: str, token_endpoint: str, form: dict) -> tuple[str, int]:
    """Trade the authorization code in `form` for an access token and its lifetime in
    seconds."""
    try:
        with urllib.request.urlopen(
            _request(token_endpoint, form), timeout=REQUEST_TIMEOUT_SECONDS
        ) as response:
            tokens = json.load(response)
    except urllib.error.HTTPError as error:
        refusal = _refusal(error)
        raise _SignInFailed(
            _failure(
                refusal.get("error") or f"HTTP {error.code}",
                refusal.get("error_description"),
            )
        ) from error
    except (OSError, http.client.HTTPException, ValueError) as error:
        raise _unreachable(issuer, error) from error
    if (
        not isinstance(tokens, dict)
        or not isinstance(tokens.get("access_token"), str)
        or not isinstance(tokens.get("expires_in"), int)
    ):
        raise _SignInFailed(
            _failure("invalid_response", "the token endpoint sent no access token")
        )
    return tokens["access_token"], tokens["expires_in"]


def _username(access_token: str) -> str:
    """Who the token is for, to show: it is read without checking the signature."""
    try:
        claims = jwt.decode(access_token, options={"verify_signature": False})
    except jwt.PyJWTError as error:
        raise _SignInFailed(_failure("invalid_token", str(error))) from error
    username = claims.get("preferred_username") or claims.get("sub")
    if not isinstance(username, str):
        raise _SignInFailed(_failure("invalid_token", "the token names no user"))
    return username


def _sign_in(issuer: str, client_id: str, platform: str) -> tuple[str, datetime]:
    """Run the browser sign-in and save the session; return who signed in and when the
    session expires."""
    authorization_endpoint, token_endpoint = _discover(issuer)
    verifier, challenge = _pkce_pair()
    server = _CallbackServer(secrets.token_urlsafe(24))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        query = urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": server.redirect_uri,
                "scope": "openid",
                "state": server.state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        _open_browser(f"{authorization_endpoint}?{query}")
        code = _wait_for_code(server)
    finally:
        server.shutdown()
        server.server_close()

    access_token, expires_in = _exchange(
        issuer,
        token_endpoint,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": server.redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
    username = _username(access_token)

    path = session_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_private_json(
            path,
            {
                "issuer": issuer,
                "client_id": client_id,
                "access_token": access_token,
                "expires_at": expires_at.isoformat(),
                "username": username,
                "platform_url": platform,
            },
        )
    except OSError as error:
        raise _SignInFailed(f"Could not save the session to {path}: {error}") from error
    return username, expires_at


def run_login(issuer: str | None, client_id: str | None, platform: str | None) -> bool:
    """Sign in for `canyonos login` to `platform`, or the environment's, or the default.
    The sign-in server is `issuer` (or the environment's) when given, else the one the
    platform's `/config` names; the client is `client_id` (or the environment's), else
    the platform's, else the default. Return whether it signed in; a failure shows why
    and saves nothing."""
    platform = platform_url(platform)
    issuer = issuer or os.environ.get(ISSUER_ENV)
    client_id = client_id or os.environ.get(CLIENT_ID_ENV)
    if not issuer:
        try:
            config = fetch_config(platform)
        except PlatformError as error:
            ui.fail(str(error))
            return False
        issuer = config.issuer
        if not client_id and config.cli_client_id:
            client_id = config.cli_client_id
        elif not client_id:
            ui.note(
                f"The platform at {platform} names no CLI client; "
                f"using {DEFAULT_CLIENT_ID}."
            )
    issuer = issuer.rstrip("/")
    client_id = client_id or DEFAULT_CLIENT_ID
    try:
        username, expires_at = _sign_in(issuer, client_id, platform)
    except _SignInFailed as failure:
        ui.fail(failure)
        return False
    ui.ok(f"Logged in as {username}, until {expires_at.astimezone():%H:%M}.")
    ui.note(f"Session saved to {session_path()}.")
    return True
