# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Schema for the files a CanyonOS workflow group declares itself with: its
`workflow_group.yaml` and each workflow folder's `config/workflow_config.yaml`.

`check_deployment` is what the in-container deploy calls before it generates a
single stub: a manifest key that does not exist, a port written as a string or
an argument annotated with a type the stub cannot import is a failure with a
file and a line, not a warning followed by a build.
"""

import os

from canyonos_core.schema.errors import (
    DependencyPinConflict,
    SchemaError,
    SchemaViolation,
    render_violation,
)
from canyonos_core.schema.functions import BUILTIN_TYPE_NAMES
from canyonos_core.schema.manifest import (
    DEPLOYMENT_CONFIG,
    CONFIG_PATH,
    CodeAgent,
    DatabaseAgent,
    EndpointSpec,
    Manifest,
    OtelDestination,
    OtelSpec,
    RedisSpec,
    Resources,
    Workflow,
    load_deployment,
    load_deployment_config,
    load_workflow,
    qualified_name,
    workflow_names,
)

__all__ = [
    "DEPLOYMENT_CONFIG",
    "CONFIG_PATH",
    "CodeAgent",
    "BUILTIN_TYPE_NAMES",
    "DatabaseAgent",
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
    "check_deployment",
    "check_workflow",
    "load_deployment",
    "load_deployment_config",
    "load_workflow",
    "qualified_name",
    "render_violation",
    "workflow_names",
]


def _as_typed(path):
    """A path as the reader would write it: relative to where the build runs.

    The build runs from the workflow group's folder, so that is the form the config files
    and the rest of these violations are written in. A path outside it has no shorter
    honest form and is left absolute.
    """
    try:
        relative = os.path.relpath(path)
    except ValueError:  # a different drive on Windows
        return path
    return path if relative.startswith(os.pardir) else relative


def _missing_sources(agent_specs, path, root):
    """Violations for the code a workflow's agents point at but its folder `root` does
    not hold.

    The build used to log a line and carry on, leaving a deploy that exited 0
    with the agent quietly absent from it.
    """
    violations = []
    real_root = os.path.realpath(root)
    for index, agent_spec in enumerate(agent_specs):
        if agent_spec.type != "agent":
            continue
        source = os.path.join(root, agent_spec.entrypoint)
        if not os.path.isfile(source):
            problem = f"{_as_typed(source)} does not exist"
        elif os.path.commonpath([real_root, os.path.realpath(source)]) != real_root:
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


def check_deployment(workspace):
    """`(manifest, violations)` for the workflow group in `workspace`: its config files and
    the code every workflow's agents point at. Never raises; the manifest is None when
    the config files did not parse."""
    try:
        manifest = load_deployment(workspace)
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
