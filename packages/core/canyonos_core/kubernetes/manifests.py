# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The Kubernetes objects of a workflow group, from its folder: a ConfigMap of its
config files, one CanyonProject and one CanyonAgent per agent.
Applied by the in-cluster build (`apply-project`)."""

import os

from canyonos_core.endpoint import endpoint_routes
from canyonos_core.kubernetes.api import (
    API_GROUP,
    API_VERSION,
    LABEL_PROJECT,
    MANAGED_BY_LABEL,
)
from canyonos_core.kubernetes.names import (
    agent_object_name,
    env_secret_name,
    resource_name,
)
from canyonos_core.reconciler import providers
from canyonos_core.reconciler.providers.shared_utils.resource_limits import (
    DEFAULT_CPU,
    DEFAULT_MEMORY_MB,
)
from canyonos_core.schema import WORKFLOW_GROUP_CONFIG, workflow_names
from canyonos_core.schema.otel_destinations import DOCKER_HOST, is_local_api_endpoint

OBJECT_API_VERSION = f"{API_GROUP}/{API_VERSION}"
# Every apply of a project's objects owns their fields under this name, whoever applies.
MANAGED_BY = "canyonos-cli"
FIELD_MANAGER = "canyonos-cli"


def config_folder(workspace):
    """The ConfigMap's contents: the workflow group's `workflow_group.yaml`, and every
    YAML file in each workflow's config folder as `<workflow>.<file>`, which run_gc lays
    out again as the workflow group's folder for the Global Controller."""
    with open(os.path.join(workspace, WORKFLOW_GROUP_CONFIG), encoding="utf-8") as f:
        files = {WORKFLOW_GROUP_CONFIG: f.read()}
    for workflow in workflow_names(workspace):
        folder = os.path.join(workspace, workflow, "config")
        for name in sorted(os.listdir(folder)):
            path = os.path.join(folder, name)
            if (
                name.endswith((".yaml", ".yml"))
                and not name.startswith(".")
                and os.path.isfile(path)
            ):
                with open(path, encoding="utf-8") as f:
                    files[f"{workflow}.{name}"] = f.read()
    return files


def _resources(agent_spec):
    """CPU, memory and GPU as Kubernetes limits, matching Docker's `--cpus/--memory`:
    a small CPU request so a small cluster still fits several replicas, memory requested
    in full so pods are not evicted under pressure."""
    configured = agent_spec.get("resources") or {}
    cpu = configured.get("cpu") or DEFAULT_CPU
    memory = configured.get("memory") or DEFAULT_MEMORY_MB
    limits = {"cpu": str(cpu), "memory": f"{int(memory)}Mi"}
    if configured.get("gpu"):
        limits["nvidia.com/gpu"] = str(configured["gpu"])
    return {"limits": limits, "requests": {"cpu": "100m", "memory": f"{int(memory)}Mi"}}


def _placement(spec):
    """Where pods may run: the `node_selector`, or None for anywhere."""
    if not spec.node_selector:
        return None
    return {"nodeSelector": {str(k): str(v) for k, v in spec.node_selector.items()}}


def _project_spec(
    config,
    spec,
    project_id,
    config_map,
    env_secret,
    controller_image,
    name,
    api_key_hash,
):
    redis = spec.redis
    if redis.host:
        redis_spec = {
            "mode": "external",
            "host": redis.host,
            "port": redis.port,
            "tls": redis.tls,
        }
        if redis.password_secret:
            redis_spec["passwordSecretRef"] = redis.password_secret
    else:
        redis_spec = {"mode": "internal", "storage": redis.storage}
        if redis.storage_class:
            redis_spec["storageClassName"] = redis.storage_class

    routes = endpoint_routes(config)
    for route in routes:
        workflow_id = route.pop("workflow_id")
        if workflow_id:
            route["workflowID"] = workflow_id

    project = {
        "projectID": project_id,
        "displayName": name,
        "configRef": config_map,
        "endpoint": {"routes": routes},
        "redis": redis_spec,
        "controllerImage": controller_image,
        "pollIntervalSeconds": max(1, int(config.get("poll_interval", 5) or 5)),
        "logs": bool(config.get("logs", True)),
    }
    if env_secret:
        project["envSecretRef"] = env_secret
    if spec.service_account:
        project["agentServiceAccountName"] = spec.service_account
    if spec.image_pull_secret:
        project["imagePullSecrets"] = [{"name": spec.image_pull_secret}]
    if _placement(spec):
        project["placement"] = _placement(spec)
    if api_key_hash:
        project["auth"] = {"apiKeyHash": api_key_hash}
    return project


def render(
    config,
    spec,
    *,
    project_name,
    project_id,
    config_files,
    images,
    controller_image,
    env_secret,
    api_key_hash,
    live_replicas=None,
):
    """The Kubernetes objects for one workflow group, and warnings about settings
    Kubernetes ignores. `api_key_hash` is the sha256 of the endpoint's API key, "" when
    open. `live_replicas` maps autoscaled or stopped agents by name to the live counts they keep."""
    namespace = spec.namespace
    project = resource_name(project_name)
    config_map = f"{project}-config"
    labels = {LABEL_PROJECT: project, MANAGED_BY_LABEL: MANAGED_BY}
    warnings = []

    objects = [
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": config_map, "namespace": namespace, "labels": labels},
            "data": config_files,
        },
        {
            "apiVersion": OBJECT_API_VERSION,
            "kind": "CanyonProject",
            "metadata": {"name": project, "namespace": namespace, "labels": labels},
            "spec": _project_spec(
                config,
                spec,
                project_id,
                config_map,
                env_secret,
                controller_image,
                project_name,
                api_key_hash,
            ),
        },
    ]

    for agent_spec in config.get("agents") or []:
        name = agent_spec["name"]
        # After the project, so several projects share a namespace (names.py).
        agent_name = agent_object_name(project, name)
        if name not in images:
            raise RuntimeError(f"No image was built for {name}")
        agent = {
            "projectRef": project,
            "agentName": name,
            "image": images[name],
            "stateful": bool(agent_spec.get("stateful", False)),
            "resources": _resources(agent_spec),
            "envSecretRef": spec.env_secret
            or env_secret_name(project, agent_spec["workflow"]),
        }
        if "agents" in agent_spec:
            agent["hostedAgents"] = [hosted["name"] for hosted in agent_spec["agents"]]
        agent["replicas"] = (live_replicas or {}).get(name, agent_spec["replicas"])
        if agent_spec.get("env"):
            agent["env"] = [
                {"name": str(k), "value": str(v)} for k, v in agent_spec["env"].items()
            ]
        if _placement(spec):
            agent["placement"] = _placement(spec)
        if spec.shutdown_grace_seconds is not None:
            agent["terminationGracePeriodSeconds"] = spec.shutdown_grace_seconds
        objects.append(
            {
                "apiVersion": OBJECT_API_VERSION,
                "kind": "CanyonAgent",
                "metadata": {
                    "name": agent_name,
                    "namespace": namespace,
                    "labels": labels,
                },
                "spec": agent,
            }
        )

    for schema in providers.SCHEMAS.values():
        if config.get(schema.SECTION):
            warnings.append(f"the {schema.SECTION}: block is ignored on Kubernetes")
    for destination in (config.get("otel") or {}).get("destinations") or []:
        endpoint = str(destination.get("endpoint", ""))
        if DOCKER_HOST in endpoint or is_local_api_endpoint(endpoint):
            warnings.append(
                f"otel destination {destination.get('name')!r} points at {endpoint}, "
                "which a cluster does not have: it is skipped there"
            )
    return objects, warnings
