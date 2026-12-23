# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
Logic for `canyonos upgrade`, and the notice before a command when a newer CLI is out.
Supported versions are in `packages/cli/supported-versions.json` on `main`, which the
Release workflow rewrites; when it can't be read, no notice is shown.
"""

import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.request
from http.client import HTTPException
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from canyonos import env, ui
from canyonos.errors import CommandError
from canyonos.os_support import shell_command

_RAW_MAIN = "https://raw.githubusercontent.com/CanyonCodeCoreAI/canyonos/main"
POLICY_URL = f"{_RAW_MAIN}/packages/cli/supported-versions.json"
INSTALL_SCRIPT_URL = f"{_RAW_MAIN}/packages/cli/install.sh"
CACHE_PATH = Path(os.path.expanduser("~/.canyonos/supported-versions.json"))
# install.sh's own default, so only another directory has to be spelled out.
DEFAULT_INSTALL_DIR = Path(os.path.expanduser("~/.local/bin"))

REFRESH_INTERVAL = 24 * 60 * 60
# Paid before the command runs, at most once a day, so it stays short.
FETCH_TIMEOUT = 1.5
# The policy is a few hundred bytes; a response far larger than that is not it.
MAX_POLICY_BYTES = 64 * 1024

_RELEASE = re.compile(r"\d+\.\d+\.\d+")
_RELEASE_PREFIX = re.compile(r"(\d+)\.(\d+)\.(\d+)")
# canyonos's constraint in a uv receipt: `{ name = "canyonos", specifier = "==0.2.4" }`.
_CANYONOS_SPECIFIER = re.compile(
    r'(\{\s*name = "canyonos"[^{}]*?), specifier = "[^"]*"'
)


def _release_key(version):
    """Return the release `version` starts with, as numbers to compare, or None. A
    development build such as `0.1.735.dev0` compares as the release it leads up to."""
    match = _RELEASE_PREFIX.match(version)
    return tuple(int(part) for part in match.groups()) if match else None


def parse_policy(data):
    """Read the content of `supported-versions.json` into (latest, supported versions),
    or return None when it is not a well-formed policy."""
    if not isinstance(data, dict):
        return None
    latest, supported = data.get("latest"), data.get("supported")
    if not isinstance(supported, list) or latest not in supported:
        return None
    if not all(isinstance(v, str) and _RELEASE.fullmatch(v) for v in supported):
        return None
    return latest, supported


def _read_cache():
    """Read the last policy check from `~/.canyonos`, or return None when there is no
    readable, well-formed record."""
    try:
        cache = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(cache, dict):
        return None
    checked_at, policy = cache.get("checked_at"), cache.get("policy")
    if isinstance(checked_at, bool) or not isinstance(checked_at, (int, float)):
        return None
    if policy is not None and parse_policy(policy) is None:
        return None
    return checked_at, policy


def _write_cache(checked_at, policy):
    """Record a policy check in `~/.canyonos`. A home that can't be written to only
    means the next command checks again."""
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        partial = CACHE_PATH.with_suffix(f".{os.getpid()}.tmp")
        partial.write_text(
            json.dumps({"checked_at": checked_at, "policy": policy}), encoding="utf-8"
        )
        os.replace(partial, CACHE_PATH)
    except OSError:
        pass


def _fetch_policy():
    """Download the policy from the public `main`, or return None when it can't be
    reached in time or what comes back is not a policy."""
    try:
        with urllib.request.urlopen(POLICY_URL, timeout=FETCH_TIMEOUT) as response:
            data = json.loads(response.read(MAX_POLICY_BYTES))
    except (OSError, ValueError, HTTPException):
        return None
    return data if parse_policy(data) else None


def load_policy():
    """The supported-versions policy: the copy under `~/.canyonos` while under a day
    old, else a fresh download saved there. A failed download keeps the last policy but
    counts as the day's check. None when no policy is known."""
    now = time.time()
    cached = _read_cache()
    if cached and 0 <= now - cached[0] < REFRESH_INTERVAL:
        return parse_policy(cached[1])
    policy = _fetch_policy() or (cached[1] if cached else None)
    _write_cache(now, policy)
    return parse_policy(policy)


def outdated_notice(version, policy):
    """Build the warning for running `version` under `policy`, as (message, urgent), or
    None when there is nothing to warn about: no policy, the latest, or a newer build."""
    if policy is None:
        return None
    latest, supported = policy
    installed = _release_key(version)
    if installed is None or installed >= _release_key(latest):
        return None
    if installed in {_release_key(v) for v in supported}:
        return (
            f"canyonos {latest} is available (you have {version}). "
            "Run `canyonos upgrade` to update.",
            False,
        )
    return (
        f"canyonos {version} is no longer maintained; the supported versions are "
        f"{', '.join(supported)}. Run `canyonos upgrade` to move to {latest}.",
        True,
    )


