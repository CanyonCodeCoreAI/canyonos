# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The shared session's files, written and read the way the desktop app's store does
(`session.enc`: a 12-byte nonce, then AES-256-GCM without additional data;
`session.key`: the key in base64), independently of `canyonos.session`, so the tests
check the format rather than the CLI against itself."""

from __future__ import annotations

import base64
import json
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

CLIENT_ID = "canyonos-app"
VECTORS = Path(__file__).parent / "session_vectors"


def session_file(home: Path) -> Path:
    return home / ".canyonos" / "session.enc"


def key_file(home: Path) -> Path:
    return home / ".canyonos" / "session.key"


def old_session_file(home: Path) -> Path:
    return home / ".canyonos" / "session.json"


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as output:
        output.write(data)


def write_session(
    home: Path,
    platform_url: str,
    *,
    expiry_in: int = 3600,
    access_token: str = "t0ken",
    refresh_token: str = "r3fresh",
    token_url: str | None = None,
    revocation_url: str | None = None,
    extra: dict | None = None,
) -> dict:
    """Write a session for `platform_url` with a fresh key; return its plaintext."""
    expiry = datetime.now(timezone.utc) + timedelta(seconds=expiry_in)
    saved = {
        "apiUrl": platform_url,
        "issuer": "http://127.0.0.1:1/realms/canyonos",
        "clientId": CLIENT_ID,
        "tokenUrl": token_url or "http://127.0.0.1:1/token",
        "revocationUrl": revocation_url or "http://127.0.0.1:1/revoke",
        "token": {
            "access_token": access_token,
            "token_type": "Bearer",
            "refresh_token": refresh_token,
            "expiry": expiry.strftime("%Y-%m-%dT%H:%M:%S.%f000Z"),
        },
        **(extra or {}),
    }
    key = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(12)
    _write_private(key_file(home), base64.b64encode(key))
    _write_private(
        session_file(home),
        nonce + AESGCM(key).encrypt(nonce, json.dumps(saved).encode(), None),
    )
    return saved


def read_session(home: Path) -> dict:
    """Decrypt `session.enc` with `session.key` and return the plaintext."""
    key = base64.b64decode(key_file(home).read_text())
    sealed = session_file(home).read_bytes()
    return json.loads(AESGCM(key).decrypt(sealed[:12], sealed[12:], None))
