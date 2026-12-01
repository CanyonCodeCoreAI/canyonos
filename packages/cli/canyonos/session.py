# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The signed-in session the CLI shares with the CanyonOS desktop app and its MCP
server: `~/.canyonos/session.enc`, the desktop's store (`internal/auth/store.go` in
canyoncode) byte for byte. The file is a 12-byte nonce followed by the AES-256-GCM
sealing, without additional data, of the Go `saved` struct as JSON. Its 32-byte key is
in the OS keychain (`keychain.py`) or, without one, in `~/.canyonos/session.key` as
base64. Whichever app runs refreshes the access token and writes the file back; keys
this side does not know are kept as they are."""

import base64
import binascii
import contextlib
import http.client
import json
import os
import re
import secrets
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit, urlunsplit

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from canyonos import keychain
from canyonos.env import VERSION
from canyonos.os_support import make_private_dir

SESSION_FILE = "session.enc"
KEY_FILE = "session.key"
OLD_SESSION_FILE = "session.json"
OLD_FILE_REMOVED = "The old session file was removed; run `canyonos login` again."
NONCE_BYTES = 12
REFRESH_MARGIN = timedelta(seconds=10)
REQUEST_TIMEOUT_SECONDS = 10
LOG_IN = "Run `canyonos login`."
_KNOWN_KEYS = (
    "apiUrl",
    "issuer",
    "clientId",
    "tokenUrl",
    "revocationUrl",
    "token",
    "idToken",
)
_RFC3339 = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})$"
)


class SessionUnreadable(Exception):
    """A session file exists but cannot be decrypted or parsed."""

    def __init__(self, path: Path, reason: str):
        super().__init__(
            f"Could not read the session in {path}: {reason}. "
            "Run `canyonos login` again."
        )
        self.path = path
        self.reason = reason


class SessionEnded(Exception):
    """The sign-in server no longer honours the refresh token; the session is gone."""

    def __init__(self):
        super().__init__(f"Your session has ended. {LOG_IN}")


class SessionRefreshFailed(Exception):
    """The access token could not be refreshed for a reason other than the session
    ending; the session is kept."""


def session_dir() -> Path:
    return Path.home() / ".canyonos"


def session_path() -> Path:
    return session_dir() / SESSION_FILE


def key_path() -> Path:
    return session_dir() / KEY_FILE


def _parse_expiry(value: object) -> datetime | None:
    """An RFC 3339 time as Go writes it (up to 9 fractional digits); None when it is
    missing, malformed or Go's zero time."""
    if not isinstance(value, str):
        return None
    found = _RFC3339.match(value)
    if found is None:
        return None
    seconds, fraction, offset = found.groups()
    fraction = f".{(fraction or '0')[:6].ljust(6, '0')}"
    zone = "+00:00" if offset == "Z" else offset
    try:
        moment = datetime.fromisoformat(f"{seconds}{fraction}{zone}")
    except ValueError:
        return None
    if moment.year <= 1:
        return None
    return moment


