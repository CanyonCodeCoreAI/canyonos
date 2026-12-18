# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
Logic for `canyonos config`: view or change the workflow group's `workflow_group.yaml`.

View merely prints out the config, while change opens up a separate temp screen for easy changes.
"""

from enum import Enum

import yaml
from rich.table import Table

from canyonos.constants import existing_config_path, round_trip_yaml, write_config
from canyonos.theme import GREEN, WHITE
from canyonos import ui
from utils.tui import MenuAction, action_menu, select_menu

BACK = "__back__"


class _Outcome(Enum):
    """How one level of the config ended when you choose Change in `canyonos config`:
    a value in it was changed or deleted, you went back up a level, or you quit,
    which leaves every level."""

    CHANGED = "changed"
    BACK = "back"
    QUIT = "quit"


OPTIONS = [
    ("view", "View"),
    ("change", "Change"),
]

BORDER = GREEN
HEADER = f"bold {GREEN}"

# Rendered as their own tables (in this order); everything else scalar at the
# top level is collected into a single "General" table.
STRUCTURED_KEYS = ("otel",)


def _fmt(value):
    """Render a YAML value as a compact, single-cell string."""
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        return ", ".join(_fmt(v) for v in value) if value else "-"
    if isinstance(value, dict):
        return ", ".join(f"{k}={_fmt(v)}" for k, v in value.items()) if value else "-"
    return str(value)


def _otel_table(otel):
    """Build a read-only table of OTel destinations, shown in the terminal when you
    choose View in `canyonos config`."""
    destinations = (otel or {}).get("destinations") or []
    table = Table(
        title="OTel Destinations",
        border_style=BORDER,
        header_style=HEADER,
        title_style=HEADER,
    )
    for col in ("Name", "Protocol", "Endpoint", "Insecure", "Headers"):
        table.add_column(col)

    for dest in destinations:
        headers = dest.get("headers") or {}
        table.add_row(
            _fmt(dest.get("name")),
            _fmt(dest.get("protocol")),
            _fmt(dest.get("endpoint")),
            _fmt(dest.get("insecure", False)),
            ", ".join(headers.keys()) if headers else "-",
        )
    return table


def _kv_table(title, data):
    """Build a Setting/Value table for one section of the config, shown in the terminal
    when you choose View in `canyonos config`. A single value gets a one-row table."""
    table = Table(
        title=title, border_style=BORDER, header_style=HEADER, title_style=HEADER
    )
    table.add_column("Setting", style="bold")
    table.add_column("Value")

    if isinstance(data, dict):
        for key, value in data.items():
            table.add_row(str(key), _fmt(value))
    else:
        table.add_row(title, _fmt(data))
    return table


def _run_view_config():
    config_path = existing_config_path()

    with open(config_path, encoding="utf-8") as f:
        config = yaml.safe_load(f) or {}

    if config.get("otel"):
        ui.console.print(_otel_table(config["otel"]))
        ui.blank()

    # Every other top-level key: dicts get their own table, bare scalars are
    # gathered into a single "General" table.
    general = {}
    for key, value in config.items():
        if key in STRUCTURED_KEYS:
            continue
        if isinstance(value, dict):
            ui.console.print(_kv_table(key, value))
            ui.blank()
        else:
            general[key] = value

    if general:
        ui.console.print(_kv_table("General", general))


def _is_leaf(value):
    """A value the user edits directly: any scalar, or a list of only scalars.

    A non-leaf would be a key that hosts more keys, with only the lowest key's hosting a value
    """
    if isinstance(value, dict):
        return False
    if isinstance(value, list):
        return all(not isinstance(item, (dict, list)) for item in value)
    return True


def _preview(value):
    if isinstance(value, dict):
        return f"{{{len(value)} keys}}"
    if isinstance(value, list) and not _is_leaf(value):
        return f"[{len(value)} items]"
    return _fmt(value)


def _seq_label(index, item):
    if isinstance(item, dict) and item.get("name"):
        return str(item["name"])
    return f"[{index}]"


def _cast(raw, current):
    """Coerce the typed string to the current value's type. Raises ValueError."""
    # bool must precede int: bool is a subclass of int.
    if isinstance(current, bool):
        low = raw.strip().lower()
        if low in ("true", "yes", "y", "1"):
            return True
        if low in ("false", "no", "n", "0"):
            return False
        raise ValueError("expected yes/no")
    if isinstance(current, int):
        return int(raw)
    if isinstance(current, float):
        return float(raw)
    if isinstance(current, list):
        return [part.strip() for part in raw.split(",") if part.strip()]
    return raw


