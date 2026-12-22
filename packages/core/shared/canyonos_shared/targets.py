# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Where a workflow group runs, its `target:` in workflow_group.yaml."""

# Processes in uv venvs on the deploying machine, Docker on it, or the Kubernetes cluster.
TARGETS = ("venv", "docker", "kubernetes")


def default_target(provider):
    """The target of a workflow group with no `target:`, given its `provider:` (None when
    unset): venv when its agents run on this machine, else Docker."""
    return "venv" if str(provider or "local").casefold() == "local" else "docker"
