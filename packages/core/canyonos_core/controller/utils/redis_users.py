# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The users of a workflow group's Redis on Docker and EC2: one per kind of client, each
with its own password and only the access it needs, as the operator gives them on
Kubernetes (packages/operator/internal/builders/redis_acl.go). Their names and LOGIN_DIR
are in canyonos_shared/redis_users.py, which the CLI imports too. `bun run
copied-values:check` checks the operator's user names against them, and its agent keys
against AGENT_WRITE_KEYS and AGENT_READ_KEYS; the rest of its copy of PERMISSIONS
(`redisPermissions`) is still kept in step by hand.

Every machine's Redis has the same users and passwords. The passwords are files in the
workflow group's Redis login volume, which the CLI makes on the first deploy and the
Global Controller mounts at LOGIN_DIR: `<user>` holds the current password. While a
rotation runs (reconciler/redis_rotation.py), `<user>.next` holds the one that replaces
it until it becomes current, then `<user>.previous` the one it replaced.

The Global Controller reads its own password for each new connection; every other
container gets only its own user's, in a private env file (login_env_file_args), never
on a command line. Redis keeps the users in an ACL file on its data volume, written from
their SHA-256 hashes when it first starts (acl_env_file_args,
redis_container.redis_server_command).
"""

import base64
import hashlib
import os
import secrets
from contextlib import contextmanager

from canyonos_core.controller.utils.env_file import values_env_file_args
from canyonos_core.controller.utils.redis_client import PASSWORD_ENV, USERNAME_ENV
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

# Every command but admin and dangerous ones (FLUSHALL, CONFIG, KEYS, INFO, ...), which
# no CanyonOS process runs, except INFO for the controller user.
_COMMANDS = ("+@all", "-@admin", "-@dangerous")
# The keys an agent may write, and so read: requests' keys (futures, requests, affinity,
# executions, delivered telemetry), each replica's status and metrics (the heartbeat
# check reads other replicas' metrics) and output (replica_output.py), and each agent's
# replica failures. `bun run copied-values:check` checks redisAgentWriteKeys in the
# operator's redis_acl.go against it.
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
# The keys an agent may only read: routing, a replica's drain flag, the group's
# identity, policy and governance, budget actions, each workflow's request limits, LLM
# config, prices, prompts and router addresses (local_controller.py, governance.py,
# llm_gateway/). `bun run copied-values:check` checks redisAgentReadKeys in the
# operator's redis_acl.go against it.
AGENT_READ_KEYS = (
    "routing_table:*",
    "controller:*:draining",
    "controller:identity",
    "policy:rules",
    "governance:config",
    "governance:spend",
    "budget:on_max_cost",
    "limits:*",
    "llms:config",
    "llm_prices:models",
    "prompts:config",
    "router:urls",
)
# Agents run no script of their own (EVAL, SCRIPT LOAD, FUNCTION LOAD): only the
# functions of redis_client.FUNCTION_LIBRARY, which the Global Controller loads.
_AGENT_COMMANDS = (*_COMMANDS, "-@scripting", "+fcall", "+fcall_ro")
PERMISSIONS = {
    # The Global Controller and its reconciler: every key, and the passwords themselves,
    # for a rotation (ACL SAVE keeps them in the ACL file). INFO too, to read how full
    # Redis is (redis_memory.py). It loads redis_client.FUNCTION_LIBRARY (FUNCTION LOAD is
    # in @scripting, not @admin or @dangerous).
    CONTROLLER: (
        "~*",
        "&*",
        *_COMMANDS,
        "+info",
        "+acl|setuser",
        "+acl|save",
        "+client|kill",
    ),
    # Agents and the endpoint, where the customer's code runs: they write only requests'
    # keys and replicas' status and metrics, read only those and the configuration they
    # act on (AGENT_READ_KEYS), and publish only request events.
    # A request's own budget (`request:<id>:max_cost`, `:cost`, ...) is among those keys:
    # the LLM gateway and the Local Controller in the agent's container keep it with this
    # user. So the customer's code can change it, and any replica's status: Redis has no
    # rule for "only its own". No ACL can stop that while the budget checks run in the
    # agent's own process and container, which its code can also get around without
    # Redis (docs/guides/RUNTIME_CONTRACT.md: a safety net, not a hard limit). Closing it
    # means moving those checks and the gateway out of the agent's container, and a user
    # per replica.
    AGENT: (
        *(f"%R~{pattern}" for pattern in AGENT_READ_KEYS),
        *(f"~{pattern}" for pattern in AGENT_WRITE_KEYS),
        "resetchannels",
        "&request:events",
        *_AGENT_COMMANDS,
    ),
    # The CanyonOS API: workflow calls, budgets, governance, prompts and scaling: every
    # key.
    DASHBOARD: ("~*", "&*", *_COMMANDS),
    # Each machine's metrics collector: machines' metrics hashes (HSET alone), nothing
    # else.
    METRICS: (
        "~machine:*:metrics",
        "resetchannels",
        "-@all",
        "+hset",
        "+ping",
        "+hello",
        "+client|setinfo",
    ),
}


def user_rule(user, *passwords):
    """`user` with exactly these passwords and its permissions, as ACL SETUSER's
    arguments (reset first, so it says everything the user may do); after "user", a line
    of the ACL file. Redis keeps only each password's SHA-256; a user with no password
    cannot sign in."""
    hashes = ["#" + hashlib.sha256(p.encode()).hexdigest() for p in passwords if p]
    return [user, "reset", "on", *hashes, *PERMISSIONS[user]]


# The default user's line: off, so no client can sign in as it, but allowed every
# command and key. Redis replays the append-only file as the default user and checks
# each transaction's commands against its rules: a default user with no rights drops
# every MULTI/EXEC block on a restart. The operator's RedisDefaultUser is the same line.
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
