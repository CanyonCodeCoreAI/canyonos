# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""How the CLI and core read a value whose type isn't known yet, such as a Redis reply
or a setting from a config file."""

from typing import TypeGuard


def as_text(value):
    """A Redis reply as text; any value but bytes, such as None, as it is."""
    return value.decode("utf-8") if isinstance(value, bytes) else value


def is_number(value) -> TypeGuard[int | float]:
    """Whether a value is an int or a float; True and False are not numbers."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)
