# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Logic for `canyonos list` and `context --set-group`: the workflow groups here, and
the one picked to act on from a folder that is no group's, kept by name in
`~/.canyonos/context.json` beside the environment `--set-env` picked."""

import json
import os
from pathlib import Path

from canyonos import records, selection, ui
from canyonos.deployment import deployments_dir
from canyonos.api import is_running, require_state, workflow_group_status
from canyonos.targets import target_named

CONTEXT_FILE = Path.home() / ".canyonos" / "context.json"
PICK_AGAIN = (
    "See the workflow groups with `canyonos list`, then pick one with "
    "`canyonos context --set-group <workflow group>`, or `canyonos context --clear`."
)


def _read_context():
    """What `~/.canyonos/context.json` holds, or an empty dict when there is no file."""
    try:
        saved = json.loads(CONTEXT_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise RuntimeError(
            f"Could not read {CONTEXT_FILE}: {e}. " + PICK_AGAIN
        ) from None
    if not isinstance(saved, dict):
        raise RuntimeError(f"Could not read {CONTEXT_FILE}. " + PICK_AGAIN)
    return saved


def _save_context(key, value):
    """Set `key` in `~/.canyonos/context.json` to `value`, or remove it when `value` is
    None, keeping the other keys. Remove the file when no key is left. A file the CLI
    cannot read is replaced."""
    try:
        saved = _read_context()
    except RuntimeError:
        saved = {}
    if value is None:
        saved.pop(key, None)
    else:
        saved[key] = value
    if not saved:
        CONTEXT_FILE.unlink(missing_ok=True)
        return
    CONTEXT_FILE.parent.mkdir(parents=True, exist_ok=True)
    CONTEXT_FILE.write_text(json.dumps(saved, indent=2), encoding="utf-8")


def _saved_text(key):
    """The text `~/.canyonos/context.json` keeps under `key`, or None."""
    value = _read_context().get(key)
    if value is not None and not isinstance(value, str):
        raise RuntimeError(f"Could not read `{key}` in {CONTEXT_FILE}. " + PICK_AGAIN)
    return value


def _selected_name():
    """The name of the selected workflow group, or None when none is selected."""
    return _saved_text("deployment")


def selected_environment():
    """The name of the environment `canyonos context --set-env` picked, or None."""
    return _saved_text("environment")


def save_environment(name):
    """Keep `name` as the selected environment, or forget it when `name` is None."""
    _save_context("environment", name)


def selected_deployment():
    """The selected workflow group, or None when none is selected; raise RuntimeError
    saying how to pick another when the selected one is no longer recorded on this
    machine."""
    name = _selected_name()
    if name is None:
        return None
    for recorded in selection.recorded_deployments():
        if recorded.name == name:
            return recorded
    raise RuntimeError(
        f"The selected workflow group `{name}` is no longer recorded on this machine. "
        + PICK_AGAIN
    )


def _deployed(recorded):
    """The deploy of `recorded` as its own target finds it on this machine, without
    asking the CanyonOS API: a dict whose `auth_disabled` is true when it has no API
    key, or None when it isn't deployed."""
    where = target_named(records.target(recorded.name) or "docker")
    return where.deployed(recorded.name)


def _running(recorded, deployed):
    """Whether the deploy of `recorded` runs, as `canyonos status` asks its target's
    CanyonOS API from its record: None when it isn't `deployed`, "unknown" when the API
    can't say."""
    if deployed is None:
        return None
    here = os.getcwd()
    try:
        records.enter(recorded.name)
        return is_running(workflow_group_status(require_state()))
    # An ApiError, or on venv an API that won't start.
    except RuntimeError:
        return "unknown"
    finally:
        os.chdir(here)


def _describe(recorded, selected_name):
    """One line of `canyonos list`: its name, ID, whether its deploy runs, unknown when
    the CanyonOS API can't say, and marks for a deploy with no API key and for the
    selected workflow group."""
    deployed = _deployed(recorded)
    running = _running(recorded, deployed)
    marks = [
        {None: "not deployed", True: "running", False: "not running"}.get(
            running, "unknown (API down)"
        )
    ]
    if (deployed or {}).get("auth_disabled"):
        marks.append("(unauthenticated)")
    if recorded.name == selected_name:
        marks.append("(selected)")
    return [recorded.name, recorded.id or "no ID recorded", " ".join(marks)]


def _entry(recorded, selected_name, status=True):
    """What `canyonos list --json` says of one workflow group: `running` is true, false,
    "unknown" when the CanyonOS API can't say, or null when it isn't deployed; without
    `status`, "unchecked" for a deployed one, as the API isn't asked."""
    deployed = _deployed(recorded)
    if status:
        running = _running(recorded, deployed)
    else:
        running = None if deployed is None else "unchecked"
    return {
        "name": recorded.name,
        "workflow_group_id": recorded.id,
        "record": recorded.folder,
        "deployed": deployed is not None,
        "running": running,
        "unauthenticated": bool((deployed or {}).get("auth_disabled")),
        "selected": recorded.name == selected_name,
        "target": records.target(recorded.name),
        "workflows": records.workflows(recorded.name),
    }


def _show(recorded, selected_name):
    """Show one line per workflow group of `recorded`, or how to deploy one when there is
    none."""
    if not recorded:
        ui.say(
            "No workflow group on this machine. Deploy one with "
            "`canyonos deploy <workflow folder>`."
        )
        return
    rows = [_describe(deployment, selected_name) for deployment in recorded]
    widths = [max(len(row[column]) for row in rows) for column in range(2)]
    for name, deployment_id, marks in rows:
        ui.say(f"* {name:<{widths[0]}}  {deployment_id:<{widths[1]}}  {marks}")


def run_list(as_json=False, status=True):
    """Run `canyonos list`; `as_json` prints one JSON object for scripts and the desktop
    app, and `status` asks the CanyonOS API whether each deploy runs (on Kubernetes, a
    port-forward each)."""
    recorded = selection.recorded_deployments()
    selected_name = _selected_name()
    if as_json:
        ui.write(
            json.dumps(
                {
                    "workflow_groups": [
                        _entry(d, selected_name, status) for d in recorded
                    ],
                    "selected": selected_name,
                    "records_dir": deployments_dir(),
                },
                indent=2,
            )
            + "\n"
        )
        return True
    _show(recorded, selected_name)
    if selected_name and selected_name not in {d.name for d in recorded}:
        ui.warn(
            f"The selected workflow group `{selected_name}` is no longer recorded on this "
            "machine. " + PICK_AGAIN
        )
    return True


def run_select_context(ref, clear=False):
    """Run `canyonos context --set-group`: remember the workflow group `ref` names (by
    name, folder name or ID or its start, as `stop` takes it), or forget the pick with
    `clear`, keeping the environment. False when `ref` names none, or several."""
    if clear:
        _save_context("deployment", None)
        ui.ok("No workflow group is selected.")
        return True
    if ref is None:
        ui.fail("Name the workflow group to select, or pass --clear. " + PICK_AGAIN)
        return False
    choice = selection.choose("select-context", [ref], selection.recorded_deployments())
    if not choice.ok:
        ui.hint("See the workflow groups with `canyonos list`.")
        return False
    picked = choice.deployments[0]
    _save_context("deployment", picked.name)
    ui.ok(f"Selected {picked.name}")
    ui.hint(
        "stop, clean, status, logs, test, sync, curl, config, doctor, chat and serve "
        "act on it from any folder that is no workflow group's; a name or a workflow "
        "group's folder still wins."
    )
    return True
