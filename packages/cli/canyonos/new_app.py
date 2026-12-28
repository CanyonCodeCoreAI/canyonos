# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
Logic for `canyonos new-app`: scaffold a starter workflow in the current
directory. Runs locally, no container involved.
"""

# nosemgrep: python.lang.compatibility.python37.python37-compatibility-importlib2  # noqa: ERA001
import importlib.resources
import os

from canyonos_shared.agent_image import DEFAULT_IMAGE_PYTHON_VERSION

from canyonos import ui
from canyonos.constants import WORKFLOW_GROUP_CONFIG
from canyonos.errors import CommandError

TEMPLATE_DIR = "new_app_template"

# Nuitka compiles every shipped `.py`, so starter Python files carry this suffix.
PYTHON_TEMPLATE_SUFFIX = ".tmpl"


def template_files():
    """Yield (relative target path, content) for every file of the starter workflow."""
    root = importlib.resources.files("canyonos").joinpath(TEMPLATE_DIR)
    for directory, _, filenames in os.walk(str(root)):
        for filename in filenames:
            source = os.path.join(directory, filename)
            relative = os.path.relpath(source, str(root))
            # newline="": each file's own line endings, the same on every OS.
            with open(source, encoding="utf-8", newline="") as f:
                yield relative.removesuffix(PYTHON_TEMPLATE_SUFFIX), f.read()
    # Keeps the workflow on the Python it was made on when CanyonOS's default moves.
    yield ".python-version", f"{DEFAULT_IMAGE_PYTHON_VERSION}\n"


def workflow_group_template():
    """Return the `workflow_group.yaml` `canyonos deploy` writes when a workflow group has none."""
    return (
        importlib.resources.files("canyonos")
        .joinpath(WORKFLOW_GROUP_CONFIG)
        .read_text(encoding="utf-8")
    )


def run_new_app():
    """Run `canyonos new-app`: write a one-agent starter workflow into the current
    directory, which must be empty. Raises when it is not."""
    if os.listdir("."):
        raise CommandError(
            "Directory is not empty. Run `canyonos new-app` in an empty directory.",
            "invalid_input",
        )

    for path, content in template_files():
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(content)

    ui.ok("Created new CanyonOS workflow.")
    ui.hint("Deploy it with `canyonos deploy .`.")
    return True
