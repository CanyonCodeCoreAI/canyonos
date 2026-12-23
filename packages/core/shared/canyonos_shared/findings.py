# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The levels of a `canyonos validate` finding: core's validator gives each finding
one, and the CLI renders and counts by it."""

# Stops the deploy, and makes `canyonos validate` exit 1.
ERROR = "error"
# Only shown: code that may fail in its image, or run differently there.
WARNING = "warning"
LEVELS = (ERROR, WARNING)