class _Screen:
    """Owns the alt-screen: clears and redraws a persistent breadcrumb header
    (plus a transient status line) before each menu/prompt, so the change
    session replaces the view in place instead of scrolling.
    """

    def __init__(self, console):
        self.console = console
        self.status = ""

    def render(self, breadcrumb):
        """Clear the terminal and redraw the header of the Change screen in `canyonos
        config`: where you are in the config, plus any status message."""
        self.console.clear()
        path = (
            " \u203a ".join(str(part) for part in breadcrumb)
            if breadcrumb
            else "config"
        )
        self.console.print(f"[bold {GREEN}]CanyonOS[/] [{WHITE}]config[/]")
        self.console.print(f"[{WHITE}]{path}[/]")
        if self.status:
            self.console.print(f"[{GREEN}]{self.status}[/]")
        self.console.print()


def _edit_leaf(screen, parent, key, breadcrumb):
    """Prompt for and apply a new value for parent[key]. Returns True if changed."""
    screen.render(breadcrumb)
    console = screen.console
    current = parent[key]
    label = key if not isinstance(key, int) else f"item {key}"
    console.print(f"[bold]{label}[/bold] current: {_fmt(current)}")
    if isinstance(current, list):
        console.print("[dim]enter comma-separated values[/dim]")

    raw = input("New value (blank to cancel): ").strip()
    if raw == "":
        return False

    try:
        parent[key] = _cast(raw, current)
    except ValueError as exc:
        screen.status = f"Invalid value: {exc}"
        return False

    screen.status = f"Set {label} = {_fmt(parent[key])}"
    return True


def _confirm_delete(screen, node, key, breadcrumb):
    """Yes/No confirm menu for deleting node[key]. Returns True to delete."""
    screen.render(breadcrumb)
    label = key if isinstance(node, dict) else _seq_label(key, node[key])
    options = [("yes", f"Yes, delete '{label}'"), ("no", "No, keep it")]
    choice = select_menu(
        options,
        title=f"Delete '{label}' ({_preview(node[key])}) and everything inside?",
    )
    return choice == "yes"


def _navigate(screen, node, breadcrumb):
    """Go into a mapping/sequence, and return how it ended (`_Outcome`)."""
    while True:
        screen.render(breadcrumb)
        options: list[tuple[object, str]]
        if isinstance(node, dict):
            options = [(k, f"{k}: {_preview(v)}") for k, v in node.items()]
        else:  # list
            options = [
                (i, f"{_seq_label(i, item)}: {_preview(item)}")
                for i, item in enumerate(node)
            ]
        options.append((BACK, "\u2190 Back"))

        choice = action_menu(
            options,
            title="Select a field (d to delete)",
            deletable=True,
            quittable=True,
        )
        if choice.action is MenuAction.CANCEL:
            return _Outcome.BACK
        if choice.action is MenuAction.QUIT:
            return _Outcome.QUIT

        key = choice.value
        if choice.action is MenuAction.DELETE:
            if key == BACK:
                continue  # the Back entry isn't deletable
            if _confirm_delete(screen, node, key, breadcrumb):
                label = key if isinstance(node, dict) else _seq_label(key, node[key])
                del node[key]
                screen.status = f"Deleted '{label}'"
                return _Outcome.CHANGED
            continue  # delete cancelled: stay on this menu

        if key == BACK:
            return _Outcome.BACK

        child = node[key]
        label = key if isinstance(node, dict) else _seq_label(key, child)
        if _is_leaf(child):
            if _edit_leaf(screen, node, key, breadcrumb + [str(label)]):
                return _Outcome.CHANGED
            # cancelled/invalid: stay on this menu
        else:
            outcome = _navigate(screen, child, breadcrumb + [str(label)])
            if outcome is not _Outcome.BACK:
                return outcome
            # backed out of the child: stay on this menu


def _run_change_config():
    config_path = existing_config_path()

    yaml_rt = round_trip_yaml()
    with open(config_path, encoding="utf-8") as f:
        data = yaml_rt.load(f)

    if not data:
        ui.warn("Config is empty; nothing to change.")
        return True

    screen = _Screen(ui.console)
    saves = 0
    # Alternate screen: the whole session replaces the view, and the terminal
    # scrollback is restored untouched on exit.
    ui.console.set_alt_screen(True)
    try:
        while True:
            if _navigate(screen, data, ["config"]) is not _Outcome.CHANGED:
                break
            write_config(config_path, data, yaml_rt)
            saves += 1
            screen.status = f"Saved to {config_path}"
    finally:
        ui.console.set_alt_screen(False)

    if saves:
        ui.ok(f"Saved {saves} change(s) to {config_path}")
        ui.hint("Apply them with `canyonos sync <workflow folder>...`.")
        return True
    ui.say("No changes made.")
    return True


def run_config():
    """Run `canyonos config`: ask whether to view or change the config, then open it.
    Returns False when cancelled or when applying a saved change fails."""
    choice = select_menu(OPTIONS, title="What do you want to do?")
    if choice is None:
        ui.say("Cancelled.")
        return False

    if choice == "view":
        _run_view_config()
    elif choice == "change":
        return _run_change_config()
    return True
