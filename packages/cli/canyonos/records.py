# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
The record of each workflow group on this machine: `~/.canyonos/workflows/<group>/`,
with its `workflow_group.yaml`, each workflow's `config/`, its last deploy's state and
its CA. `canyonos deploy` keeps the group's settings there, not where it runs.
"""

import hashlib
import os
import shutil
import tempfile

from canyonos import ui, workflow_group
from canyonos.constants import (
    WORKFLOW_GROUP_CONFIG,
    workflow_group_config_path,
    load_yaml,
    read_config,
    round_trip_yaml,
    workflow_folder,
    write_config,
)
from canyonos.errors import CommandError
from canyonos.workflow_group import ID_PREFIX_LENGTH
from canyonos_shared.workflow_files import is_inside
from utils.tui import can_prompt, select_menu


def _config(name):
    """The `workflow_group.yaml` of record `name`, loaded, or {}."""
    config = read_config(
        os.path.join(workflow_group.records_dir(), name, WORKFLOW_GROUP_CONFIG)
    )
    return config if isinstance(config, dict) else {}


def names():
    """The name of every workflow group recorded on this machine."""
    try:
        entries = sorted(os.listdir(workflow_group.records_dir()))
    except FileNotFoundError:
        return []
    return [
        name
        for name in entries
        if not name.startswith(".")
        and any(
            os.path.isfile(os.path.join(workflow_group.records_dir(), name, file))
            for file in (WORKFLOW_GROUP_CONFIG, "state.json")
        )
    ]


def workflow_paths(name):
    """The absolute folder of each workflow record `name` lists."""
    workflows = _config(name).get("workflows") or {}
    return {
        os.path.abspath(entry["path"])
        for entry in workflows.values()
        if isinstance(entry, dict) and entry.get("path")
    }


def workflow_group_id(name):
    """The `workflow_group_id` of record `name`, or None when it has none."""
    return _config(name).get("workflow_group_id")


def workflows(name):
    """Each workflow record `name` lists: its name, workflow_id and absolute folder."""
    entries = _config(name).get("workflows") or {}
    return [
        {
            "name": workflow,
            "workflow_id": entry.get("workflow_id"),
            "path": os.path.abspath(entry["path"]),
        }
        for workflow, entry in entries.items()
        if isinstance(entry, dict) and entry.get("path")
    ]


def deploy_mode(name):
    """The `deploy_mode` record `name` sets, as written, or None when it sets none."""
    return _config(name).get("deploy_mode")


def target(name):
    """The `target` record `name` deploys to: venv without one, None when its config
    names no target CanyonOS knows or can't be read."""
    try:
        return workflow_group.configured_target(
            os.path.join(workflow_group.records_dir(), name, WORKFLOW_GROUP_CONFIG)
        )
    except RuntimeError:
        return None


def _by_id(workflow_group_id):
    """The record of the workflow group `workflow_group_id`, or None."""
    for name in names():
        if _config(name).get("workflow_group_id") == workflow_group_id:
            return name
    return None


def _by_paths(paths):
    """The record whose workflows are exactly the folders `paths`, or None."""
    for name in names():
        if workflow_paths(name) == paths:
            return name
    return None


def _matches(ref):
    """The records `ref` names: by name, with or without the start of its ID, by
    workflow_group_id, else by the start of one."""
    refs = {ref, workflow_group.normalise(ref)}
    matches = [
        name
        for name in names()
        if refs & {name, name.rsplit("-", 1)[0], _config(name).get("workflow_group_id")}
    ]
    return matches or [
        name
        for name in names()
        if str(_config(name).get("workflow_group_id") or "").startswith(ref)
    ]


def resolve(ref, missing_ok=False):
    """The record `ref` names (see `_matches`). Raises when it names several, and when it
    names none, unless `missing_ok`: then None."""
    matches = _matches(ref)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise CommandError(
            f"`{ref}` matches {len(matches)} workflow groups ({', '.join(matches)}); "
            "name one by its ID.",
            "ambiguous",
        )
    if missing_ok:
        return None
    raise CommandError(
        f"No workflow group is named `{ref}` or has an ID starting with it. See them "
        "with `canyonos list`.",
        "not_found",
    )


