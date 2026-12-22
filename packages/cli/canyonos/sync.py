# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
Logic for `canyonos sync`: upload a workflow group through the CanyonOS API to its
Global Controller's /workspace volume, one gzip tar per workflow, and wait for it to
apply. The API deletes files the last upload had and this one lacks, but not its own.
"""

import contextlib
import os
import shutil
import tarfile
import tempfile
import time
from pathlib import Path


from canyonos import deployment, records, ui
from canyonos.api import (
    ApiError,
    NoDeployError,
    deploy_status,
    put_workflow,
    put_workflow_group,
    require_state,
    uploaded_workflows,
    workflow_group_status,
)
from canyonos.auth import group_api_key
from canyonos.targets import target
from canyonos.constants import (
    DEPLOYMENT_CONFIG,
    container_path,
    workflow_env_path,
    workflow_folder,
)
from canyonos.init import load_state

ENV_NAME = ".env"
# Key names a workflow needs; the upload check warns about ones its `.env` leaves unset.
ENV_EXAMPLE_NAME = ".env.example"
UPLOAD_EXCLUDES = (".git", ".venv", "node_modules", "__pycache__")


def workflow_archive(name, folder):
    """A temporary file, deleted once closed, holding a gzip tar of workflow `name`: the
    code in `folder` with the record's `config/` in place of its own, and its `.env` (a
    link followed). Skips UPLOAD_EXCLUDES and `.env*` files except `.env.example`."""
    root = os.path.abspath(workflow_folder(folder))
    config = records.workflow_config_dir(name)
    buffer = tempfile.TemporaryFile()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        _add_tree(archive, root, "", skip=("config",), keep=(ENV_EXAMPLE_NAME,))
        archive.add(config, "config", recursive=False)
        _add_tree(archive, config, "config")
        env_path = workflow_env_path(folder)
        if os.path.isfile(env_path):
            with open(env_path, "rb") as env_file:
                info = archive.gettarinfo(arcname=ENV_NAME, fileobj=env_file)
                archive.addfile(info, env_file)
    buffer.seek(0)
    return buffer


def _uploaded(name):
    """True when a file or folder called `name` goes into a workflow upload: it is not
    one of UPLOAD_EXCLUDES and not a `.env*` file, in any case, since a case-insensitive
    filesystem reads `.ENV` as `.env`."""
    folded = name.casefold()
    return folded not in UPLOAD_EXCLUDES and not folded.startswith(ENV_NAME)


def _add_tree(archive, base, prefix, skip=(), keep=()):
    """Add everything under `base` to `archive` under `prefix`, but what `_uploaded`
    leaves out at any depth and the entries of `base` itself that `skip` names; the
    entries of `base` that `keep` names go in all the same."""

    def added(entry, at_top):
        if at_top and entry in skip:
            return False
        return _uploaded(entry) or (at_top and entry in keep)

    for directory, dirnames, filenames in os.walk(base, followlinks=False):
        at_top = directory == base
        dirnames[:] = [entry for entry in dirnames if added(entry, at_top)]
        filenames = [entry for entry in filenames if added(entry, at_top)]
        for entry in dirnames + filenames:
            path = os.path.join(directory, entry)
            relative = os.path.join(prefix, os.path.relpath(path, base))
            archive.add(path, container_path(relative), recursive=False)


def _wait_for_apply(state, generation):
    """Poll the CanyonOS API's status until it has applied `generation`, and return
    that answer; raise ApiError when that apply failed, including a Global Controller
    that would not start, or the API stops answering."""
    misses = 0
    while misses < 2:
        status = deploy_status(state)
        misses = 0 if status else misses + 1
        if status and status["applied_generation"] >= generation:
            last_apply = status["last_apply"]
            if not last_apply["ok"]:
                raise ApiError(last_apply["error"], code=last_apply["code"])
            return status
        time.sleep(1)
    raise ApiError("Could not reach the CanyonOS API.")


def run_sync(workflows, keep_other_workflows=False, api_key_hash=None, only=None):
    """Upload `workflows` and the group's config, `.env` and `api_key_hash` through the
    API, show its warnings and wait for the apply, returning the status; other workflows
    go unless `keep_other_workflows`, and with `only` just those and new ones upload."""
    state = require_state()
    label = f"Syncing {', '.join(workflows)}"
    ids = {
        name: workflow_id
        for workflow_id, name in deployment.workflow_names_by_id().items()
    }
    warnings = []
    try:
        with ui.status(f"{label}..."), contextlib.ExitStack() as archives:
            try:
                env_text = (
                    Path(ENV_NAME).read_text("utf-8")
                    if os.path.isfile(ENV_NAME)
                    else None
                )
                config = Path(DEPLOYMENT_CONFIG).read_text("utf-8")
                # Built first: a gap between uploads would let the container apply some.
                tars = {
                    name: archives.enter_context(workflow_archive(name, folder))
                    for name, folder in workflows.items()
                }
            except OSError as e:
                ui.fail(str(e))
                return False
            answer = put_workflow_group(
                state,
                config,
                env_text,
                None if keep_other_workflows else [ids[name] for name in workflows],
                api_key_hash,
            )
            warnings += answer["warnings"]
            warnings += target().upload_warnings(config)
            if only is not None:
                held = {w["workflow_id"] for w in uploaded_workflows(state)}
                tars = {
                    name: tar
                    for name, tar in tars.items()
                    if name in only or ids[name] not in held
                }
            for name, tar in tars.items():
                answer = put_workflow(state, ids[name], tar)
                warnings += answer["warnings"]
            for warning in warnings:
                ui.warn(warning)
            status = _wait_for_apply(state, answer["generation"])
    except ApiError as e:
        if not e.findings:
            raise
        for warning in [*warnings, *e.warnings]:
            ui.warn(warning)
        for finding in e.findings:
            ui.fail(finding)
            ui.blank()
        ui.fail(f"{len(e.findings)} error(s).")
        raise ApiError(
            "Fix the workflow errors `canyonos validate` reports, then rerun.",
            code=e.code,
        ) from None
    ui.ok("Sync complete.")
    return status


def _running_state():
    """The state of the workflow group's deploy, its CanyonOS API started; None, saying
    so, when it has none. Raises NoDeployError when nothing runs for it."""
    try:
        state = load_state()
    except FileNotFoundError:
        ui.say(
            "No workflow group running; changes apply on the next `canyonos deploy`."
        )
        return None
    if "api_url" not in state:
        from canyonos.stack import api_https
        from canyonos.serve import ensure_api

        ensure_api(api_https())
    if workflow_group_status(state) is None:
        raise NoDeployError(
            "Nothing is running for this workflow group. Run `canyonos stop` to clean up."
        )
    return state


def _report_apply(state, status):
    """Say what the Global Controller did with a sync's upload, by its `status`,
    following a start or restart until it is up."""
    action = ui.json_result["action"] = status["last_apply"]["action"]
    if action == "reload":
        ui.ok("Config reloaded.")
    elif action == "none":
        ui.say("Nothing changed.")
    else:
        # Imported here, since deploy imports this module.
        from canyonos.deploy import _watch_deploy

        _watch_deploy(
            state,
            serve=False,
            verbose=False,
            key=group_api_key(),
            printed=len(status["steps"]),
        )


def run_sync_and_reload(folders):
    """Run `canyonos sync`: upload the group's config and the workflows in `folders`,
    keeping its others, and have the Global Controller apply them. True once applied or
    when no deploy is recorded; raises ApiError when applying fails."""
    state = _running_state()
    if state is None:
        return True
    ids = deployment.workflow_ids(folders, new=False)
    name = deployment.deployment_name()
    picked = {records.pick_workflow(name, path, "sync") for path in set(ids.values())}
    workflows = deployment.workflow_folders(
        {workflow_id: ids[workflow_id] for workflow_id in picked}
    )
    records.import_workflow_configs(workflows, prune=False)
    status = run_sync(workflows, keep_other_workflows=True)
    if not status:
        return False
    records.mark_deployed(workflows)
    _report_apply(state, status)
    return True


def run_remove(ref):
    """Run `canyonos remove`: drop the workflow `ref` names, by name, workflow_id (or
    its start) or folder, from the workflow group's record, with its `config/`, then
    from the running workflow group, whose other workflows keep running. Returns True
    once applied; raises when `ref` names no single workflow, or its only one."""
    name = deployment.deployment_name()
    entries = records.workflows(name)
    ids = [
        entry["workflow_id"]
        for entry in entries
        if ref == entry["name"] or entry["workflow_id"].startswith(ref)
    ]
    if not ids and any(entry["path"] == ref for entry in entries):
        ids = [records.pick_workflow(name, ref, "remove")]
    if len(ids) != 1:
        raise RuntimeError(
            f"`{ref}` names {len(ids)} workflows of {name}: name one by its name, its "
            "ID (or its start) or its folder."
        )
    kept = {
        entry["workflow_id"]: entry["path"]
        for entry in entries
        if entry["workflow_id"] != ids[0]
    }
    removed = deployment.workflow_names_by_id()[ids[0]]
    if not kept:
        raise RuntimeError(
            f"{removed} is {name}'s only workflow: stop the workflow group with "
            "`canyonos stop` instead."
        )
    deployment.save_workflows(DEPLOYMENT_CONFIG, kept)
    shutil.rmtree(os.path.join(deployment.state_dir(), removed), ignore_errors=True)
    ui.ok(f"Removed {removed} from {name}.")
    state = _running_state()
    if state is None:
        return True
    status = run_sync(deployment.workflow_folders(kept), only=set())
    if not status:
        return False
    _report_apply(state, status)
    return True
