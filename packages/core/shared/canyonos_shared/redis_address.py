# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The variables that tell a CanyonOS process where its Redis is, which the CLI, core
and the operator set, and how core reads them."""

import os

REDIS_HOST_ENV = "CANYONOS_REDIS_HOST"
REDIS_PORT_ENV = "CANYONOS_REDIS_PORT"
DEFAULT_REDIS_PORT = 6379


def default_redis_host():
    """The Redis host when no config sets one: REDIS_HOST_ENV's, or localhost when that
    is unset or empty."""
    return os.environ.get(REDIS_HOST_ENV) or "localhost"


def default_redis_port():
    """The Redis port when no config sets one: REDIS_PORT_ENV's, such as the one
    `canyonos deploy` picked, or DEFAULT_REDIS_PORT when that is unset or empty."""
    return int(os.environ.get(REDIS_PORT_ENV) or DEFAULT_REDIS_PORT)