def notify_if_outdated():
    """Before a command runs, warn on stderr when this CLI is older than the latest
    release, and more strongly once it is no longer supported. Only a released CLI
    checks, and nothing here can stop the command."""
    if not env.is_production:
        return
    notice = outdated_notice(env.VERSION, load_policy())
    if notice is not None:
        ui.notice(*notice)


def _uv_receipt_path():
    """Where `uv tool install` leaves its receipt: at the root of the environment it
    made, which is this CLI's when uv installed it."""
    return Path(sys.prefix) / "uv-receipt.toml"


def _installed_by_uv_tool():
    """True when this CLI runs from an environment `uv tool install` made."""
    return _uv_receipt_path().is_file()


def _canyonos_requirement(receipt):
    """The canyonos entry among a uv receipt's requirements, or None."""
    requirements = receipt.get("tool", {}).get("requirements", [])
    return next(
        (
            r
            for r in requirements
            if isinstance(r, dict) and r.get("name") == "canyonos"
        ),
        None,
    )


def _drop_version_constraint(receipt_path):
    """Remove the version constraint canyonos was installed with, such as
    `==0.2.4.dev8`, from its uv receipt and return it, or None when there is none.
    Raises ValueError, leaving the receipt unchanged, when it can't edit it that way."""
    text = receipt_path.read_text(encoding="utf-8")
    receipt = tomllib.loads(text)
    requirement = _canyonos_requirement(receipt)
    if requirement is None or "specifier" not in requirement:
        return None
    constraint = requirement.pop("specifier")
    edited, edits = _CANYONOS_SPECIFIER.subn(r"\1", text)
    if edits != 1 or tomllib.loads(edited) != receipt:
        raise ValueError(f"{receipt_path} is not in the form uv writes")
    partial = receipt_path.with_suffix(f".{os.getpid()}.tmp")
    partial.write_text(edited, encoding="utf-8")
    os.replace(partial, receipt_path)
    return constraint


def _reinstall_command():
    """Name the command that installs the latest CLI the same way this one was installed:
    Homebrew or `install.sh` for the standalone binary, pip or uv for a Python
    environment."""
    # Nuitka defines `__compiled__` in every module of the standalone binary.
    if "__compiled__" not in globals():
        # Environments uv makes (`uv venv`, `uv add`, `uvx`) ship without pip.
        if importlib.util.find_spec("pip") is None:
            return shell_command(
                [
                    "uv",
                    "pip",
                    "install",
                    "--python",
                    sys.executable,
                    "--upgrade",
                    "canyonos",
                ]
            )
        return shell_command(
            [sys.executable, "-m", "pip", "install", "--upgrade", "canyonos"]
        )
    # The binary ships for Linux and macOS only, so a POSIX shell reinstalls it.
    binary = os.path.realpath(shutil.which(sys.argv[0]) or sys.argv[0])
    if f"{os.sep}Cellar{os.sep}" in binary:
        return "brew upgrade canyonos"
    install_dir = os.path.dirname(binary)
    target = (
        ""
        if install_dir == os.path.realpath(DEFAULT_INSTALL_DIR)
        else f"CANYONOS_INSTALL_DIR={shlex.quote(install_dir)} "
    )
    return f"curl -fsSL {INSTALL_SCRIPT_URL} | {target}sh"


def run_upgrade():
    """Run `canyonos upgrade`: when uv installed the CLI, upgrade it with `uv tool` to
    the latest release, whatever version constraint it was installed with; otherwise
    show the command that reinstalls it. Returns the exit status."""
    if not _installed_by_uv_tool():
        ui.say(
            "This canyonos was not installed with `uv tool`, so it is left as it is. "
            "To upgrade it, run:"
        )
        command = _reinstall_command()
        ui.command(command)
        ui.json_result.update(upgraded=False, reinstall_command=command)
        return 0
    uv = shutil.which("uv")
    if uv is None:
        raise CommandError(
            "canyonos was installed with `uv tool`, but `uv` is not on your PATH. "
            "Run `uv tool upgrade canyonos` once it is.",
            "tool_missing",
        )
    try:
        constraint = _drop_version_constraint(_uv_receipt_path())
    except (OSError, ValueError) as error:
        ui.warn(
            f"Could not read canyonos's uv receipt ({error}). If it was installed with "
            "a version constraint, uv keeps it. To reinstall it at the latest release, "
            "run:"
        )
        ui.command("uv tool install canyonos@latest")
    else:
        if constraint is not None:
            ui.say(
                f"Removing the version constraint `{constraint}` canyonos was installed "
                "with, so it moves to the latest release."
            )
    # sys.stdout is stderr under --json, which keeps uv's output out of the result.
    status = subprocess.run(
        [uv, "tool", "upgrade", "canyonos"], stdout=sys.stdout
    ).returncode
    ui.json_result["upgraded"] = status == 0
    return status