def _format_expiry(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _claims(jwt_text: str | None) -> dict:
    """A JWT's claims, decoded without checking the signature: it came straight from
    the sign-in server and is only shown."""
    parts = (jwt_text or "").split(".")
    if len(parts) != 3:
        return {}
    try:
        payload = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
        claims = json.loads(payload)
    except (binascii.Error, ValueError):
        return {}
    return claims if isinstance(claims, dict) else {}


@dataclass
class Session:
    """The signed-in session: the platform it is for, how to refresh it and the
    tokens. `token` is Go's `oauth2.Token` as JSON; `extra` holds top-level keys a
    newer writer added."""

    api_url: str
    issuer: str
    client_id: str
    token_url: str
    revocation_url: str | None
    token: dict
    id_token: str | None
    extra: dict = field(default_factory=dict)

    @property
    def access_token(self) -> str | None:
        value = self.token.get("access_token")
        return value if isinstance(value, str) and value else None

    @property
    def refresh_token(self) -> str | None:
        value = self.token.get("refresh_token")
        return value if isinstance(value, str) and value else None

    @property
    def expiry(self) -> datetime | None:
        return _parse_expiry(self.token.get("expiry"))

    def identity(self) -> dict:
        """The ID token's claims, unverified."""
        return _claims(self.id_token)

    def refresh_expiry(self) -> datetime | None:
        """When the refresh token stops working, when it is a JWT that says so."""
        expires = _claims(self.refresh_token).get("exp")
        if not isinstance(expires, int | float):
            return None
        return datetime.fromtimestamp(expires, timezone.utc)

    def to_json(self) -> bytes:
        saved: dict = {
            "apiUrl": self.api_url,
            "issuer": self.issuer,
            "clientId": self.client_id,
            "tokenUrl": self.token_url,
        }
        if self.revocation_url:
            saved["revocationUrl"] = self.revocation_url
        saved["token"] = self.token
        if self.id_token:
            saved["idToken"] = self.id_token
        saved.update(self.extra)
        return json.dumps(saved, separators=(",", ":")).encode()

    @classmethod
    def from_json(cls, plain: bytes) -> "Session":
        saved = json.loads(plain)
        if not isinstance(saved, dict):
            raise ValueError("not a JSON object")
        token = saved.get("token")
        if not isinstance(token, dict):
            raise ValueError("no token")
        strings = {}
        for name in ("apiUrl", "issuer", "clientId", "tokenUrl"):
            value = saved.get(name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"no {name}")
            strings[name] = value
        revocation_url = saved.get("revocationUrl")
        id_token = saved.get("idToken")
        return cls(
            api_url=strings["apiUrl"],
            issuer=strings["issuer"],
            client_id=strings["clientId"],
            token_url=strings["tokenUrl"],
            revocation_url=revocation_url if isinstance(revocation_url, str) else None,
            token=token,
            id_token=id_token if isinstance(id_token, str) else None,
            extra={k: v for k, v in saved.items() if k not in _KNOWN_KEYS},
        )


def _decode_key(encoded: str) -> bytes | None:
    try:
        key = base64.b64decode(encoded.strip(), validate=True)
    except (binascii.Error, ValueError):
        return None
    return key if len(key) == keychain.KEY_BYTES else None


def _file_key() -> bytes | None:
    try:
        return _decode_key(key_path().read_text(encoding="ascii"))
    except (OSError, UnicodeDecodeError):
        return None


def _write_private(path: Path, data: bytes) -> None:
    """Replace `path` with `data` in one step, readable only by you."""
    make_private_dir(path.parent)
    descriptor, temporary_path = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary_path, path)
    except BaseException:
        Path(temporary_path).unlink(missing_ok=True)
        raise


def _key_for_writing() -> bytes:
    key = keychain.get() or _file_key()
    if key is not None:
        return key
    key = secrets.token_bytes(keychain.KEY_BYTES)
    if not keychain.set(key):
        _write_private(key_path(), base64.b64encode(key))
    return key


def load() -> Session | None:
    """The saved session, or None when there is none. Raise `SessionUnreadable` when
    the file is there but cannot be read: its key is gone, say."""
    path = session_path()
    try:
        sealed = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise SessionUnreadable(path, str(error)) from error
    keys = [key for key in (keychain.get(), _file_key()) if key is not None]
    if not keys:
        raise SessionUnreadable(
            path, f"its key is neither in the keychain nor in {key_path()}"
        )
    if len(sealed) < NONCE_BYTES:
        raise SessionUnreadable(path, "the file is too short")
    nonce, ciphertext = sealed[:NONCE_BYTES], sealed[NONCE_BYTES:]
    for key in keys:
        try:
            plain = AESGCM(key).decrypt(nonce, ciphertext, None)
        except InvalidTag:
            continue
        try:
            return Session.from_json(plain)
        except ValueError as error:
            raise SessionUnreadable(path, f"it is not a session ({error})") from error
    raise SessionUnreadable(path, "it does not decrypt with the saved key")


