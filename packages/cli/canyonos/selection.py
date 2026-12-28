# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
The workflow groups `canyonos stop` and `canyonos clean` act on, from any folder. A
deploy's state stays in its record until a stop removes it, so one whose Global
Controller died is still listed as deployed.
"""

import os
from dataclasses import dataclass

from canyonos import workflow_group, records, ui
from canyonos.constants import (
    WORKFLOW_GROUP_CONFIG,
    workflow_group_config_path,
    read_config,
)
from canyonos.errors import CommandError
from canyonos.init import load_state
from canyonos.usage.consent import is_interactive
from utils.tui import multi_select_menu


@dataclass(frozen=True)
class WorkflowGroup:
    """A workflow group on this machine: its name (`<folder>-<start of its ID>`, which
    names its Docker group and record), its workflow_group_id, its record's folder, and
    its deploy's state, None when it isn't deployed."""

    name: str
    id: str | None
    folder: str | None
    state: dict | None

    @property
    def label(self):
        where = self.folder or "folder not recorded"
        deployed = "" if self.state is not None else " · not deployed"
        return f"{self.name} · {where}{deployed}"

    def named(self, ref):
        """True when `ref` is this workflow group's full ID, name, or name without the
        start of its ID, as the folder it is named after is called."""
        return ref in (self.id, self.name, self.name.rsplit("-", 1)[0])


def recorded_workflow_groups():
    """Every workflow group recorded on this machine, by name. An unreadable state file
    raises RuntimeError, naming the file to remove."""
    workflow_groups = []
    for name in records.names():
        try:
            state = load_state(workflow_group.state_path(name))
        except FileNotFoundError:
            state = None
        config = read_config(
            os.path.join(workflow_group.state_dir(name), WORKFLOW_GROUP_CONFIG)
        )
        workflow_groups.append(
            WorkflowGroup(
                name,
                (state or {}).get("workflow_group_id")
                or config.get("workflow_group_id"),
                workflow_group.state_dir(name),
                state,
            )
        )
    return workflow_groups


@dataclass(frozen=True)
class Choice:
    """The workflow groups a command acts on. `confirmed` when the user named or ticked
    them, rather than they being the only candidate; `ok` is False when a ref failed,
    or the choice was cancelled."""

    workflow_groups: list[WorkflowGroup]
    confirmed: bool
    ok: bool


def current_workflow_group():
    """The workflow group of the folder the command runs from, deployed or not."""
    return WorkflowGroup(
        workflow_group.workflow_group_name(),
        read_config(workflow_group_config_path()).get("workflow_group_id"),
        os.getcwd(),
        None,
    )


def _resolve(refs, candidates):
    """The candidates `refs` name, as Docker resolves a container: a full ID, name or
    folder name first, else the start of an ID. A ref matching no candidate or
    several raises, or among several refs is reported. Returns the named candidates,
    and False when a ref failed."""
    chosen, resolved = [], True
    for ref in dict.fromkeys(refs):
        matches = [p for p in candidates if p.named(ref)] or [
            p for p in candidates if ref and p.id and p.id.startswith(ref)
        ]
        if len(matches) == 1:
            if matches[0] not in chosen:
                chosen.append(matches[0])
            continue
        if not matches:
            error = CommandError(
                f"No workflow group is named `{ref}` or has an ID starting with it. "
                "See them with `canyonos list`.",
                "not_found",
            )
        else:
            error = CommandError(
                f"`{ref}` matches {len(matches)} workflow groups; name one by its ID:\n- "
                + "\n- ".join(f"{p.id or p.name} · {p.label}" for p in matches),
                "ambiguous",
            )
        if len(refs) == 1:
            raise error
        resolved = False
        ui.fail(error)
    return chosen, resolved


def choose(command, refs, candidates):
    """The `Choice` of candidates `canyonos <command>` acts on: those `refs` name, else
    the only one, else those ticked in a menu, where the current folder's workflow group
    starts ticked. Raises when there is no terminal to ask in."""
    if refs:
        chosen, resolved = _resolve(refs, candidates)
        return Choice(chosen, True, resolved)
    if len(candidates) <= 1:
        return Choice(candidates, False, True)
    if not is_interactive():
        raise CommandError(
            f"`canyonos {command}` can act on {len(candidates)} workflow groups, and there "
            "is no terminal to ask which:\n- "
            + "\n- ".join(f"{p.id or p.name} · {p.label}" for p in candidates)
            + f"\nName the ones to {command}: `canyonos {command} <name or ID>...`.",
            "needs_terminal",
        )
    here = records.matching_cwd()
    chosen = multi_select_menu(
        [(p, p.label) for p in candidates],
        title=f"Select the workflow groups to {command}",
        selected=[p for p in candidates if p.name in here],
    )
    if not chosen:
        ui.say(f"No workflow group selected, so `canyonos {command}` did nothing.")
        return Choice([], False, False)
    return Choice(chosen, True, True)
