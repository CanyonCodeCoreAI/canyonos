# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Where a workflow group runs, its `target:` in workflow_group.yaml."""

# Docker on the deploying machine (the default, first) or the Kubernetes cluster.
TARGETS = ("docker", "kubernetes")
