# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The one uv CanyonOS installs and builds with: in agent images and toy bundles
(core), and on a machine `canyonos provision` sets up to run this checkout (the CLI).
Another uv can resolve packages differently and word its errors differently, and a
failed deploy's Root Cause quotes those errors (`deploy_progress.py`).
`bun run copied-values:check` checks the copies that cannot import it: the uv the CLI
bundles, the agent base image's and the kind E2E's."""

UV_VERSION = "0.13.8"
# By digest too, so a moved tag changes no build. Mounted only in the build steps that
# run it, so agent images never carry uv.
UV_IMAGE = f"ghcr.io/astral-sh/uv:{UV_VERSION}@sha256:5cc1805e2426484abca4ad46ea783bab281fdb225fd82d8ce6d66a81254bac85"
