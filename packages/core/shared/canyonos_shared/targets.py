# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Where a workflow group runs, its `target:` in workflow_group.yaml."""

# Docker on the deploying machine (the default, first), the Kubernetes cluster, or
# processes in uv venvs on the deploying machine.
TARGETS = ("docker", "kubernetes", "venv")
