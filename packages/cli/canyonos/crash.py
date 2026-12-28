# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""What `canyonos` does with an error no command expects: a short message says what to do
about it and how to report it, and its traceback goes to a file under
`~/.canyonos/errors/`."""

import contextlib
import errno
import os
import secrets
import shlex
import traceback
from pathlib import Path

from canyonos import ui
from canyonos.env import VERSION
from canyonos.os_support import make_private_dir, write_private_file

MAX_SAVED_ERRORS = 20
_CLI_MODULES = ("canyonos", "canyonos_shared", "cli", "utils")


def _raised_at(error):
    """The module and line of the CLI's own code that `error` came from, such as
    `canyonos.new_app:59`, which names no folder of this machine."""
    place = "cli"
    for frame, line in traceback.walk_tb(error.__traceback__):
        module = frame.f_globals.get("__name__", "")
        if module.split(".")[0] in _CLI_MODULES:
            place = f"{module}:{line}"
    return place


def _what_to_do(error):
    """How to fix an `error` this machine causes: a full disk, a file or folder closed to
    the user, or a current folder that is gone. None for any other."""
    if not isinstance(error, OSError):
        return None
    if error.errno == errno.ENOSPC:
        return "free up space on the disk, then run the command again."
    try:
        here = os.getcwd()
    except OSError:
        return (
            "the folder this command runs in no longer exists. Go to another one, then "
            "run it again."
        )
    if error.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
        return None
    if not isinstance(error.filename, str):
        return None
    if not os.path.isabs(error.filename) and not os.access(here, os.W_OK):
        return (
            f"your user can't write to {here}. Give it access to that folder, or run "
            "the command in another one."
        )
    return f"give your user access to {error.filename}, then run the command again."


def _save(error_id, details):
    """Write `details` to the error's file, dropping the oldest files over
    MAX_SAVED_ERRORS; returns its path, or None when it can't be written."""
    try:
        folder = Path.home() / ".canyonos" / "errors"
        make_private_dir(folder)
        with contextlib.suppress(OSError):
            saved = sorted(folder.glob("*.log"), key=lambda path: path.stat().st_mtime)
            for oldest in saved[: max(0, len(saved) - MAX_SAVED_ERRORS + 1)]:
                oldest.unlink(missing_ok=True)
        path = folder / f"{error_id}.log"
        write_private_file(path, details)
    except Exception:  # noqa: BLE001
        return None
    return path


def report_crash(command, error):
    """Show that `command`, such as `canyonos deploy`, hit the unexpected `error`, with
    what to do about it and the `canyonos feedback` command that reports it. The
    traceback is shown only when it can't be saved."""
    error_id = secrets.token_hex(4)
    details = "".join(traceback.format_exception(error))
    path = _save(error_id, f"{command}, CLI {VERSION}\n\n{details}")
    if path is None:
        ui.write(details, stderr=True)
    kept = "shown above" if path is None else f"in {path}"
    kind = type(error).__name__
    report = f"{command}: {kind} at {_raised_at(error)}, error ID {error_id}"
    what_to_do = _what_to_do(error)
    fix = f"What to do: {what_to_do}\n" if what_to_do else ""
    unfixed = "that doesn't fix it" if fix else "the error doesn't say what to fix"
    ui.json_result["error_id"] = error_id
    ui.fail(
        f"{command} hit an unexpected error: {kind}: {error}\n"
        f"{fix}"
        f"Error ID {error_id}. The full traceback is {kept}.\n"
        f"If {unfixed}, report it to Canyon Code:\n\n"
        f"canyonos feedback {shlex.quote(report)}"
    )
