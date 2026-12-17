# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
Logic for `canyonos rotate-redis-password`: give the running workflow group's Redis a
new password, with no downtime, and follow the rotation until no pod uses the old one.
"""

import time

from canyonos import ui
from canyonos.api import deploy_status, require_state, rotate_redis_password

ROTATION_TIMEOUT_SECONDS = 30 * 60
POLL_SECONDS = 3


def run_rotate_redis_password():
    """Run `canyonos rotate-redis-password`: ask the CanyonOS API for a new Redis
    password, then report the rotation until it is done. Redis takes both passwords
    while the pods move to the new one, so no call fails. Returns True once no pod
    uses the old password; raises when the API refuses the rotation."""
    state = require_state()
    requested = rotate_redis_password(state)["requested"]
    ui.say("Asked for a new Redis password; Redis takes both while the pods move to it")
    deadline, said = time.monotonic() + ROTATION_TIMEOUT_SECONDS, None
    while time.monotonic() < deadline:
        time.sleep(POLL_SECONDS)
        rotation = (deploy_status(state) or {}).get("redis_password_rotation")
        if rotation is None:
            continue
        if rotation["requested"] != requested:
            # Another one was asked for, which the API allows only once this one ended.
            ui.ok("Rotated; another rotation has started since")
            return True
        if rotation["state"] == "rotated":
            ui.ok(
                "Rotated: every pod uses the new password, and the old one no longer works"
            )
            return True
        if rotation["state"] == "refused":
            ui.fail(f"Not rotated: {rotation['message']}")
            return False
        message = rotation["message"]
        if message and message != said:
            report_rotation(rotation["state"], message)
            said = message
    ui.fail(
        f"The rotation hasn't finished after {ROTATION_TIMEOUT_SECONDS // 60} minutes "
        f"({said or 'no progress reported'}). The workflow group keeps running on the "
        "passwords Redis takes; `canyonos status` shows how the rotation goes."
    )
    return False


def report_rotation(state, line):
    """Print `line` about a running rotation in `state`: as a warning unless it
    simply moves on."""
    (ui.say if state == "rotating" else ui.warn)(line)
