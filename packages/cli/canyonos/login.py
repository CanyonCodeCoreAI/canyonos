# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos login`: sign in to the Canyon Code platform. In the browser, the CLI asks
the sign-in server, through OpenID Connect, for an authorization code with PKCE,
receives it on a one-off server on 127.0.0.1 and trades it for tokens; with
`--device`, it shows a code to confirm on another device (RFC 8628) and polls for the
tokens. Either way it keeps them in the session it shares with the CanyonOS desktop
app (`session.py`), as the platform's app client, so signing in to one signs in to
both. The sign-in server and client come from the platform's `/config` unless
`--issuer` names them.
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
from urllib.parse import parse_qsl, urlencode, urlsplit

from canyonos import session as session_store
from canyonos import ui
from canyonos.env import VERSION
from canyonos.platform import PlatformError, fetch_config, platform_url

DEFAULT_ISSUER = "https://auth.canyonos.ai/realms/canyonos"
DEFAULT_CLIENT_ID = "canyonos-app"
ISSUER_ENV = "CANYONOS_LOGIN_ISSUER"
CLIENT_ID_ENV = "CANYONOS_LOGIN_CLIENT_ID"
REQUEST_TIMEOUT_SECONDS = 10
SIGN_IN_TIMEOUT_SECONDS = 5 * 60
DEVICE_TIMEOUT_SECONDS = 10 * 60
DEVICE_POLL_SECONDS = 5
DEVICE_SLOW_DOWN_SECONDS = 5
ANSWER_POLL_SECONDS = 0.5
CALLBACK_PATH = "/callback"
SCOPE = "openid profile email"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
SIGNED_IN_PAGE = "Signed in to CanyonOS. You can close this tab."
FAILED_PAGE = "Sign-in failed. Return to the terminal."
RUN_AGAIN = "Run `canyonos login` again."
_CONFIGURATION_KEYS = ("issuer", "authorization_endpoint", "token_endpoint")


@dataclass(frozen=True)
class _Endpoints:
    """The sign-in server's endpoints, from its OpenID configuration."""

    authorization: str
    token: str
    device: str | None
    revocation: str | None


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


def _discover(issuer: str) -> _Endpoints:
    """Read the sign-in endpoints from the issuer's OpenID configuration."""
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
    device = configuration.get("device_authorization_endpoint")
    revocation = configuration.get("revocation_endpoint")
    return _Endpoints(
        authorization=configuration["authorization_endpoint"],
        token=configuration["token_endpoint"],
        device=device if isinstance(device, str) and device else None,
        revocation=revocation if isinstance(revocation, str) and revocation else None,
    )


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


def _post(issuer: str, url: str, form: dict) -> dict:
    """POST `form` to the sign-in server at `url` and return its JSON answer. A refusal
    raises `_Refused` with the server's error code."""
    try:
        with urllib.request.urlopen(
            _request(url, form), timeout=REQUEST_TIMEOUT_SECONDS
        ) as response:
            answer = json.load(response)
    except urllib.error.HTTPError as error:
        refusal = _refusal(error)
        raise _Refused(
            refusal.get("error") or f"HTTP {error.code}",
            refusal.get("error_description"),
        ) from error
    except (OSError, http.client.HTTPException, ValueError) as error:
        raise _unreachable(issuer, error) from error
    if not isinstance(answer, dict):
        raise _SignInFailed(_failure("invalid_response", f"{url} sent no JSON object"))
    return answer


class _Refused(_SignInFailed):
    """The sign-in server refused a request with an OAuth error code."""

    def __init__(self, error: str, description: str | None):
        super().__init__(_failure(error, description))
        self.error = error


def _tokens(issuer: str, token_endpoint: str, form: dict) -> dict:
    """Trade the grant in `form` for the server's tokens."""
    tokens = _post(issuer, token_endpoint, form)
    if not isinstance(tokens.get("access_token"), str) or not tokens["access_token"]:
        raise _SignInFailed(
            _failure("invalid_response", "the token endpoint sent no access token")
        )
    return tokens


