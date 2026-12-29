# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Files and folders `canyonos` and the Global Controller both look for in the folder
`canyonos deploy` runs from, how to parse a workflow's Python files, and how to tell
whether a path is inside a folder."""

import ast
import os

# The workflow group's settings.
WORKFLOW_GROUP_CONFIG = "workflow_group.yaml"
# The workflow root of a converted workflow, inside its folder.
CANYON_DIR = ".canyon"


def parse_file(path):
    """Parse the Python file at `path` in the encoding Python would run it in. Return
    `(tree, None)`, or `(None, reason)` when it can't be read or parsed."""
    try:
        with open(path, "rb") as file:
            return ast.parse(file.read(), filename=path), None
    except SyntaxError as error:
        where = f" (line {error.lineno})" if error.lineno else ""
        return None, f"{error.msg}{where}"
    except (OSError, ValueError) as error:
        return None, str(error)


def is_inside(folder, path, follow_symlinks=True):
    """Whether `path` is `folder` or in it. With `follow_symlinks`, both are first
    resolved to where they really are. A path on another Windows drive is outside."""
    resolve = os.path.realpath if follow_symlinks else os.path.abspath
    try:
        folder = resolve(folder)
        return os.path.commonpath([folder, resolve(path)]) == folder
    except ValueError:
        return False
