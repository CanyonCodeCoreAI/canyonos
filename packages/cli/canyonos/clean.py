# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Logic for `canyonos clean`: stop a workflow group, then remove its record, agent
images and its folder's `.canyon` and CanyonOS skills; with --workflow, one of its
workflows; with --all, everything CanyonOS put on this machine."""

import os
import shutil
import time

from canyonos import convert, deployment, records, selection, ui
from canyonos.constants import CANYON_DIR, DEPLOYMENT_CONFIG
from canyonos.errors import CommandError
from canyonos.init import docker_env
from canyonos.stop import (
    agent_images,
    ensure_api_for_stop,
    remove_images,
    report_deployment_resources,
    report_images,
    stop_all,
    stop_unused_stack,
    stopper,
)
from canyonos.sync import _report_apply, _running_state, run_sync
from canyonos.targets import target

# A replica gets 3 minutes to finish its requests before it is stopped.
_REPLICAS_STOP_SECONDS = 240

# What clean removes from a workflow folder: its port and `convert`'s skills there.
_SKILL_DIRS = tuple(spec["skill_dirs"]["local"] for spec in convert.AGENTS.values())
_LOCAL_FILES = (CANYON_DIR, *_SKILL_DIRS)


def _local_files(folder, names=_LOCAL_FILES):
    """The paths of `names` under `folder` that exist."""
    paths = (os.path.join(os.path.abspath(folder), path) for path in names)
    return [path for path in paths if os.path.lexists(path)]


def _remove_emptied_parents(path, root):
    """Remove the folders between `path` and `root` that its removal left empty."""
    root = os.path.abspath(root)
    parent = os.path.dirname(path)
    while parent != root and not os.listdir(parent):
        os.rmdir(parent)
        parent = os.path.dirname(parent)


def _remove_local_files(folder, names=_LOCAL_FILES):
    """Remove the `names` of the workflow in `folder`; False when one stayed."""
    removed_all = True
    for path in _local_files(folder, names):
        try:
            if os.path.islink(path):
                os.unlink(path)
            else:
                shutil.rmtree(path)
            _remove_emptied_parents(path, folder)
        except OSError as error:
            ui.warn(f"Could not remove {path}: {error}")
            removed_all = False
            continue
        ui.ok(f"Removed {path}.")
    return removed_all


def _remove_records(name):
    """Delete workflow group `name`'s record under `~/.canyonos/workflows/`, its
    `workflow_group.yaml` and its Redis password among them; False when it stayed."""
    records = deployment.state_dir(name)
    if os.path.realpath(os.getcwd()) == os.path.realpath(records):
        # Leave it: what runs next, like `docker compose`, needs a folder that exists.
        os.chdir(deployment.deployments_dir())
    try:
        shutil.rmtree(records)
    except FileNotFoundError:
        return True
    except OSError as error:
        ui.warn(f"Could not remove {records}: {error}")
        return False
    ui.ok(f"Removed {records}.")
    return True


def _cleaned_folders(target):
    """The folders on this machine `clean` removes files from for `target`, and which
    files: a recorded workflow group's workflows keep their `.canyon`."""
    if target.name in records.names():
        paths = records.workflow_paths(target.name)
        return [path for path in paths if os.path.isdir(path)], _SKILL_DIRS
    return [target.folder] if os.path.isdir(target.folder or "") else [], _LOCAL_FILES


def _report_deployment(target):
    """For `--dry-run`: report what `_clean_deployment` would remove; False when Docker
    couldn't list some of it."""
    ok = target.state is None or report_deployment_resources(
        [target.name], docker_env(target.state)
    )
    folders, names = _cleaned_folders(target)
    for folder in folders:
        for path in _local_files(folder, names):
            ui.would_remove(path)
    if os.path.isdir(deployment.state_dir(target.name)):
        ui.would_remove(deployment.state_dir(target.name))
    return report_images([agent_images(target.name)]) and ok


def _clean_deployment(target, stop):
    """Stop `target` with `stop` if it is deployed, then remove the skills `convert` put
    in its workflow folders (and `.canyon` for a folder no group records), its record
    under `~/.canyonos` and its agents' images; False when any of it stayed."""
    # Docker won't remove the image of a container that still runs.
    if target.state is not None and stop(target.state, target.name):
        ui.fail(f"{target.name} could not be stopped, so nothing of it was cleaned.")
        return False
    folders, names = _cleaned_folders(target)
    removed = all([_remove_local_files(folder, names) for folder in folders])
    if not folders:
        ui.hint(
            f"{target.name}'s folders are not on this machine any more, so only its "
            "deploy, records and images were removed."
        )
    records_removed = _remove_records(target.name)
    failures = remove_images([agent_images(target.name)])
    for failure in failures:
        ui.warn(failure)
    return removed and records_removed and not failures


