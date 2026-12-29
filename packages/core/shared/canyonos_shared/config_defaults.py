# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The defaults of settings in workflow_group.yaml and workflow_config.yaml that both the
CLI and core fill in."""

# An agent's `resources:`, for each replica: cores, MB and a count.
DEFAULT_CPU = 1
DEFAULT_MEMORY_MB = 512
DEFAULT_GPU = 0

# The dashboard starts here, or on the next free port.
DEFAULT_DASHBOARD_PORT = 8081
