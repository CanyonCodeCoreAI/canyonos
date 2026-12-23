# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos whoami`: ask the Canyon Code platform who the shared session belongs to,
and in which orgs. Without an org of its own the CLI acts in the personal one. It also
names the environment commands act on, Development when it is local."""

from datetime import datetime
from http import HTTPStatus

from canyonos import environments
from canyonos import session as session_store
from canyonos import ui
from canyonos.errors import CommandError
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


def _session_line(session_until: datetime | None, platform: str) -> str:
    if session_until is None:
        return f"Signed in through {platform}"
    return f"Session until {session_until.astimezone():%H:%M}, signed in through {platform}"


def _account_lines(
    account: dict, session_until: datetime | None, platform: str
) -> list[str]:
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
    lines.append(_session_line(session_until, platform))
    return lines


def run_whoami(platform: str | None) -> bool:
    """Show who is signed in for `canyonos whoami`, asking `platform` or the one the
    session signed in through. Return whether its answer could be read; raise when not
    signed in, or when the platform refuses or can't be reached."""
    retired = session_store.retire_old_file()
    try:
        session = session_store.load()
    except session_store.SessionUnreadable as error:
        raise CommandError(str(error), "not_signed_in") from None
    if session is None:
        raise CommandError(
            session_store.OLD_FILE_REMOVED if retired else f"Not signed in. {LOG_IN}",
            "not_signed_in",
        )
    platform = (platform or session.api_url).rstrip("/")
    if not session_store.same_platform(session, platform):
        raise CommandError(
            f"The saved session is for {session.api_url}, not {platform}. "
            f"Run `canyonos login --platform-url {platform}`.",
            "not_signed_in",
        )
    try:
        account = request(platform, "POST", "/v1/account/get", session, {})
    except PlatformError as error:
        if error.code is not None and error.status == HTTPStatus.UNAUTHORIZED:
            raise CommandError(
                f"The platform did not accept your session: {error.message}. {LOG_IN}",
                "not_signed_in",
            ) from None
        raise
    try:
        lines = _account_lines(account, session.refresh_expiry(), platform)
    except (KeyError, TypeError, AttributeError):
        ui.fail(f"The platform at {platform} sent an account the CLI cannot read.")
        return False
    ui.json_result.update(
        account=account, platform=platform, environment=environments.in_effect()
    )
    lines.append(f"Environment: {environments.describe_in_effect()}")
    for line in lines:
        ui.say(line)
    return True
