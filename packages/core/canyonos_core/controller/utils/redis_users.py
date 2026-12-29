# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The users of a workflow group's Redis on Docker and EC2, one per kind of client with
only the access it needs, and their passwords: files in the login volume at LOGIN_DIR,
with `<user>.next` and `<user>.previous` while a rotation runs."""

import base64
import hashlib
import os
import secrets
from contextlib import contextmanager

from canyonos_core.controller.governance import (
    CONFIG_KEY as GOVERNANCE_CONFIG_KEY,
    POLICY_RULES_KEY,
    SPEND_KEY as GOVERNANCE_SPEND_KEY,
)
from canyonos_core.controller.utils.env_file import values_env_file_args
from canyonos_core.controller.utils.redis_client import PASSWORD_ENV, USERNAME_ENV
from canyonos_shared.endpoint import IDENTITY_KEY
from canyonos_shared.redis_keys import (
    LLMS_CONFIG_KEY,
    LLM_PRICES_KEY,
    ON_MAX_COST_KEY,
    PROMPTS_CONFIG_KEY,
    ROUTER_URLS_KEY,
)
from canyonos_shared.redis_users import (
    AGENT,
    CONTROLLER,
    DASHBOARD,
    LOGIN_DIR,
    METRICS,
    USERS,
)

# The variable a new Redis container writes its ACL file from (redis_container.py).
ACL_ENV = "CANYONOS_REDIS_ACL"

# Every command but admin and dangerous ones, which no CanyonOS process runs.
_COMMANDS = ("+@all", "-@admin", "-@dangerous")
# The keys an agent may write, and so read.
AGENT_WRITE_KEYS = (
    "future:*",
    "request:*",
    "affinity:*",
    "execute:*",
    "telemetry:delivered:*",
    "controller:*:status",
    "controller:*:metrics",
    "replica:*:output",
    "replica_failures:*",
)
# The keys an agent may only read.
AGENT_READ_KEYS = (
    "routing_table:*",
    "controller:*:draining",
    IDENTITY_KEY,
    POLICY_RULES_KEY,
    GOVERNANCE_CONFIG_KEY,
    GOVERNANCE_SPEND_KEY,
    ON_MAX_COST_KEY,
    "limits:*",
    LLMS_CONFIG_KEY,
    LLM_PRICES_KEY,
    PROMPTS_CONFIG_KEY,
    ROUTER_URLS_KEY,
)
# Agents run only redis_client.FUNCTION_LIBRARY's functions, no script of their own.
_AGENT_COMMANDS = (*_COMMANDS, "-@scripting", "+fcall", "+fcall_ro")
PERMISSIONS = {
    # The Global Controller and reconciler: every key, ACL changes and INFO.
    CONTROLLER: (
        "~*",
        "&*",
        *_COMMANDS,
        "+info",
        "+acl|setuser",
        "+acl|save",
        "+client|kill",
    ),
    # Agents and the endpoint, which run the customer's code: only the keys they use.
    AGENT: (
        *(f"%R~{pattern}" for pattern in AGENT_READ_KEYS),
        *(f"~{pattern}" for pattern in AGENT_WRITE_KEYS),
        "resetchannels",
        "&request:events",
        *_AGENT_COMMANDS,
    ),
    # The CanyonOS API: every key.
    DASHBOARD: ("~*", "&*", *_COMMANDS),
    # Each machine's metrics collector: HSET on machines' metrics hashes alone.
    METRICS: (
        "~machine:*:metrics",
        "resetchannels",
        "-@all",
        "+hset",
        "+ping",
        "+hello",
        "+client|setinfo",
        "+client|setname",
    ),
}


def user_rule(user, *passwords):
    """`user` with exactly these passwords and its permissions, as ACL SETUSER's
    arguments, reset first; after "user", a line of the ACL file. A user with no
    password cannot sign in."""
    hashes = ["#" + hashlib.sha256(p.encode()).hexdigest() for p in passwords if p]
    return [user, "reset", "on", *hashes, *PERMISSIONS[user]]


# Off, but allowed everything: Redis replays the AOF as the default user on a restart.
DEFAULT_USER = "user default reset off ~* &* +@all"


def acl_file_text(accepted):
    """The ACL file's text for `accepted`, {user: [password, ...]}: the default user off,
    so every client signs in as its own."""
    lines = [DEFAULT_USER]
    lines += [
        "user " + " ".join(user_rule(user, *accepted.get(user, ()))) for user in USERS
    ]
    return "\n".join(lines) + "\n"


def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return ""


def current_password(user, login_dir=LOGIN_DIR):
    """`user`'s current password, from the login volume. Raises RuntimeError when it has
    none: a Global Controller without its login volume starts nothing that signs in to
    Redis."""
    password = _read(os.path.join(login_dir, user))
    if not password:
        raise RuntimeError(
            f"No Redis password for the {user} user in {login_dir}: the Global "
            "Controller runs without its workflow group's login volume. Deploy the "
            "workflow group with `canyonos deploy`."
        )
    return password


def previous_password(user, login_dir=LOGIN_DIR):
    """The password of `user` a running rotation replaces; "" when none runs."""
    return _read(_previous_path(user, login_dir))


def _next_path(user, login_dir):
    return os.path.join(login_dir, f"{user}.next")


def _previous_path(user, login_dir):
    return os.path.join(login_dir, f"{user}.previous")


def accepted_passwords(login_dir=LOGIN_DIR):
    """What every Redis accepts now, {user: [password, ...]}: each user's current
    password, with, while a rotation runs, the one it replaces and the one replacing it
    before it becomes current."""
    accepted = {}
    for user in USERS:
        passwords = (
            previous_password(user, login_dir),
            current_password(user, login_dir),
            _read(_next_path(user, login_dir)),
        )
        accepted[user] = [p for p in dict.fromkeys(passwords) if p]
    return accepted


def _write(path, value):
    """Write `value` to `path`, owner-only, beside it first: no reader sees half."""
    partial = f"{path}.partial"
    descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        output.write(value + "\n")
    os.replace(partial, path)


def make_next_password(user, login_dir=LOGIN_DIR):
    """A rotation's first step: a new random password for `user`, `<user>.next`, unless
    it has one or already took it."""
    if os.path.exists(_next_path(user, login_dir)) or previous_password(
        user, login_dir
    ):
        return
    _write(_next_path(user, login_dir), secrets.token_hex(32))


def promote_next_password(user, login_dir=LOGIN_DIR):
    """Make `user`'s new password current, keeping the one it replaces as
    `<user>.previous`; nothing once done."""
    next_path = _next_path(user, login_dir)
    if not os.path.exists(next_path):
        return
    if not previous_password(user, login_dir):
        _write(_previous_path(user, login_dir), current_password(user, login_dir))
    os.replace(next_path, os.path.join(login_dir, user))


def forget_previous_password(user, login_dir=LOGIN_DIR):
    """A rotation's last step: `user`'s old password is gone."""
    try:
        os.remove(_previous_path(user, login_dir))
    except FileNotFoundError:
        pass


@contextmanager
def login_env_file_args(user, remote=None):
    """Yield the `docker run` flags that let a container sign in to Redis as `user`, in a
    private env file (values_env_file_args; `remote` as its). Keep the body tight around
    `docker run`."""
    values = {USERNAME_ENV: user, PASSWORD_ENV: current_password(user)}
    with values_env_file_args(values, remote, prefix="canyonos-redis-") as args:
        yield args


@contextmanager
def acl_env_file_args(remote=None):
    """Yield the `docker run` flags that give a new Redis container its users
    (redis_container.redis_server_command writes them to its ACL file on its first
    start), in a private env file as login_env_file_args's."""
    text = base64.b64encode(acl_file_text(accepted_passwords()).encode()).decode()
    with values_env_file_args(
        {ACL_ENV: text}, remote, prefix="canyonos-redis-"
    ) as args:
        yield args
