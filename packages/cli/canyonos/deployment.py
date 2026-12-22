# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
The workflow group a CanyonOS command acts on: the one started from the folder it runs
from.

Every Docker resource a workflow group starts (its Global Controller, Redis, agent
replicas and images, its workspace volume) carries the workflow group in its name and
in the `com.docker.compose.project` label, so two workflow groups run side by side on
one machine and Docker Desktop shows each as its own group. Its settings and
the CLI's own records for it live in `~/.canyonos/workflows/<workflow group>/` (see
records.py).

Where the workflow group runs is its `target`: Docker on this machine, or the Kubernetes
cluster `kubectl` points at. Its `workflow_group.yaml` says it once, so every command
in its folder goes there.

The container, image and volume names the Global Controller uses too come from
`canyonos_shared.docker_names`.
"""

import os
import re
import uuid

import yaml

from canyonos.constants import (
    deployment_config_path,
    load_yaml,
    read_config,
    round_trip_yaml,
    workflow_config_path,
    workflow_folder,
    write_config,
)
from canyonos.docker_cmd import DOCKER_QUICK_TIMEOUT, run_docker
from canyonos.errors import CommandError
from canyonos.targets import TARGETS, target_named
from canyonos_shared import docker_names
from canyonos_shared.docker_names import PROJECT_LABEL
from canyonos_shared.targets import default_target

ROLE_LABEL = "canyonos.role"
GC_ROLE = "global-controller"
# The CanyonOS API finds a workflow group's Global Controller container by it.
WORKFLOW_GROUP_LABEL = "canyonos.workflow_group_id"
NETWORK_ROLE = "deployment-network"

MAX_NAME_LENGTH = 24
DEFAULT_NAME = "default"
# A workflow group named after the stack's compose project (`stack`, or `dashboard` before
# 0.2.5) would share its group, and taking the stack down would take the workflow group
# with it; one named after a stack container (`canyonos-api`) would be mistaken for it.
RESERVED_NAMES = {
    name: f"{name}-deployment" for name in ("dashboard", "stack", "api", "db", "https")
}
# A workflow's name is its folder's, cut to this, then `-` and the start of its
# workflow_id, so it is at most MAX_NAME_LENGTH long, as Docker names need.
WORKFLOW_NAME_LENGTH = MAX_NAME_LENGTH - 9


def folder_name():
    """Return the workflow group's name as the user knows it: its record's name without
    the start of its workflow_group_id in a record, else the name of the folder the
    command runs from, as typed."""
    name = os.path.basename(os.getcwd())
    return name.rsplit("-", 1)[0] if in_record() else name


def in_record():
    """True when the command runs from a workflow group's record (see records.py)."""
    return os.path.dirname(os.path.realpath(os.getcwd())) == os.path.realpath(
        deployments_dir()
    )


def _docker_safe(name):
    """Turn a folder name into one Docker accepts in container names, labels and
    network aliases: lowercase letters, digits, `_` and `-`, at most 24 characters,
    `default` when nothing usable is left."""
    name = re.sub(r"[^a-z0-9_-]", "-", name.lower())
    name = re.sub(r"-+", "-", name).strip("-")
    return name[:MAX_NAME_LENGTH].rstrip("-") or DEFAULT_NAME


def normalise(name):
    """Turn a folder name into a workflow group name: Docker-safe, and never one the
    stack's group or containers take."""
    deployment = _docker_safe(name)
    return RESERVED_NAMES.get(deployment, deployment)


def deployment_name():
    """Return the workflow group the command acts on: its record's name, which is its
    folder's name and the start of its `workflow_group_id`, so two folders with the same
    name never share one; outside a record, the name this folder's would have."""
    if in_record():
        return os.path.basename(os.getcwd())
    name = normalise(folder_name())
    deployment_id = read_config(deployment_config_path()).get("workflow_group_id")
    return f"{name}-{deployment_id[:8]}" if deployment_id else name


