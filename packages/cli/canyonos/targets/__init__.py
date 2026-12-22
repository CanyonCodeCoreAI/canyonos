# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Where this folder's workflow group runs, as the CLI reaches it from this machine.

`target()` picks the module on each call, from the `target` in workflow_group.yaml:
`docker` (Docker on this machine, the default), `kubernetes` (the cluster the current
kubectl context points at) or `venv` (processes on this machine). Every command asks
it what differs between them instead of comparing the target itself: outside this
package no module compares `configured_target()`, except
the config check in deployment.py.

Each module provides:

| Name | What it answers |
| --- | --- |
| `state()` | How `canyonos.api` reaches the CanyonOS API that runs this folder's workflow group: its `workflow_group_id`, and for an API that is not Docker's here its `api_url` and `api_headers`, `clean_timeout` (seconds a stop may take), and for its errors `api_name`, `older_api_fix` (an API older than this CLI) and `other_release` (one on another release: who runs it and the fix) |
| `add_default_settings(config)` | When `deploy --target` sets it: adds what the workflow group's settings `config` lack, the local cluster's `kubernetes:` block on Kubernetes; nothing on Docker |
| `ensure_ready()` | Before `deploy` changes anything: starts Docker here unless it runs, and raises `DockerUnavailableError` when it can't, or when the workflow group's Redis outlived its internal CA; nothing on Kubernetes; on venv raises when this checkout's CLI lacks bun |
| `asks_for_resources()` | Whether `deploy` lets the user edit each agent's resources before it uploads: on Docker and Kubernetes; venv, a quick local run, keeps the default limits |
| `bring_up(key, banner)` | Before `deploy` uploads: starts the CanyonOS API here, creates the Global Controller with the API key `key` (on venv writes its env for the API to start it with), and registers the workflow group with the API; nothing on Kubernetes |
| `reachable_url(url, state)` | `url`, one the CanyonOS API reports, as `canyonos.api` reaches it from this machine: on Kubernetes through this machine's forward when it names the cluster's in-cluster API Service; unchanged on Docker and venv |
| `router_api_url()` | The address of the CanyonOS API a router reads the workflow group through, which `deploy` registers with each router its workflows name after the upload |
| `dashboard_running()` | Whether the dashboard runs, for `deploy`, which starts it or, in toy mode, leaves it to `canyonos serve` when it doesn't: on Docker here, always on Kubernetes and venv |
| `start_dashboard_in_background()` | Starts the dashboard while `deploy` waits for the deploy, when it isn't running: on Docker; nothing on Kubernetes or venv |
| `stop(refs, from_folder)`, `clean(refs)` | `canyonos stop` and `clean` for the workflow groups on it that `refs` names, else this folder's, `from_folder` when `refs` names this folder's, each unregistered from its routers first; True once done |
| `serve()` | `canyonos serve`; its exit code |
| `open_dashboard()` | The dashboard's URL and its API's URL (None when unknown) for `canyonos dashboard`, or None when no dashboard runs |
| `start_dashboard()` | The dashboard's URL once `deploy` started or found it; raises when it cannot; None on venv, which runs none |
| `dashboard_url()` | The dashboard's URL here now, or None, for `status` |
| `upload_warnings(config_text)` | Warnings about the workflow group's config that `sync` shows before an upload |
| `doctor_before_deploy()` | `doctor` when no workflow group runs: Docker's checks, or a hint to deploy on Kubernetes and venv; True when they passed |
| `doctor_after_deploy()` | `doctor`'s checks besides the workflow group's own once it runs, True or False for each: the CanyonOS API and dashboard on Docker, none on Kubernetes or venv |
| `place()` | Where it runs, as `status --json` reports it under `kubernetes`, or None |

To add a target, add a module that provides these names, its line in `TARGETS`, and its
name in canyonos_shared/targets.py, the list core's config check reads.

