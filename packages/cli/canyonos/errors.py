# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The error a `canyonos` command raises when it fails, which `cli.py` and `canyonos
test` show in the terminal or in `--json`."""


class CommandError(RuntimeError):
    """A failed `canyonos` command, with a message fit for the terminal and `--json`.
    `--json` reports `error_code` as its `code` (`failed` when it is None), and
    `canyonos` exits with `exit_code`."""

    error_code: str | None = None
    exit_code: int = 1

    def __init__(self, message, error_code: str | None = None):
        super().__init__(message)
        if error_code is not None:
            self.error_code = error_code