def matching_cwd():
    """The records the folder the command runs from belongs to: one of their workflow
    folders, a folder inside one, or a folder that holds one."""
    here = os.path.abspath(os.getcwd())

    def related(path):
        return is_inside(path, here, follow_symlinks=False) or is_inside(
            here, path, follow_symlinks=False
        )

    return [name for name in names() if any(map(related, workflow_paths(name)))]


def enter(name):
    """Run the rest of the command from record `name`'s folder."""
    os.chdir(os.path.join(workflow_group.records_dir(), name))


def _seed():
    """The `workflow_group.yaml` of the folder the command runs from, which a new record
    starts from, or None. Raises when it is still under its old name."""
    path = os.path.abspath(workflow_group_config_path())
    return path if os.path.isfile(path) else None


def _create(seed, folders, name=None):
    """Make the record of a new workflow group for workflow `folders` from the config at
    `seed` and its `.env`, if any; named `name`, else after the seed's folder or first
    workflow. Returns its name; if a folder isn't a workflow, raises and makes none."""
    # Imported here: deploy imports this module.
    from canyonos.deploy import require_workflow_group_id, save_workflow_group_config

    if seed:
        load_yaml(seed, round_trip_yaml().load)
        require_workflow_group_id(seed)
    base = name or os.path.basename(os.path.dirname(seed) if seed else folders[0])
    # Its own staging folder: two deploys may make records at once.
    os.makedirs(workflow_group.records_dir(), exist_ok=True)
    staging = tempfile.mkdtemp(prefix=".new-", dir=workflow_group.records_dir())
    config_path = os.path.join(staging, WORKFLOW_GROUP_CONFIG)
    if seed:
        shutil.copyfile(seed, config_path)
        _absolute_workflow_paths(config_path, os.path.dirname(seed))
        if _by_id(read_config(seed).get("workflow_group_id")):
            # Another workflow group started from this seed: this one gets its own ID.
            _drop_workflow_group_id(config_path)
        seed_env = os.path.join(os.path.dirname(seed), ".env")
        if os.path.isfile(seed_env):
            record_env = os.path.join(staging, ".env")
            shutil.copyfile(seed_env, record_env)
            os.chmod(record_env, 0o600)
    save_workflow_group_config(config_path)
    workflow_group_id = read_config(config_path)["workflow_group_id"]
    name = f"{workflow_group.normalise(base)}-{workflow_group_id[:ID_PREFIX_LENGTH]}"
    record = os.path.join(workflow_group.records_dir(), name)
    # A deploy from outside a record leaves its state there without a config.
    holds_state = os.path.isdir(record)
    shutil.copytree(staging, record, dirs_exist_ok=True)
    shutil.rmtree(staging)
    typed_in = os.getcwd()
    enter(name)
    try:
        ids = workflow_group.workflow_ids(folders)
        workflow_group.workflow_folders(ids)
        workflow_group.save_workflows(WORKFLOW_GROUP_CONFIG, ids)
    except BaseException:
        # Out of it first: Windows refuses to remove the folder a process runs in.
        os.chdir(typed_in)
        if holds_state:
            os.unlink(os.path.join(record, WORKFLOW_GROUP_CONFIG))
        else:
            shutil.rmtree(record)
        raise
    finally:
        os.chdir(typed_in)
    legacy = os.path.join(workflow_group.legacy_deployments_dir(), name)
    if os.path.isdir(legacy):
        for entry in os.listdir(legacy):
            shutil.move(os.path.join(legacy, entry), os.path.join(record, entry))
        os.rmdir(legacy)
    if seed:
        copied = (
            " and the .env beside it"
            if os.path.isfile(os.path.join(record, ".env"))
            else ""
        )
        ui.note(
            f"Workflow group {name} starts from {seed}{copied}; it now lives in {record}"
        )
    return name