def _browser_tokens(issuer: str, client_id: str, endpoints: _Endpoints) -> dict:
    """Run the browser sign-in and return the tokens."""
    verifier, challenge = _pkce_pair()
    server = _CallbackServer(secrets.token_urlsafe(24))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        query = urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": server.redirect_uri,
                "scope": SCOPE,
                "state": server.state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        _open_browser(f"{endpoints.authorization}?{query}")
        code = _wait_for_code(server)
    finally:
        server.shutdown()
        server.server_close()
    return _tokens(
        issuer,
        endpoints.token,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": server.redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )


def _show_device_code(authorization: dict) -> None:
    complete = authorization.get("verification_uri_complete")
    user_code = authorization["user_code"]
    ui.say("Open this URL in a browser on any device to sign in:")
    if isinstance(complete, str) and complete:
        ui.command(complete)
        ui.say(f"It shows the code {user_code}.")
    else:
        ui.command(authorization["verification_uri"])
        ui.say(f"and enter the code {user_code}.")
    ui.say("Waiting for the sign-in on the other device…")


def _device_tokens(issuer: str, client_id: str, endpoints: _Endpoints) -> dict:
    """Run the device sign-in (RFC 8628) and return the tokens. Keycloak holds the
    device flow to the client's PKCE setting too, so it carries a challenge."""
    if endpoints.device is None:
        raise _SignInFailed(
            f"The sign-in server at {issuer} does not offer sign-in with a code; "
            "sign in with the browser instead (without --device)."
        )
    verifier, challenge = _pkce_pair()
    authorization = _post(
        issuer,
        endpoints.device,
        {
            "client_id": client_id,
            "scope": SCOPE,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
    )
    if not all(
        isinstance(authorization.get(key), str)
        for key in ("device_code", "user_code", "verification_uri")
    ):
        raise _SignInFailed(
            _failure("invalid_response", "the device endpoint sent no code")
        )
    _show_device_code(authorization)
    interval = authorization.get("interval")
    interval = interval if isinstance(interval, int) and interval > 0 else None
    interval = interval or DEVICE_POLL_SECONDS
    expires_in = authorization.get("expires_in")
    lifetime = (
        min(expires_in, DEVICE_TIMEOUT_SECONDS)
        if isinstance(expires_in, int) and expires_in > 0
        else DEVICE_TIMEOUT_SECONDS
    )
    deadline = time.monotonic() + lifetime
    form = {
        "grant_type": DEVICE_GRANT,
        "device_code": authorization["device_code"],
        "client_id": client_id,
        "code_verifier": verifier,
    }
    while time.monotonic() < deadline:
        time.sleep(interval)
        try:
            return _tokens(issuer, endpoints.token, form)
        except _Refused as refusal:
            if refusal.error == "slow_down":
                interval += DEVICE_SLOW_DOWN_SECONDS
            elif refusal.error != "authorization_pending":
                raise
    raise _SignInFailed(f"No sign-in after {lifetime // 60} minutes. {RUN_AGAIN}")


def _session(
    platform: str, issuer: str, client_id: str, endpoints: _Endpoints, tokens: dict
) -> session_store.Session:
    """The shared session for `tokens`, with the fields the desktop app's Go
    `oauth2.Token` keeps."""
    token: dict = {
        "access_token": tokens["access_token"],
        "token_type": tokens.get("token_type") or "Bearer",
    }
    if isinstance(tokens.get("refresh_token"), str) and tokens["refresh_token"]:
        token["refresh_token"] = tokens["refresh_token"]
    expires_in = tokens.get("expires_in")
    if isinstance(expires_in, int) and expires_in > 0:
        expiry = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
        token["expiry"] = expiry.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        token["expires_in"] = expires_in
    else:
        token["expiry"] = "0001-01-01T00:00:00Z"
    id_token = tokens.get("id_token")
    return session_store.Session(
        api_url=platform,
        issuer=issuer,
        client_id=client_id,
        token_url=endpoints.token,
        revocation_url=endpoints.revocation,
        token=token,
        id_token=id_token if isinstance(id_token, str) and id_token else None,
    )


def _username(session: session_store.Session) -> str | None:
    """Who signed in, to show, from the ID token."""
    identity = session.identity()
    for claim in ("preferred_username", "email", "name", "sub"):
        if isinstance(identity.get(claim), str) and identity[claim]:
            return identity[claim]
    return None


def _note_replaced_platform(platform: str) -> None:
    try:
        previous = session_store.load()
    except session_store.SessionUnreadable:
        return
    if previous is not None and not session_store.same_platform(previous, platform):
        ui.note(f"This replaces the session for {previous.api_url}.")


def _sign_in(
    issuer: str, client_id: str, platform: str, device: bool
) -> session_store.Session:
    """Sign in in the browser, or with a code when `device`, and save the shared
    session."""
    endpoints = _discover(issuer)
    if device:
        tokens = _device_tokens(issuer, client_id, endpoints)
    else:
        tokens = _browser_tokens(issuer, client_id, endpoints)
    session = _session(platform, issuer, client_id, endpoints, tokens)
    _note_replaced_platform(platform)
    try:
        session_store.save(session)
        session_store.retire_old_file()
    except OSError as error:
        raise _SignInFailed(
            f"Could not save the session to {session_store.session_path()}: {error}"
        ) from error
    return session


def run_login(
    issuer: str | None, client_id: str | None, platform: str | None, device: bool
) -> bool:
    """Sign in for `canyonos login` to `platform`, or the environment's, or the default,
    in the browser or, with `device`, with a code. The sign-in server is `issuer` (or
    the environment's) when given, else the one the platform's `/config` names; the
    client is `client_id` (or the environment's), else the platform's app client, else
    the default. Return whether it signed in; a failure shows why and saves nothing."""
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
        if not client_id and config.app_client_id:
            client_id = config.app_client_id
        elif not client_id:
            ui.note(
                f"The platform at {platform} names no app client; "
                f"using {DEFAULT_CLIENT_ID}."
            )
    issuer = issuer.rstrip("/")
    client_id = client_id or DEFAULT_CLIENT_ID
    try:
        session = _sign_in(issuer, client_id, platform, device)
    except _SignInFailed as failure:
        ui.fail(failure)
        return False
    username = _username(session)
    ui.ok(f"Logged in as {username}." if username else "Logged in.")
    ui.note(
        f"Session saved to {session_store.session_path()}, shared with the CanyonOS "
        "desktop app."
    )
    return True
