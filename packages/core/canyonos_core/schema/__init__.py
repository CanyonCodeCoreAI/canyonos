# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Schema for a workflow group's `workflow_group.yaml` and each workflow folder's
`config/workflow_config.yaml`. `check_workflow_group` runs in the in-container deploy
before any stub is generated."""

import os

from canyonos_core.schema.errors import (
    DependencyPinConflict,
    SchemaError,
    SchemaViolation,
    render_violation,
)
from canyonos_core.schema.functions import BUILTIN_TYPE_NAMES
from canyonos_core.schema.manifest import (
    WORKFLOW_GROUP_CONFIG,
    CONFIG_PATH,
    AgentSpec,
    EndpointSpec,
    Manifest,
    OtelDestination,
    OtelSpec,
    RedisSpec,
    Resources,
    Workflow,
    load_workflow,
    load_workflow_group,
    load_workflow_group_config,
    qualified_name,
    workflow_names,
)
from canyonos_core.schema.yaml_lines import read_config
from canyonos_shared.workflow_files import is_inside

__all__ = [
    "WORKFLOW_GROUP_CONFIG",
    "CONFIG_PATH",
    "AgentSpec",
    "BUILTIN_TYPE_NAMES",
    "DependencyPinConflict",
    "EndpointSpec",
    "Manifest",
    "OtelDestination",
    "OtelSpec",
    "RedisSpec",
    "Resources",
    "SchemaError",
    "SchemaViolation",
    "Workflow",
    "check_workflow_group",
    "check_workflow",
    "load_workflow",
    "load_workflow_group",
    "load_workflow_group_config",
    "qualified_name",
    "read_config",
    "render_violation",
    "workflow_names",
]


def _as_typed(path):
    """`path` relative to where the build runs, the workflow group's folder."""
    inside = is_inside(os.getcwd(), path, follow_symlinks=False)
    return os.path.relpath(path) if inside else path


def _missing_sources(agent_specs, path, root):
    """Violations for the code a workflow's agents point at but its folder `root` does
    not hold."""
    violations = []
    for index, agent_spec in enumerate(agent_specs):
        source = os.path.join(root, agent_spec.entrypoint)
        if not os.path.isfile(source):
            problem = f"{_as_typed(source)} does not exist"
        elif not is_inside(root, source):
            problem = f"{_as_typed(source)} resolves outside the workflow"
        else:
            continue
        violations.append(
            SchemaViolation(path, 0, f"agents[{index}].entrypoint", problem)
        )
    return violations


def check_workflow(root, keys_in_secret=False):
    """`(workflow, violations)` for the workflow folder `root`: its `config/workflow_config.yaml`
    and the code its agents point at. Never raises; the workflow is None when its config
    did not parse. `keys_in_secret` is `load_workflow`'s."""
    path = os.path.join(root, CONFIG_PATH)
    try:
        workflow = load_workflow(path, keys_in_secret)
    except SchemaError as error:
        return None, tuple(error.violations)
    return workflow, tuple(_missing_sources(workflow.agents, path, root))


def check_workflow_group(workspace):
    """`(manifest, violations)` for the workflow group in `workspace`: its config files and
    the code every workflow's agents point at. Never raises; the manifest is None when
    the config files did not parse."""
    try:
        manifest = load_workflow_group(workspace)
    except SchemaError as error:
        return None, tuple(error.violations)
    violations = []
    for name in workflow_names(workspace):
        root = os.path.join(workspace, name)
        workflow_agents = [
            agent_spec for agent_spec in manifest.agents if agent_spec.workflow == name
        ]
        violations += _missing_sources(
            workflow_agents, os.path.join(root, CONFIG_PATH), root
        )
    return manifest, tuple(violations)