def set_target(target, config_path=None):
    """Make `target` the workflow group's, in its `workflow_group.yaml` (the record's,
    as `deploy` runs from it), for this deploy and the commands after it. A Kubernetes
    target without a `kubernetes:` block gets the local cluster's."""
    if target not in TARGETS:
        raise RuntimeError(f"--target takes {' or '.join(TARGETS)}, not {target}")
    config_path = config_path or deployment_config_path()
    yaml_rt = round_trip_yaml()
    data = load_yaml(config_path, yaml_rt.load) if os.path.exists(config_path) else None
    if not isinstance(data, dict):
        data = {}
    data["target"] = target
    target_named(target).add_default_settings(data)
    write_config(config_path, data, yaml_rt)


def workflow_ids(folders, new=True, add=()):
    """Map the workflow_id of each workflow from `folders` to its folder: those the
    workflow group's `workflows:` keeps for its path, else a new random one when `new`,
    as also for each folder in `add` (the deploy saves them, see save_workflows), so
    redeploying a folder keeps its ids and each copy of it has its own. Without `new`,
    a folder the workflow group has none for raises."""
    workflows = read_config(deployment_config_path()).get("workflows") or {}
    saved = {}
    for entry in workflows.values():
        saved.setdefault(os.path.abspath(entry["path"]), []).append(
            entry["workflow_id"]
        )
    taken = {workflow_id[:8] for kept in saved.values() for workflow_id in kept}
    ids = {}
    for folder in folders:
        path = os.path.abspath(folder)
        ids.update(dict.fromkeys(saved.get(path, []), path))
        if path in saved and path not in add:
            continue
        if not new:
            raise RuntimeError(
                f"{folder} isn't in this workflow group yet: deploy it with "
                "`canyonos deploy` first."
            )
        # Names carry the id's start, so no two may share one.
        while (workflow_id := str(uuid.uuid4()))[:8] in taken:
            pass
        taken.add(workflow_id[:8])
        ids[workflow_id] = path
    return ids


def _workflow_name(folder, workflow_id):
    """A workflow's name: its folder's, as Docker accepts names, and the start of its
    workflow_id, so two folders of the same name, or two copies of one, are two."""
    base = _docker_safe(os.path.basename(os.path.abspath(folder)))
    return f"{base[:WORKFLOW_NAME_LENGTH].rstrip('-')}-{workflow_id[:8]}"


def workflow_folders(ids):
    """Map each workflow in `ids` (see workflow_ids) to its folder, by its name. Raises
    when a folder holds no `config/workflow_config.yaml` and the workflow group's
    record keeps no `config/` for it."""
    named = {}
    for workflow_id, folder in ids.items():
        name = _workflow_name(folder, workflow_id)
        kept = os.path.join(state_dir(), name, "config")
        source = workflow_config_path(workflow_folder(folder))
        if not os.path.isfile(source) and not (in_record() and os.path.isdir(kept)):
            raise RuntimeError(f"No {source}: is {folder} a workflow folder?")
        named[name] = folder
    return named


def save_workflows(config_path, ids):
    """Make the workflow group's `workflows:` the workflows in `ids` (see
    workflow_ids), each with its folder's absolute path and its workflow_id, by its
    name."""
    yaml_rt = round_trip_yaml()
    data = load_yaml(config_path, yaml_rt.load)
    if not isinstance(data, dict):
        return
    data["workflows"] = {
        _workflow_name(folder, workflow_id): {
            "path": os.path.abspath(folder),
            "workflow_id": workflow_id,
        }
        for workflow_id, folder in ids.items()
    }
    write_config(config_path, data, yaml_rt)


def workflow_names_by_id():
    """Each workflow in the workflow group's `workflows:`, its name by its workflow_id:
    the workflows its Global Controller publishes to its Redis as the workflow
    group's."""
    workflows = read_config(deployment_config_path()).get("workflows") or {}
    return {entry["workflow_id"]: name for name, entry in workflows.items()}


def configured_target(config_path=None):
    """The `target` in this workflow group's config, lowercased, or `default_target` of its
    `provider` without one, or docker without a config, as outside any workflow group.
    Any other value, or a config that is not valid YAML, is refused here, before a
    command acts on it: a Kubernetes workflow group must not pass for a Docker one."""
    config_path = config_path or deployment_config_path()
    try:
        with open(config_path, encoding="utf-8") as f:
            config = yaml.safe_load(f)
    except FileNotFoundError:
        return "docker"
    except (OSError, yaml.YAMLError) as error:
        raise CommandError(f"Could not read {config_path}: {error}") from None
    config = config if isinstance(config, dict) else {}
    value = config.get("target")
    if value is None:
        return default_target(config.get("provider"))
    if not isinstance(value, str) or value.casefold() not in TARGETS:
        raise CommandError(
            f"`target: {value}` in {config_path} is not one of {', '.join(TARGETS)}"
        )
    return value.casefold()