The package's own `stop(all_deployments, refs, from_folder)` and
`clean(all_deployments, refs, from_folder, yes)` call the `stop` or `clean` of each
workflow group's own target, and with `all_deployments` Docker's `stop_all()` or
`clean_all(yes)`, which act on every workflow group on this machine; True once all are
done.
"""

import importlib
import os
from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol, cast

# Each target's module, by its name. A literal, which `bun run interfaces:check` reads.
TARGETS = {
    "docker": "canyonos.targets.docker",
    "kubernetes": "canyonos.targets.kubernetes",
    "venv": "canyonos.targets.venv",
}


class Target(Protocol):
    """The functions every target module defines, and the only ones commands may call."""

    def state(self): ...
    def add_default_settings(self, config): ...
    def ensure_ready(self): ...
    def asks_for_resources(self): ...
    def bring_up(self, key, banner): ...
    def reachable_url(self, url, state): ...
    def router_api_url(self): ...
    def dashboard_running(self): ...
    def start_dashboard_in_background(self): ...
    def stop(self, refs, from_folder): ...
    def clean(self, refs): ...
    def serve(self): ...
    def open_dashboard(self): ...
    def start_dashboard(self): ...
    def dashboard_url(self): ...
    def upload_warnings(self, config_text): ...
    def doctor_before_deploy(self): ...
    def doctor_after_deploy(self): ...
    def place(self): ...


def target(config_path=None) -> Target:
    """The target module of this folder's workflow group, or of the one whose
    workflow_group.yaml is at `config_path`. Imported only when asked for, so a command
    on Docker never loads the cluster's modules."""
    from canyonos.deployment import configured_target

    return target_named(configured_target(config_path))


def target_named(name) -> Target:
    """The module of the target `name`, one of TARGETS."""
    return cast(Target, importlib.import_module(TARGETS[name]))


def stop(all_deployments, refs, from_folder):
    """Run `canyonos stop` on each workflow group's own target, or on every workflow
    group on this machine with `all_deployments`; True once all are done."""
    if all_deployments:
        from canyonos.targets import docker

        return docker.stop_all()
    return _run_on_each_target(
        lambda where, refs: where.stop(refs, from_folder), refs, from_folder
    )


def clean(all_deployments, refs, from_folder, yes):
    """Run `canyonos clean` on each workflow group's own target, or remove everything
    CanyonOS put on this machine with `all_deployments`, asked first unless `yes`; True
    once all are done."""
    if all_deployments:
        from canyonos.targets import docker

        return docker.clean_all(yes)
    return _run_on_each_target(lambda where, refs: where.clean(refs), refs, from_folder)


def delete_each(refs, delete):
    """For `canyonos stop` or `clean`: run `delete` for this folder's workflow group, or
    from the record of each one `refs` names. A failure raises, or with several names is
    reported and the next goes on. True once each is deleted."""
    from canyonos import records, ui
    from canyonos.deployment import deployment_name

    names = [records.resolve(ref) for ref in refs]
    ui.json_result["workflow_groups"] = names or [deployment_name()]
    here, ok = os.getcwd(), True
    for name in names or [None]:
        if name:
            records.enter(name)
        try:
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
    """Run `command(target, refs)` with this folder's target when `refs` names no
    workflow group or names this folder's (`from_folder`); else once for each target
    the named workflow groups run on, with their names. A name that matches no record
    or several, or whose record's target can't be read, goes to Docker, which says so.
    `--json` lists the workflow groups of every run. True when every run returns
    True."""
    from canyonos import records, ui

    if not refs or from_folder:
        return command(target(), refs)
    refs_by_target = {}
    for ref in refs:
        try:
            name = records.resolve(ref, missing_ok=True)
        except RuntimeError:
            name = None  # several: Docker's choice lists each with its ID
        named_target = (records.target(name) if name else None) or "docker"
        refs_by_target.setdefault(named_target, []).append(ref)
    ok, listed = True, []
    for named_target, target_refs in refs_by_target.items():
        ui.json_result.pop("workflow_groups", None)
        try:
            ok = command(target_named(named_target), target_refs) and ok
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