def _candidates():
    """Every recorded workflow group, and the current folder's when it holds something to
    clean and isn't deployed."""
    deployed = selection.recorded_deployments()
    here = selection.current_deployment()
    if _local_files(here.folder) and here.name not in {p.name for p in deployed}:
        return [*deployed, here]
    return deployed


def run_clean(all_deployments=False, refs=(), dry_run=False):
    """Run `canyonos clean` on the workflow groups `refs` name or `selection.choose`
    picks; False when one wasn't found or couldn't be fully removed. `dry_run` only
    reports what would be."""
    if all_deployments:
        return stop_all(remove_everything=True, dry_run=dry_run)
    choice = selection.choose("clean", refs, _candidates())
    ui.json_result["workflow_groups"] = [target.name for target in choice.deployments]
    if not choice.deployments:
        if choice.ok:
            ui.say(
                "Nothing to clean: there is no workflow group, and this folder holds no "
                "CanyonOS workflow."
            )
        return choice.ok
    if dry_run:
        reported = [_report_deployment(target) for target in choice.deployments]
        return all(reported) and choice.ok
    deployed = [target for target in choice.deployments if target.state is not None]
    if deployed:
        ensure_api_for_stop()
    stop = stopper(choice)
    cleaned = [_clean_deployment(target, stop) for target in choice.deployments]
    if deployed and not stop_unused_stack(deployed):
        cleaned.append(False)
    if not all(cleaned):
        ui.fail("Clean incomplete; see the warnings above.")
        return False
    ui.ok("Clean complete.")
    return choice.ok


def run_clean_workflow(ref, dry_run=False):
    """Run `canyonos clean --workflow`: drop the workflow `ref` names, by name,
    workflow_id (or its start) or folder, from the workflow group's record, with its
    `config/`, then from the running workflow group, whose other workflows keep running,
    and on Docker its images once its replicas stopped. Returns True once done; raises
    when `ref` names no single workflow, or its only one. `dry_run` only reports what
    would be removed."""
    name = deployment.deployment_name()
    entries = records.workflows(name)
    ids = [
        entry["workflow_id"]
        for entry in entries
        if ref == entry["name"] or entry["workflow_id"].startswith(ref)
    ]
    if not ids and any(entry["path"] == ref for entry in entries):
        ids = [records.pick_workflow(name, ref, "clean")]
    if len(ids) != 1:
        raise CommandError(
            f"`{ref}` names {len(ids)} workflows of {name}: name one by its name, its "
            "ID (or its start) or its folder. It has "
            f"{', '.join(entry['name'] for entry in entries)}.",
            "ambiguous" if ids else "not_found",
        )
    kept = {
        entry["workflow_id"]: entry["path"]
        for entry in entries
        if entry["workflow_id"] != ids[0]
    }
    removed = deployment.workflow_names_by_id()[ids[0]]
    if not kept:
        raise RuntimeError(
            f"{removed} is {name}'s only workflow: clean the workflow group with "
            "`canyonos clean` instead."
        )
    record = os.path.join(deployment.state_dir(), removed)
    images = target().workflow_images(name, removed)
    if dry_run:
        ui.would_remove(f"workflow {removed} and its replicas from {name}")
        ui.would_remove(record)
        return not images or report_images(images)
    deployment.save_workflows(DEPLOYMENT_CONFIG, kept)
    shutil.rmtree(record, ignore_errors=True)
    ui.ok(f"Removed {removed} from {name}.")
    state = _running_state()
    if state is not None:
        status = run_sync(deployment.workflow_folders(kept), only=set())
        if not status:
            return False
        _report_apply(state, status)
    if not images:
        return True
    deadline = time.monotonic() + (_REPLICAS_STOP_SECONDS if state else 0)
    with ui.status(f"Removing {removed}'s images once its replicas stop..."):
        while (failures := remove_images(images)) and time.monotonic() < deadline:
            time.sleep(2)
    for failure in failures:
        ui.fail(failure)
    return not failures