def deployment_group(name=None):
    """Return the Docker group every container of workflow group `name`, by default this
    folder's, is labelled with."""
    return docker_names.docker_group(name or deployment_name())


def deployment_label_args():
    """Return the `docker run` flags that put a container in this workflow group's group."""
    return ["--label", f"{PROJECT_LABEL}={deployment_group()}"]


def gc_role_label_args():
    """Return the `docker create` flags that mark a container as a Global Controller,
    so `canyonos stop` can tell whether another workflow group still needs the
    stack."""
    return ["--label", f"{ROLE_LABEL}={GC_ROLE}"]


def workflow_group_label_args(workflow_group_id):
    """Return the `docker create` flags that name the workflow group a Global
    Controller container runs, by which the CanyonOS API finds it."""
    return ["--label", f"{WORKFLOW_GROUP_LABEL}={workflow_group_id}"]


def network_label_args():
    """Return the `docker network create` flags that put this workflow group's network in
    its group and mark it as a workflow group's network, which the CanyonOS API joins."""
    return [*deployment_label_args(), "--label", f"{ROLE_LABEL}={NETWORK_ROLE}"]


def redis_container_name():
    """Return the name of this workflow group's Redis container, as the Global Controller
    names it."""
    return docker_names.redis_container_name(deployment_name(), "localhost")


def gc_container_name():
    """Return the name of this workflow group's Global Controller container."""
    return f"{deployment_group()}-global-controller"


def workspace_volume(name=None):
    """Return the Docker volume the files of workflow group `name`, by default this
    folder's, are copied into for a deploy."""
    return docker_names.workspace_volume_name(name or deployment_name())


def redis_login_volume(name=None):
    """Return the Docker volume that holds the Redis passwords of workflow group `name`,
    by default this folder's (canyonos/redis_login.py)."""
    return f"{deployment_group(name)}-redis-login"


def image_name(agent):
    """Return the image the Global Controller builds for one of this workflow group's
    agents, named `<workflow>.<agent>`."""
    return docker_names.image_name(deployment_name(), agent)


def deployments_dir():
    """Return the folder under `~/.canyonos` that holds every workflow group's record."""
    return os.path.join(os.path.expanduser("~/.canyonos"), "workflows")


def legacy_deployments_dir():
    """Return where an older CLI kept each workflow group's records: a deploy moves them
    into the workflow group's record (see records.py)."""
    return os.path.join(os.path.expanduser("~/.canyonos"), "deployments")


def state_dir(name=None):
    """Return the folder under `~/.canyonos` that holds the records of workflow group
    `name`, by default this folder's."""
    return os.path.join(deployments_dir(), name or deployment_name())


def state_path(name=None):
    """Return the file that records the Global Controller container and the ports of
    workflow group `name`, by default this folder's."""
    return os.path.join(state_dir(name), "state.json")


def other_global_controllers_running(own_container_id, env=None):
    """Return True when a Global Controller other than `own_container_id` (any, when
    None) is running on this Docker engine, from any workflow group, or created by a
    deploy that has yet to have the CanyonOS API start it. Also True when Docker can't
    answer, so the shared stack is never taken down from under another workflow
    group."""
    try:
        result = run_docker(
            [
                "docker",
                "ps",
                "-a",
                "-q",
                "--no-trunc",
                "--filter",
                f"label={ROLE_LABEL}={GC_ROLE}",
                "--filter",
                "status=running",
                "--filter",
                "status=created",
            ],
            timeout=DOCKER_QUICK_TIMEOUT,
            action="Listing running Global Controllers",
            env=env,
        )
    except RuntimeError:
        return True
    if result.returncode != 0:
        return True
    return any(
        container_id != own_container_id for container_id in result.stdout.split()
    )
