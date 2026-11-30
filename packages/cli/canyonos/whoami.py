# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos whoami`: ask the Canyon Code platform who the session `canyonos login`
saved belongs to, and in which orgs. Without an org of its own the CLI acts in the
personal one."""

from datetime import datetime, timezone
from http import HTTPStatus

from canyonos import ui
from canyonos.login import load_session
from canyonos.platform import PlatformError, request

LOG_IN = "Run `canyonos login`."


def _context_line(context: dict) -> str:
    return f"{context['name']} ({context['kind']}, {context['role']['name'].lower()})"


def _identity_line(account: dict) -> str:
    name = account.get("name")
    email = account.get("email")
    if name and email:
        return f"{name} <{email}>"
    return name or email or "Signed in"


def _account_lines(account: dict, expires_at: datetime, platform: str) -> list[str]:
    active = account["active"]
    lines = [
        _identity_line(account),
        f"Acting in: {_context_line(active)}",
    ]
    others = [
        _context_line(context)
        for context in account.get("contexts", [])
        if context["id"] != active["id"]
    ]
    if others:
        lines.append(f"Also in:   {', '.join(others)}")
    lines.append(
        f"Session until {expires_at.astimezone():%H:%M}, signed in through {platform}"
    )
    return lines


def run_whoami(platform: str | None) -> bool:
    """Show who is signed in for `canyonos whoami`, asking `platform` or the one the
    session signed in through. Return whether the platform answered."""
    session = load_session()
    if session is None:
        ui.fail(f"Not signed in. {LOG_IN}")
        return False
    if session.expires_at <= datetime.now(timezone.utc):
        ui.fail(
            f"Your session expired at {session.expires_at.astimezone():%H:%M}. {LOG_IN}"
        )
        return False
    platform = (platform or session.platform_url).rstrip("/")
    try:
        account = request(platform, "POST", "/v1/account/get", session.access_token, {})
    except PlatformError as error:
        if error.code is not None and error.status == HTTPStatus.UNAUTHORIZED:
            ui.fail(
                f"The platform did not accept your session: {error.message}. {LOG_IN}"
            )
        else:
            ui.fail(str(error))
        return False
    try:
        lines = _account_lines(account, session.expires_at, platform)
    except (KeyError, TypeError, AttributeError):
        ui.fail(f"The platform at {platform} sent an account the CLI cannot read.")
        return False
    for line in lines:
        ui.say(line)
    return True
