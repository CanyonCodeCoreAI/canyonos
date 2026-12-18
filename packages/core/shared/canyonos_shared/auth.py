# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""How a workflow group's API key reaches its Global Controller."""

# `canyonos deploy` sets it to the SHA-256 of the key; core reads it
# (canyonos_core/auth.py), and so does the operator's global controller pod.
API_KEY_HASH_ENV = "CANYONOS_API_KEY_HASH"