def _drop_workflow_group_id(config_path):
    yaml_rt = round_trip_yaml()
    data = load_yaml(config_path, yaml_rt.load)
    if isinstance(data, dict) and data.pop("workflow_group_id", None):
        write_config(config_path, data, yaml_rt)


def _absolute_workflow_paths(config_path, seed_dir):
    """Write each `workflows:` path of the config at `config_path`, relative to
    `seed_dir`, as an absolute path."""
    yaml_rt = round_trip_yaml()
    data = load_yaml(config_path, yaml_rt.load)
    workflows = data.get("workflows") if isinstance(data, dict) else None
    if not isinstance(workflows, dict):
        return
    for entry in workflows.values():
        if isinstance(entry, dict) and entry.get("path"):
            entry["path"] = os.path.abspath(os.path.join(seed_dir, entry["path"]))
    write_config(config_path, data, yaml_rt)


def pick_workflow(name, path, action="replace"):
    """The workflow_id of record `name`'s workflow from folder `path` that a deploy or
    sync of it acts on, as `action` says: its only one, else the one the user picks."""
    ids = [
        entry["workflow_id"]
        for entry in (_config(name).get("workflows") or {}).values()
        if os.path.abspath(entry["path"]) == path
    ]
    if len(ids) == 1:
        return ids[0]
    listed = ", ".join(workflow_id[:ID_PREFIX_LENGTH] for workflow_id in ids)
    if not can_prompt():
        raise CommandError(
            f"{path} has {len(ids)} workflows in {name} ({listed}): run this from a "
            f"terminal to pick the one to {action}.",
            "needs_terminal",
        )
    picked = select_menu(
        [(workflow_id, workflow_id) for workflow_id in ids],
        title=f"{action.capitalize()} which workflow from {path}?",
    )
    if picked is None:
        raise RuntimeError("No workflow picked.")
    return picked


def find_for_deploy(folders, ref=None):
    """The record `canyonos deploy` acts on for these arguments (see
    `enter_for_deploy`), or None when it would make a new one."""
    if ref:
        name = resolve(ref, missing_ok=True)
        if name is None and not folders:
            raise CommandError(
                f"No workflow group is named `{ref}`. Make it by giving its workflow "
                f"folders: `canyonos deploy <folder>... --workflow-group {ref}`.",
                "not_found",
            )
        return name
    if not folders:
        raise CommandError(
            "Name the workflow folders to deploy, or the workflow group to "
            "redeploy with --workflow-group.",
            "invalid_input",
        )
    seed = _seed()
    seed_id = read_config(seed).get("workflow_group_id") if seed else None
    return (seed_id and _by_id(seed_id)) or _by_paths(
        set(map(os.path.abspath, folders))
    )


def enter_for_deploy(folders, ref=None, add=False):
    """Enter the record `canyonos deploy` acts on, making it if needed; return the
    record's and `folders`' absolute workflow folders, and the workflow_ids `folders`
    replace: None without `folders`, none with `add`. `ref` is the --workflow-group."""
    paths = {os.path.abspath(folder) for folder in folders}
    seed = _seed()
    name = find_for_deploy(folders, ref)
    if name is None:
        name = _create(seed, [os.path.abspath(f) for f in folders], name=ref)
    elif seed:
        ui.note(
            f"Deploying {name} as {os.path.join(workflow_group.records_dir(), name, WORKFLOW_GROUP_CONFIG)} "
            f"sets it; {seed} is not read."
        )
    recorded = workflow_paths(name)
    replaced = None
    if not folders:
        if not recorded:
            raise CommandError(
                f"{name} records no workflow folder: name the ones to deploy, "
                f"`canyonos deploy <folder>... --workflow-group {name}`.",
                "invalid_input",
            )
        folders = sorted(recorded)
    else:
        replaced = set()
        for path in sorted(set() if add else paths & recorded):
            replaced.add(workflow_id := pick_workflow(name, path))
            if paths != recorded:
                ui.warn(
                    f"{path} is already in {name}: this replaces its workflow "
                    f"{workflow_id[:ID_PREFIX_LENGTH]}."
                )
        folders = sorted(recorded | paths)
    folders = [os.path.abspath(folder) for folder in folders]
    enter(name)
    return folders, replaced


