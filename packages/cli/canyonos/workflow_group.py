# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The workflow group a CanyonOS command acts on: the one started from its folder. Its
Docker resources carry its name and compose label, with names from
`canyonos_shared.docker_names`."""

import os
import re
import uuid

import yaml

from canyonos.constants import (
    load_yaml,
    read_config,
    round_trip_yaml,
    workflow_config_path,
    workflow_folder,
    workflow_group_config_path,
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
# The stack's compose project and container names, which a workflow group can't share.
RESERVED_NAMES = {
    name: f"{name}-deployment" for name in ("dashboard", "stack", "api", "db", "https")
}
ID_PREFIX_LENGTH = 8
WORKFLOW_NAME_LENGTH = MAX_NAME_LENGTH - 1 - ID_PREFIX_LENGTH


def folder_name():
    """Return the workflow group's name as the user knows it: its record's name without
    the start of its workflow_group_id in a record, else the name of the folder the
    command runs from, as typed."""
    name = os.path.basename(os.getcwd())
    return name.rsplit("-", 1)[0] if in_record() else name


def in_record():
    """True when the command runs from a workflow group's record (see records.py)."""
    return os.path.dirname(os.path.realpath(os.getcwd())) == os.path.realpath(
        records_dir()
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
    workflow_group = _docker_safe(name)
    return RESERVED_NAMES.get(workflow_group, workflow_group)


def workflow_group_name():
    """Return the workflow group the command acts on: its record's name, which is its
    folder's name and the start of its `workflow_group_id`, so two folders with the same
    name never share one; outside a record, the name this folder's would have."""
    if in_record():
        return os.path.basename(os.getcwd())
    name = normalise(folder_name())
    workflow_group_id = read_config(workflow_group_config_path()).get(
        "workflow_group_id"
    )
    if workflow_group_id:
        return f"{name}-{workflow_group_id[:ID_PREFIX_LENGTH]}"
    return name


def set_target(target, config_path=None):
    """Make `target` the workflow group's, in its `workflow_group.yaml` (the record's,
    as `deploy` runs from it), for this deploy and the commands after it. A Kubernetes
    target without a `kubernetes:` block gets the local cluster's."""
    if target not in TARGETS:
        raise RuntimeError(f"--target takes {' or '.join(TARGETS)}, not {target}")
    config_path = config_path or workflow_group_config_path()
    yaml_rt = round_trip_yaml()
    data = load_yaml(config_path, yaml_rt.load) if os.path.exists(config_path) else None
    if not isinstance(data, dict):
        data = {}
    data["target"] = target
    target_named(target).add_default_settings(data)
    write_config(config_path, data, yaml_rt)


def workflow_ids(folders, new=True, add=()):
    """Map the workflow_id of each workflow from `folders` to its folder: the ones
    `workflows:` keeps for its path, else with `new`, and for each folder in `add`, a
    fresh one that `save_workflows` saves; without `new`, a folder with no id raises."""
    workflows = read_config(workflow_group_config_path()).get("workflows") or {}
    saved = {}
    for entry in workflows.values():
        saved.setdefault(os.path.abspath(entry["path"]), []).append(
            entry["workflow_id"]
        )
    taken = {
        workflow_id[:ID_PREFIX_LENGTH]
        for kept in saved.values()
        for workflow_id in kept
    }
    ids = {}
    for folder in folders:
        path = os.path.abspath(folder)
        ids.update(dict.fromkeys(saved.get(path, []), path))
        if path in saved and path not in add:
            continue
        if not new:
            raise CommandError(
                f"{folder} isn't in this workflow group yet: deploy it with "
                "`canyonos deploy` first.",
                "not_found",
            )
        # Names carry the id's start, so no two may share one.
        while (workflow_id := str(uuid.uuid4()))[:ID_PREFIX_LENGTH] in taken:
            pass
        taken.add(workflow_id[:ID_PREFIX_LENGTH])
        ids[workflow_id] = path
    return ids


def _workflow_name(folder, workflow_id):
    base = _docker_safe(os.path.basename(os.path.abspath(folder)))
    return f"{base[:WORKFLOW_NAME_LENGTH].rstrip('-')}-{workflow_id[:ID_PREFIX_LENGTH]}"


def workflow_folders(ids):
    named = {}
    for workflow_id, folder in ids.items():
        name = _workflow_name(folder, workflow_id)
        kept = os.path.join(state_dir(), name, "config")
        source = workflow_config_path(workflow_folder(folder))
        if not os.path.isfile(source) and not (in_record() and os.path.isdir(kept)):
            raise CommandError(
                f"No {source}: is {folder} a workflow folder? Name one that has it, or "
                "make this one a workflow with `canyonos convert`.",
                "invalid_input",
            )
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
    workflows = read_config(workflow_group_config_path()).get("workflows") or {}
    return {entry["workflow_id"]: name for name, entry in workflows.items()}


def configured_target(config_path=None):
    """The config's `target`, lowercased, else its `provider`'s default target, or docker
    without a config. Raises CommandError for any other value or invalid YAML, before a
    command acts."""
    config_path = config_path or workflow_group_config_path()
    try:
        with open(config_path, encoding="utf-8") as f:
            config = yaml.safe_load(f)
    except FileNotFoundError:
        return "docker"
    except (OSError, ValueError, yaml.YAMLError) as error:
        raise CommandError(f"Could not read {config_path}: {error}") from None
    config = config if isinstance(config, dict) else {}
    value = config.get("target")
    if value is None:
        return default_target(config.get("provider"))
    if not isinstance(value, str) or value.casefold() not in TARGETS:
        raise CommandError(
            f"`target: {value}` in {config_path} is not one of {', '.join(TARGETS)}. "
            "Change it to one, then run this again.",
            "invalid_input",
        )
    return value.casefold()


def docker_group(name=None):
    """Return the Docker group every container of workflow group `name`, by default this
    folder's, is labelled with."""
    return docker_names.docker_group(name or workflow_group_name())


def docker_group_label_args():
    """Return the `docker run` flags that put a container in this workflow group's group."""
    return ["--label", f"{PROJECT_LABEL}={docker_group()}"]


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
    return [*docker_group_label_args(), "--label", f"{ROLE_LABEL}={NETWORK_ROLE}"]


def redis_container_name():
    """Return the name of this workflow group's Redis container, as the Global Controller
    names it."""
    return docker_names.redis_container_name(workflow_group_name(), "localhost")


def gc_container_name():
    return f"{docker_group()}-global-controller"


def workspace_volume(name=None):
    """Return the Docker volume the files of workflow group `name`, by default this
    folder's, are copied into for a deploy."""
    return docker_names.workspace_volume_name(name or workflow_group_name())


def redis_login_volume(name=None):
    """Return the Docker volume that holds the Redis passwords of workflow group `name`,
    by default this folder's (canyonos/redis_login.py)."""
    return f"{docker_group(name)}-redis-login"


def image_name(agent):
    """Return the image the Global Controller builds for one of this workflow group's
    agents, named `<workflow>.<agent>`."""
    return docker_names.image_name(workflow_group_name(), agent)


def records_dir():
    """Return the folder under `~/.canyonos` that holds every workflow group's record."""
    return os.path.join(os.path.expanduser("~/.canyonos"), "workflows")


def legacy_deployments_dir():
    """Return the old records folder, which a deploy moves into each group's record."""
    return os.path.join(os.path.expanduser("~/.canyonos"), "deployments")


def state_dir(name=None):
    """Return the folder under `~/.canyonos` that holds the records of workflow group
    `name`, by default this folder's."""
    return os.path.join(records_dir(), name or workflow_group_name())


def state_path(name=None):
    """Return the file that records the Global Controller container and the ports of
    workflow group `name`, by default this folder's."""
    return os.path.join(state_dir(name), "state.json")


def other_global_controllers_running(own_container_id, env=None):
    """Whether a Global Controller other than `own_container_id` runs, or waits for the
    CanyonOS API to start it, on this Docker engine; True when Docker can't answer."""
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
