# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos logout`: end the shared session at the sign-in server and forget it on
this machine. The desktop app uses the same session, so it is signed out too."""

import contextlib
import http.client
import urllib.request
from urllib.parse import urlencode

from canyonos import session as session_store
from canyonos import ui
from canyonos.env import VERSION

REVOCATION_TIMEOUT_SECONDS = 5


def _revoke(session: session_store.Session) -> None:
    """Revoke the refresh token (RFC 7009), at best: offline, the session is still
    forgotten here and the token lapses on its own."""
    if not session.revocation_url or not session.refresh_token:
        return
    form = {
        "client_id": session.client_id,
        "token": session.refresh_token,
        "token_type_hint": "refresh_token",
    }
    request = urllib.request.Request(
        session.revocation_url,
        data=urlencode(form).encode(),
        headers={"User-Agent": f"canyonos/{VERSION}"},
    )
    with contextlib.suppress(OSError, http.client.HTTPException, ValueError):
        urllib.request.urlopen(request, timeout=REVOCATION_TIMEOUT_SECONDS).close()


def run_logout() -> bool:
    """Sign out for `canyonos logout`. Signing out without a session is fine too; a
    session file that cannot be read is forgotten without revoking."""
    retired = session_store.retire_old_file()
    try:
        session = session_store.load()
    except session_store.SessionUnreadable:
        session_store.clear()
        ui.ok("Signed out.")
        return True
    if session is None:
        ui.ok("Signed out." if retired else "Not signed in.")
        return True
    _revoke(session)
    session_store.clear()
    ui.ok("Signed out.")
    return True
