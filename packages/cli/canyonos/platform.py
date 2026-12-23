# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The Canyon Code platform's API, as the CLI talks to it: where it is, the sign-in
settings its `/config` publishes, and requests made with the shared session's access
token, refreshed when it is about to expire."""

import http.client
import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass

from canyonos import session as session_store
from canyonos import ui
from canyonos.env import VERSION
from canyonos.errors import CommandError

DEFAULT_PLATFORM_URL = "https://app.canyonos.ai/api"
PLATFORM_URL_ENV = "CANYONOS_PLATFORM_URL"
# The settings an IT team sets for everyone on a machine, in ~/.canyonos.
MANAGED_FILE = "config.json"
REQUEST_TIMEOUT_SECONDS = 10


class PlatformError(CommandError):
    """The platform could not be reached or refused a request. `status` is the HTTP
    status when it answered; `code` and `message` are the API's own when it said
    why."""

    def __init__(
        self,
        status: int | None,
        code: str | None,
        message: str,
        error_code: str | None = None,
    ):
        super().__init__(message, error_code)
        self.status = status
        self.code = code
        self.message = message

    def __str__(self) -> str:
        if self.code is None:
            return self.message
        return (
            f"The platform refused the request ({self.status} {self.code}): "
            f"{self.message}"
        )


@dataclass(frozen=True)
class PlatformConfig:
    """The sign-in settings the platform publishes: its OpenID Connect issuer and the
    client the CLI and the desktop app sign in with, None from an older platform."""

    issuer: str
    app_client_id: str | None


def managed_platform_url() -> str | None:
    """The platform the IT file, `~/.canyonos/config.json`, sets for this machine, if
    any. The desktop app reads the same file. A file that can't be read sets nothing."""
    path = os.path.join(os.path.expanduser("~"), ".canyonos", MANAGED_FILE)
    try:
        with open(path, encoding="utf-8") as f:
            managed = json.load(f)
    except (OSError, ValueError):
        return None
    platform = managed.get("platform") if isinstance(managed, dict) else None
    url = platform.get("url") if isinstance(platform, dict) else None
    return url.strip() if isinstance(url, str) and url.strip() else None


def platform_url(flag: str | None) -> str:
    """The platform's API URL: `flag`, else the environment's, else the IT file's,
    else the default."""
    return (
        flag
        or os.environ.get(PLATFORM_URL_ENV)
        or managed_platform_url()
        or DEFAULT_PLATFORM_URL
    ).rstrip("/")


def _headers(access_token: str | None, has_body: bool) -> dict[str, str]:
    headers = {
        "User-Agent": f"canyonos/{VERSION}",
        "Accept": "application/json",
        # The platform checks this version: too old is refused with 426, old is warned.
        "X-Client": f"canyonos-cli/{VERSION}",
    }
    if access_token is not None:
        headers["Authorization"] = f"Bearer {access_token}"
    if has_body:
        headers["Content-Type"] = "application/json"
    return headers


_warned = False


def _warn_once(warning: str | None) -> None:
    """Show the platform's advice to update the CLI, once per command."""
    global _warned
    if warning and not _warned:
        _warned = True
        ui.notice(warning)


def _refusal(platform: str, error: urllib.error.HTTPError) -> PlatformError:
    try:
        body = json.load(error)
    except (OSError, http.client.HTTPException, ValueError):
        body = None
    code = body.get("error") if isinstance(body, dict) else None
    if isinstance(code, str) and isinstance(body.get("message"), str):
        return PlatformError(error.code, code, body["message"])
    return PlatformError(
        error.code,
        None,
        f"The platform at {platform} answered {error.code} without saying why.",
    )


def _send(
    platform: str,
    method: str,
    path: str,
    access_token: str | None,
    body: dict | None = None,
):
    """Make one request to the platform and return its parsed JSON answer."""
    request = urllib.request.Request(
        f"{platform}{path}",
        data=json.dumps(body).encode() if body is not None else None,
        headers=_headers(access_token, body is not None),
        method=method,
    )
    try:
        with urllib.request.urlopen(
            request, timeout=REQUEST_TIMEOUT_SECONDS
        ) as response:
            _warn_once(response.headers.get("X-Client-Warning"))
            return json.load(response)
    except urllib.error.HTTPError as error:
        raise _refusal(platform, error) from error
    except urllib.error.URLError as error:
        raise PlatformError(
            None,
            None,
            f"Could not reach the platform at {platform}: {error.reason}. "
            "Check your connection and --platform-url, then try again.",
            "unreachable",
        ) from error
    except ValueError as error:
        raise PlatformError(
            None, None, f"The platform at {platform} answered {path} without JSON."
        ) from error
    except (OSError, http.client.HTTPException) as error:
        raise PlatformError(
            None,
            None,
            f"Could not reach the platform at {platform}: {error}. "
            "Check your connection and --platform-url, then try again.",
            "unreachable",
        ) from error


def fetch_config(platform: str) -> PlatformConfig:
    """Read the sign-in settings from the platform's `/config`: `oidc.issuer` and
    `oidc.appClientId`."""
    config = _send(platform, "GET", "/config", None)
    oidc = config.get("oidc") if isinstance(config, dict) else None
    issuer = oidc.get("issuer") if isinstance(oidc, dict) else None
    if not isinstance(issuer, str) or not issuer:
        raise PlatformError(
            None,
            None,
            f"The platform at {platform} names no sign-in server in /config.",
        )
    app_client_id = oidc.get("appClientId")
    return PlatformConfig(
        issuer=issuer.rstrip("/"),
        app_client_id=app_client_id
        if isinstance(app_client_id, str) and app_client_id
        else None,
    )


def request(
    platform: str,
    method: str,
    path: str,
    session: session_store.Session,
    body: dict | None = None,
) -> dict:
    """Call the platform's API at `path` as the session's user and return the JSON
    object it answers. An ended session or a refresh that failed is a
    `PlatformError` too, with no status."""
    try:
        access_token = session_store.access_token(session)
    except session_store.SessionEnded as error:
        raise PlatformError(None, None, str(error), "not_signed_in") from error
    except session_store.SessionRefreshFailed as error:
        raise PlatformError(
            None,
            None,
            f"{error}. Check your connection, then try again.",
            "unreachable",
        ) from error
    answer = _send(platform, method, path, access_token, body)
    if not isinstance(answer, dict):
        raise PlatformError(
            None, None, f"The platform at {platform} answered {path} without an object."
        )
    return answer