def save(session: Session) -> None:
    """Encrypt `session` into `session.enc`, creating the key the first time."""
    key = _key_for_writing()
    expiry = session.expiry
    if expiry is not None:
        session.token["expiry"] = _format_expiry(expiry)
    nonce = secrets.token_bytes(NONCE_BYTES)
    sealed = nonce + AESGCM(key).encrypt(nonce, session.to_json(), None)
    _write_private(session_path(), sealed)


def clear() -> None:
    """Forget the session; the key stays for the next one."""
    session_path().unlink(missing_ok=True)


def retire_old_file() -> bool:
    """Delete the plaintext `session.json` earlier CLIs kept; return whether there was
    one. It is never read: its token is for a client the platform is retiring."""
    try:
        (session_dir() / OLD_SESSION_FILE).unlink()
    except FileNotFoundError:
        return False
    return True


def _normal_url(url: str) -> str:
    parts = urlsplit(url.rstrip("/"))
    return urlunsplit(
        parts._replace(scheme=parts.scheme.lower(), netloc=parts.netloc.lower())
    )


def same_platform(session: Session, platform: str) -> bool:
    """Whether `session` was signed in through the platform API at `platform`."""
    return _normal_url(session.api_url) == _normal_url(platform)


def _refusal_code(error: urllib.error.HTTPError) -> str | None:
    try:
        body = json.load(error)
    except (OSError, http.client.HTTPException, ValueError):
        return None
    code = body.get("error") if isinstance(body, dict) else None
    return code if isinstance(code, str) else None


def _refreshed(session: Session) -> dict:
    """Ask the token endpoint for a new access token with the refresh token."""
    form = {
        "grant_type": "refresh_token",
        "refresh_token": session.refresh_token,
        "client_id": session.client_id,
    }
    request = urllib.request.Request(
        session.token_url,
        data=urlencode(form).encode(),
        headers={"Accept": "application/json", "User-Agent": f"canyonos/{VERSION}"},
    )
    failed = f"Could not refresh the session at {session.token_url}"
    try:
        with urllib.request.urlopen(
            request, timeout=REQUEST_TIMEOUT_SECONDS
        ) as response:
            answer = json.load(response)
    except urllib.error.HTTPError as error:
        code = _refusal_code(error)
        if code == "invalid_grant":
            clear()
            raise SessionEnded() from error
        reason = code or f"HTTP {error.code} {error.reason}"
        raise SessionRefreshFailed(f"{failed}: {reason}") from error
    except urllib.error.URLError as error:
        raise SessionRefreshFailed(f"{failed}: {error.reason}") from error
    except (OSError, http.client.HTTPException, ValueError) as error:
        raise SessionRefreshFailed(f"{failed}: {error}") from error
    if not isinstance(answer, dict) or not isinstance(answer.get("access_token"), str):
        raise SessionRefreshFailed(f"{failed}: the answer holds no access token")
    return answer


def access_token(session: Session, now: datetime | None = None) -> str:
    """A current access token for `session`, refreshed and saved when it expires
    within 10 seconds. Raise `SessionEnded` when the sign-in server ended the
    session, `SessionRefreshFailed` when it could not be asked."""
    now = now or datetime.now(timezone.utc)
    expiry = session.expiry
    current = session.access_token
    if current is not None and expiry is not None and expiry - REFRESH_MARGIN > now:
        return current
    if session.refresh_token is None:
        clear()
        raise SessionEnded()
    answer = _refreshed(session)
    session.token["access_token"] = answer["access_token"]
    for name in ("token_type", "refresh_token"):
        if isinstance(answer.get(name), str) and answer[name]:
            session.token[name] = answer[name]
    expires_in = answer.get("expires_in")
    if isinstance(expires_in, int) and expires_in > 0:
        session.token["expires_in"] = expires_in
        session.token["expiry"] = _format_expiry(now + timedelta(seconds=expires_in))
    else:
        session.token.pop("expires_in", None)
        session.token["expiry"] = "0001-01-01T00:00:00Z"
    if isinstance(answer.get("id_token"), str) and answer["id_token"]:
        session.id_token = answer["id_token"]
    # The token is good either way; a failed save only costs the next run a refresh.
    with contextlib.suppress(OSError):
        save(session)
    return answer["access_token"]
