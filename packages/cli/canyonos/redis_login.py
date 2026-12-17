# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The workflow group's Redis passwords on Docker and EC2: one per Redis user, in the
workflow group's login volume (`deployment.redis_login_volume()`), which the Global
Controller mounts at MOUNT (core's controller/utils/redis_users.py says what each user
may do). The first deploy makes them; a later one keeps them, as does a rotation, which
the Global Controller writes there. Read and written by a short-lived container of the
Global Controller's image, the passwords on its standard input or output, never in an
argument. `canyonos stop` removes the volume.
"""

import secrets

from canyonos import deployment
from canyonos.docker_cmd import DOCKER_QUICK_TIMEOUT, DOCKER_RUN_TIMEOUT, run_docker

# The CLI cannot import canyonos_core: keep these in step with redis_users.py's LOGIN_DIR
# and users.
MOUNT = "/run/canyonos/redis"
CONTROLLER, AGENT, DASHBOARD, METRICS = "controller", "agent", "dashboard", "metrics"
USERS = (CONTROLLER, AGENT, DASHBOARD, METRICS)


def _run(volume, image, action, *, script=None, stdin=None):
    """Run `script` (or the script on `stdin`) in a short-lived container of `image`,
    with `volume` at /s, read-only unless the script comes on `stdin`."""
    mount = f"{volume}:/s" if stdin is not None else f"{volume}:/s:ro"
    shell = ["-s"] if stdin is not None else ["-c", script]
    # Standard input only for a script sent there, so none is read from the terminal.
    interactive = ["-i"] if stdin is not None else []
    return run_docker(
        [
            "docker",
            "run",
            "--rm",
            *interactive,
            "-v",
            mount,
            "--entrypoint",
            "sh",
            image,
            *shell,
        ],
        timeout=DOCKER_RUN_TIMEOUT,
        action=action,
        check=True,
        input=stdin,
    )


def read_passwords(image, volume=None):
    """Each user's current password in the login volume, {user: password}; a user with
    none is missing."""
    volume = volume or deployment.redis_login_volume()
    script = (
        f"for user in {' '.join(USERS)}; do "
        '[ -s "/s/$user" ] && printf "%s %s\\n" "$user" "$(cat "/s/$user")"; done; true'
    )
    listed = _run(
        volume, image, f"Reading the Redis passwords in {volume}", script=script
    ).stdout
    passwords = {}
    for line in listed.splitlines():
        user, _, password = line.partition(" ")
        if user in USERS and password:
            passwords[user] = password
    return passwords


def ensure_passwords(image):
    """Make the workflow group's login volume, with its label, and a new random password
    for each user that has none."""
    volume = deployment.redis_login_volume()
    run_docker(
        ["docker", "volume", "create", *deployment.deployment_label_args(), volume],
        timeout=DOCKER_QUICK_TIMEOUT,
        action=f"Creating Docker volume {volume}",
        check=True,
    )
    passwords = read_passwords(image, volume)
    missing = {user: secrets.token_hex(32) for user in USERS if user not in passwords}
    if missing:
        # Hex, so safe in a here-document; written beside, then renamed: the Global
        # Controller never reads half a file.
        script = "set -e\numask 077\n" + "".join(
            f"cat > /s/.{user} <<'EOF'\n{password}\nEOF\nmv /s/.{user} /s/{user}\n"
            for user, password in missing.items()
        )
        _run(volume, image, f"Writing the Redis passwords in {volume}", stdin=script)
