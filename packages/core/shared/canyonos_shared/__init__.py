# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Names and values that more than one CanyonOS artifact needs, written once here.

Three artifacts import it:

- the `canyonos` CLI, which cannot import `canyonos_core` (its dependencies are too
  heavy for a user's machine), and installs this package instead;
- `canyonos_core`, in the core image and in the uv workspace;
- every agent image, which carries only some core files, copied flat beside
  `local_controller.py`, and this whole package beside them (`stub_generator.py`).

So every module here imports the standard library only, and runs on Python 3.10.
`bun run copied-values:check` fails on a copy of one of its values or functions in the
CLI or core, and on a constant both define that is not here.
"""