def pick(here, selected):
    """The record a command that names none acts on: the only one of `here` (the
    folder's records), else `selected` (the `context --set-group` pick) if in `here` or
    `here` is empty, else None. Raises if `here` has several and none is `selected`."""
    if len(here) == 1:
        return here[0]
    if selected is not None and (not here or selected in here):
        return selected
    if here:
        raise CommandError(
            f"This folder belongs to {len(here)} workflow groups ({', '.join(here)}): "
            "name one, or pick one with `canyonos context --set-group <workflow group>`.",
            "ambiguous",
        )
    return None


def enter_for_command(selected):
    """Enter the record `pick` picks for the folder the command runs from and
    `selected`, and return its name; leave the folder as it is when there is none."""
    picked = pick(matching_cwd(), selected)
    if picked is not None:
        enter(picked)
    return picked


def workflow_config_dir(name):
    """The `config/` the record of the workflow group this command acts on keeps for its
    workflow `name`: the one a deploy uploads, whether or not it is there yet."""
    return os.path.join(workflow_group.state_dir(), name, "config")


def import_workflow_configs(workflows, prune=True, replaced=()):
    """Copy the `config/` of each of `workflows` (name to folder) into the record until
    its first deploy (`mark_deployed`), or again if in `replaced`; after that, only warn
    if the folder's copy changed. With `prune`, remove copies of dropped workflows."""
    for name, folder in workflows.items():
        source = os.path.join(workflow_folder(folder), "config")
        kept = workflow_config_dir(name)
        stamp = _stamp_path(name)
        changed = os.path.isdir(source) and (
            not os.path.isfile(stamp) or _read(stamp) != _fingerprint(source)
        )
        if changed and (name in replaced or not os.path.isfile(stamp)):
            shutil.rmtree(kept, ignore_errors=True)
            shutil.copytree(source, kept)
            ui.note(f"{name}'s config now lives in {kept}; edit it there.")
        elif changed:
            ui.warn(
                f"{source} changed since {name} was first deployed, so it is not "
                f"deployed: {kept} is. Edit that one."
            )
    if not prune:
        return
    for entry in os.listdir(workflow_group.state_dir()):
        config = os.path.join(workflow_group.state_dir(), entry, "config")
        if entry not in workflows and os.path.isdir(config):
            shutil.rmtree(os.path.join(workflow_group.state_dir(), entry))


def mark_deployed(workflows):
    """Note that `workflows` (name to folder) deployed with their record's `config/`,
    so it is no longer replaced from their folders: keep the fingerprint of each
    folder's `config/` as it is now, the one later changes are told against."""
    for name, folder in workflows.items():
        stamp = _stamp_path(name)
        if os.path.isfile(stamp):
            continue
        source = os.path.join(workflow_folder(folder), "config")
        with open(stamp, "w", encoding="utf-8") as f:
            f.write(_fingerprint(source) if os.path.isdir(source) else "")


def _stamp_path(name):
    """Where the record keeps the fingerprint of workflow `name`'s folder `config/`
    as of its first deploy."""
    return os.path.join(
        os.path.dirname(workflow_config_dir(name)), "deployed-from.sha256"
    )


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _fingerprint(folder):
    """A SHA-256 of every file under `folder`, by its path in it."""
    digest = hashlib.sha256()
    for directory, dirnames, filenames in sorted(os.walk(folder)):
        dirnames.sort()
        for filename in sorted(filenames):
            path = os.path.join(directory, filename)
            digest.update(os.path.relpath(path, folder).encode() + b"\0")
            with open(path, "rb") as f:
                digest.update(f.read() + b"\0")
    return digest.hexdigest()
