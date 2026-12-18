# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The users of a workflow group's Redis on Docker and EC2, and where the Global
Controller finds their passwords. `canyonos deploy` writes a password for each user to
the workflow group's login volume (the CLI's redis_login.py), which the Global
Controller mounts at LOGIN_DIR; core's controller/utils/redis_users.py says what each
user may do."""

# Where the Global Controller mounts the login volume: `<user>` holds its password.
LOGIN_DIR = "/run/canyonos/redis"

# The variable that names a container's Redis user.
USERNAME_ENV = "CANYONOS_REDIS_USERNAME"
# The variable that holds a Redis password, an agent's or, on venv, every process's.
PASSWORD_ENV = "CANYONOS_REDIS_PASSWORD"
# The Global Controller's password is a file in LOGIN_DIR instead, read for each new
# connection, so a rotated password reaches it without a restart.
PASSWORD_FILE_ENV = "CANYONOS_REDIS_PASSWORD_FILE"

# The Global Controller and its reconciler.
CONTROLLER = "controller"
# Agents and the endpoint, where the customer's code runs.
AGENT = "agent"
# The CanyonOS API.
DASHBOARD = "dashboard"
# Each machine's metrics collector.
METRICS = "metrics"
USERS = (CONTROLLER, AGENT, DASHBOARD, METRICS)
