# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`target()` picks the target, `docker`, `kubernetes` or `venv`. Every command asks it
what differs between them instead of comparing the target itself: outside this package
no module compares `configured_target()`, except the config check in
workflow_group.py."""

import importlib
import os
from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol, cast

# `bun run interfaces:check` reads this literal.
TARGETS = {
    "docker": "canyonos.targets.docker",
    "kubernetes": "canyonos.targets.kubernetes",
    "venv": "canyonos.targets.venv",
}


class Target(Protocol):
    """The functions every target module defines, and the only ones commands may call."""

    def state(self): ...
    def deployed(self, name): ...
    def add_default_settings(self, config): ...
    def ensure_ready(self): ...
    def asks_for_resources(self): ...
    def bring_up(self, key, banner): ...
    def reachable_url(self, url, state): ...
    def router_api_url(self): ...
    def has_dashboard(self): ...
    def dashboard_running(self): ...
    def start_dashboard_in_background(self): ...
    def stop(self, refs, from_folder, dry_run): ...
    def clean(self, refs, dry_run): ...
    def workflow_images(self, name, workflow): ...
    def serve(self, restart): ...
    def start_dashboard(self): ...
    def dashboard_url(self): ...
    def upload_warnings(self, config_text): ...
    def health_checks(self): ...
    def place(self): ...


def target(config_path=None) -> Target:
    """The target module of this folder's workflow group, or of the one whose
    workflow_group.yaml is at `config_path`. Imported only when asked for, so a command
    on Docker never loads the cluster's modules."""
    from canyonos.workflow_group import configured_target

    return target_named(configured_target(config_path))


def target_named(name) -> Target:
    """The module of the target `name`, one of TARGETS."""
    return cast(Target, importlib.import_module(TARGETS[name]))


def stop(all_workflow_groups, refs, from_folder, dry_run):
    """Run `canyonos stop` on each workflow group's own target, or with
    `all_workflow_groups` on every workflow group and CanyonOS API on this machine;
    True once all are done. `dry_run` only reports what would be removed."""
    if all_workflow_groups:
        from canyonos import stack
        from canyonos.targets import docker, venv

        stopped = venv.stop_all(dry_run)
        if venv.VENV_DIR.exists() and not stack.has_started():
            return stopped
        return docker.stop_all(dry_run) and stopped
    return _run_on_each_target(
        lambda where, refs: where.stop(refs, from_folder, dry_run), refs, from_folder
    )


def clean(all_workflow_groups, refs, from_folder, yes, dry_run):
    """Run `canyonos clean` on each workflow group's own target, or remove everything
    CanyonOS put on this machine with `all_workflow_groups`, asked first unless `yes`;
    True once all are done. `dry_run` only reports what would be removed."""
    if all_workflow_groups:
        from canyonos.stop import confirm_clean_all
        from canyonos.targets import docker, venv

        if not dry_run and not yes and not confirm_clean_all():
            return False
        return venv.stop_all(dry_run) and docker.clean_all(dry_run)
    return _run_on_each_target(
        lambda where, refs: where.clean(refs, dry_run), refs, from_folder
    )


def delete_each(refs, delete, dry_run):
    """For `canyonos stop` or `clean`: run `delete` for this folder's workflow group, or
    from the record of each one `refs` names. A failure raises, or with several names is
    reported and the next goes on. True once each is deleted. `dry_run` only reports
    each."""
    from canyonos import records, ui
    from canyonos.workflow_group import workflow_group_name

    names = [records.resolve(ref) for ref in refs]
    ui.json_result["workflow_groups"] = names or [workflow_group_name()]
    here, ok = os.getcwd(), True
    for name in names or [None]:
        if name:
            records.enter(name)
        try:
            if dry_run:
                ui.would_remove(
                    f"workflow group {workflow_group_name()} and its replicas"
                )
            else:
                delete()
        except RuntimeError as error:
            if len(names) < 2:
                raise
            ui.fail(error)
            ok = False
        finally:
            os.chdir(here)
    return ok


def _run_on_each_target(command: Callable[[Target, list], bool], refs, from_folder):
    """Run `command(target, refs)` on this folder's target when `refs` is empty or
    `from_folder`, else once per target the named groups run on, merging their `--json`
    groups; names it can't resolve go to Docker. A failure raises, or with several
    targets is reported and the next goes on. True when every run returns True."""
    from canyonos import records, ui

    if not refs or from_folder:
        return command(target(), refs)
    refs_by_target = {}
    for ref in refs:
        try:
            name = records.resolve(ref, missing_ok=True)
        except RuntimeError:
            name = None
        named_target = (records.target(name) if name else None) or "docker"
        refs_by_target.setdefault(named_target, []).append(ref)
    ok, listed = True, []
    for named_target, target_refs in refs_by_target.items():
        ui.json_result.pop("workflow_groups", None)
        try:
            ok = command(target_named(named_target), target_refs) and ok
        except RuntimeError as error:
            if len(refs_by_target) < 2:
                raise
            ui.fail(error)
            ok = False
        finally:
            listed.extend(ui.json_result.get("workflow_groups", []))
            ui.json_result["workflow_groups"] = listed
    return ok


if TYPE_CHECKING:
    from canyonos.targets import docker, kubernetes, venv

    # ty fails here when a target module stops matching Target.
    _DOCKER: Target = docker
    _KUBERNETES: Target = kubernetes
    _VENV: Target = venv
