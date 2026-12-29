# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Logic for `canyonos chat`: call running workflows from one terminal session."""

import json
import math
import shlex
import shutil
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from pyfiglet import figlet_format
from rich.console import Group
from rich.markdown import Markdown, TableDataElement
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from canyonos import records, ui, workflow_group
from canyonos.auth import bearer_header, group_api_key
from canyonos.deploy import is_workflow_id
from canyonos.api import (
    ApiError,
    deployed_endpoint,
    error_detail,
    existing_deploy,
    request_status_url,
)
from canyonos.os_support import write_private_file
from canyonos.query import _parse_answer, _query_route, _Run
from canyonos.theme import GREEN, WHITE
from utils import tui

WORKFLOWS_FILE = Path.home() / ".canyonos" / "chat.json"
REQUESTS_FILE = Path.home() / ".canyonos" / "chat-requests.json"
RECENT_REQUESTS = 5
HINT = "tab next box · enter send · / commands"
COMMANDS = {
    "/add": "add a workflow from its curl command",
    "/switch": "pick another workflow, or delete one",
    "/recent": "show the result of one of the last requests",
    "/clear": "clear the screen",
    "/quit": "leave the chat",
}


class _TableCell(TableDataElement):
    def __init__(self, justify):
        super().__init__(justify)
        self.content.overflow = "fold"


class _Markdown(Markdown):
    """Markdown that wraps a word too long for its table column, where Rich cuts it."""

    elements = {**Markdown.elements, "th_open": _TableCell, "td_open": _TableCell}


def _load_workflows():
    """Return the remembered workflows, last used first: each its `url` and the type
    name of each argument, by name."""
    try:
        return json.loads(WORKFLOWS_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []


def _from_curl(text):
    """Read the workflow a pasted `curl ... <url> ... -d '<json>'` command calls: its
    URL and the type name of each argument in its body, by name. Its headers are left
    out: every call sends the API key of the workflow group it belongs to."""
    # A curl split over lines ends each with a backslash.
    words = shlex.split(text.replace("\\\n", " "))
    url = next(word for word in words if word.startswith(("http://", "https://")))
    body = json.loads(words[words.index("-d") + 1])
    # A workflow is called at `/<workflow_id>`, a UUID, with a JSON object.
    if not is_workflow_id(_workflow_id(url)) or not isinstance(body, dict):
        raise ValueError("not a workflow's curl command")
    return {
        "url": url,
        "arguments": {name: type(value).__name__ for name, value in body.items()},
    }


def _deployed_workflows():
    """Return the workflows of the deploy running from this folder, each argument read
    as text and its workflow group named, or none when no deploy runs here."""
    existing = existing_deploy()
    if existing is None:
        return []
    return [
        {
            "url": route["url"],
            "name": f"{route['workflow']}: {route['agent']}.{route['method']}",
            "arguments": {name: "str" for name in route["arguments"]},
            "workflow_group": workflow_group.workflow_group_name(),
        }
        for route in deployed_endpoint(existing)["routes"]
    ]


def _workflow_id(url):
    """The workflow_id a workflow's `url`, `<CanyonOS API>/<workflow_id>`, calls."""
    return urlsplit(url).path.rsplit("/", 1)[-1]


def _workflow_group_of(workflow):
    """The name of the workflow group recorded here that `workflow` belongs to, the one
    whose record lists its workflow_id for a workflow added with /add, or None."""
    if workflow.get("workflow_group"):
        return workflow["workflow_group"]
    workflow_id = _workflow_id(workflow["url"])
    for name in records.names():
        if any(w["workflow_id"] == workflow_id for w in records.workflows(name)):
            return name
    return None


def _signer(name):
    """What gives the header each call to a workflow of workflow group `name` sends: its
    API key, none when `name` is None."""
    return lambda: bearer_header(group_api_key(name) if name else None)


def _save(workflows):
    """Remember `workflows`, last used first, for the next `canyonos chat`, readable only
    by you."""
    WORKFLOWS_FILE.parent.mkdir(parents=True, exist_ok=True)
    write_private_file(WORKFLOWS_FILE, json.dumps(workflows, indent=2))


def _remember(workflows, new):
    """Put the `new` workflows first in `workflows`, in place of any with the same URL,
    and save them."""
    urls = {workflow["url"] for workflow in new}
    workflows[:] = new + [w for w in workflows if w["url"] not in urls]
    _save(workflows)


def _answer_in_boxes(question, schema):
    """Show the workflow's `question` as Markdown, ask for each key of its `schema`,
    which maps it to its Python type name, in a box, and return the answers by key;
    Ctrl-C or Ctrl-D stops waiting for the workflow instead."""
    ui.say("The workflow asks:")
    ui.panel(_Markdown(question))
    labels = [f"{key} ({kind})" for key, kind in schema.items()]
    values = tui.input_form(labels, "answer the question above · enter send")
    if values is None:
        raise KeyboardInterrupt
    return {
        key: _parse_answer(value, kind)
        for (key, kind), value in zip(schema.items(), values)
    }


def _grid(rows, padding=(0, 2, 0, 0)):
    """Return `rows` as a grid, each cell wrapping inside its own column; `padding` is
    the space (top, right, bottom, left) between cells."""
    grid = Table.grid(padding=padding, collapse_padding=False)
    for row in rows:
        grid.add_row(*row)
    for column in grid.columns:
        column.overflow = "fold"
    return grid


def _styled(value):
    if isinstance(value, str):
        return _Markdown(value) if "\n" in value else Text(value, WHITE)
    if isinstance(value, bool) or value in (None, [], {}):
        return Text(json.dumps(value), "yellow")
    if isinstance(value, (int, float)):
        return Text(str(value), "cyan")
    if isinstance(value, dict):
        return _grid((Text(key, "dim"), _styled(item)) for key, item in value.items())
    if all(isinstance(item, dict) for item in value):
        return _grid([(_card(record),) for record in value], (0, 0, 1, 0))
    return _grid((Text("•", "dim"), _styled(item)) for item in value)


def _card(record):
    """Return a dict as a card: its title, name or first one-line text in bold, then
    its other keys."""
    title = next(
        (
            key
            for key in ("title", "name", *record)
            if isinstance(record.get(key), str) and "\n" not in record[key]
        ),
        None,
    )
    if title is None:
        return _styled(record)
    heading = Text(record[title], f"bold {WHITE}")
    rest = {k: v for k, v in record.items() if k != title}
    return Group(heading, _styled(rest)) if rest else heading


def _show(result):
    """Show a workflow's result after a green ●: text as Markdown, anything else laid out
    by `_styled`; a dict's text with line breaks and lists of dicts come last, each under
    its key in bold green, using the full width and a blank line apart."""
    shown = _Markdown(result) if isinstance(result, str) else _styled(result)
    if isinstance(result, dict):
        wide = [
            key
            for key, value in result.items()
            if (isinstance(value, str) and "\n" in value)
            or (value and isinstance(value, list) and isinstance(value[0], dict))
        ]
        narrow = {k: v for k, v in result.items() if k not in wide}
        blocks = [_styled(narrow)] if narrow else []
        blocks += [Group(Text(k, f"bold {GREEN}"), _styled(result[k])) for k in wide]
        shown = _grid([(block,) for block in blocks], (0, 0, 1, 0))
    ui.blank()
    ui.panel(_grid([(Text("●", GREEN), shown)], (0, 1, 0, 0)))


def _load_requests():
    """Return the last requests sent from chat, by workflow URL, newest first: each its
    `id`, when it was sent (`at`) and what was typed (`input`)."""
    try:
        return json.loads(REQUESTS_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def _note_request(url, request_id, values):
    """Remember request `request_id`, sent to the workflow at `url` with the typed
    `values`, as its newest, keeping its last RECENT_REQUESTS."""
    requests = _load_requests()
    sent = {
        "id": request_id,
        "at": time.strftime("%Y-%m-%d %H:%M"),
        "input": " · ".join(values),
    }
    requests[url] = [sent, *requests.get(url, [])][:RECENT_REQUESTS]
    REQUESTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    REQUESTS_FILE.write_text(json.dumps(requests, indent=2), encoding="utf-8")


def _show_recent(workflow, sign):
    """Ask which of the last requests sent to `workflow` to show, and show its result,
    or its error or state, as the endpoint has it now, asked with the header `sign`
    returns."""
    recent = _load_requests().get(workflow["url"], [])
    if not recent:
        ui.say("No requests saved yet; chat saves the ones it sends from now on.")
        return
    options = [(r, f"{r['at']}  {r['input'][:60]}".replace("\n", " ")) for r in recent]
    picked = tui.select_menu(options, "Show the result of")
    if picked is None:
        return
    url = request_status_url(workflow["url"], picked["id"])
    try:
        request = urllib.request.Request(url, headers=sign())
        with urllib.request.urlopen(request, timeout=10) as response:
            status = json.loads(response.read())
    except RuntimeError as e:
        ui.fail(str(e))
        return
    except urllib.error.HTTPError as e:
        detail = error_detail(e.read(), e.code)["error"]
        ui.fail(f"Could not read request {picked['id']}: {detail}")
        return
    except OSError as e:
        ui.fail(f"Could not reach the workflow at {url}: {e}")
        return
    ui.hint(f"{picked['at']}  {picked['input']}")
    if status["status"] == "done":
        _show(status["result"])
    elif status["status"] == "error":
        ui.fail(status["error"])
    else:
        ui.say(f"Request {picked['id']} is {status['status'].replace('_', ' ')}.")


def _call(workflow, values, workflow_group_name):
    """Call `workflow` of `workflow_group_name` (recorded here, or None) with `values`
    from its argument boxes, sending that group's API key; answer the questions it asks,
    then show its result or error, its request ID and how long it took."""
    arguments = workflow["arguments"].items()
    body = {
        name: _parse_answer(value, kind)
        for (name, kind), value in zip(arguments, values)
    }
    run = _Run(None)
    started = time.monotonic()
    try:
        result = _query_route(
            # No time limit: Ctrl-C stops waiting instead.
            run,
            workflow["url"],
            (
                records.workflow_group_id(workflow_group_name)
                if workflow_group_name
                else None
            ),
            body,
            math.inf,
            _signer(workflow_group_name),
            _answer_in_boxes,
        )
    except RuntimeError as e:
        ui.fail(str(e))
    except KeyboardInterrupt:
        ui.fail("Stopped waiting; the workflow may still be running.")
    else:
        _show(result)
    if run.request_id:
        ui.hint(f"request {run.request_id} · {time.monotonic() - started:.1f}s")
        _note_request(workflow["url"], run.request_id, values)


def _open(workflow):
    """Clear the terminal and show the banner, then the workflow and URL of the
    workflow the boxes call."""
    ui.console.clear()
    size = shutil.get_terminal_size()
    boxes = (len(workflow["arguments"]) or 1) if workflow else 1
    banner = figlet_format("CANYON OS", font="ansi_shadow", width=200).rstrip()
    rows = banner.splitlines()
    if size.columns > max(map(len, rows)) and size.lines >= len(rows) + 14 + 3 * boxes:
        ui.gradient(banner)
    about = "No workflow yet: type /add <its curl command>"
    if workflow:
        url = workflow["url"]
        # One added with /add has only its URL.
        name = workflow.get("name") or urlsplit(url).path
        about = f"workflow  {name}\nendpoint  {url}"
    ui.panel(Panel(Text(about, WHITE), border_style=GREEN, expand=False))


def run_chat():
    """Run `canyonos chat`, starting on the newest remembered workflow, until /quit,
    Ctrl-C or Ctrl-D in its boxes, each call sending the API key of the workflow's
    workflow group; return the exit code."""
    if not tui.can_prompt():
        ui.fail("`canyonos chat` needs a terminal to type in.")
        return 1
    workflows = _load_workflows()
    error = None
    try:
        if deployed := _deployed_workflows():
            _remember(workflows, deployed)
    except ApiError as e:
        error = f"Could not read the workflows of the workflow group running here: {e}"
    workflow = workflows[0] if workflows else None
    _open(workflow)
    # What was sent to each workflow this session, by URL, for Ctrl-P and Ctrl-N.
    history = {}
    try:
        while True:
            arguments = workflow["arguments"] if workflow else {}
            # A workflow without arguments still needs a box to type commands in.
            labels = [f"{n} ({kind})" for n, kind in arguments.items()] or ["command"]
            sent = history.setdefault(workflow["url"], []) if workflow else []
            values = tui.input_form(labels, HINT, error, COMMANDS, sent)
            error = None
            if values is None or values[0] == "/quit":
                return 0
            if values[0].startswith("/add "):
                try:
                    workflow = _from_curl(values[0][len("/add ") :])
                except (StopIteration, ValueError):
                    error = "That is not a workflow's curl command."
                    continue
                _remember(workflows, [workflow])
                _open(workflow)
            elif values[0] == "/switch":
                options = [(w, w["url"]) for w in workflows]
                picked = tui.action_menu(options, "Switch to", deletable=True)
                if picked.action is tui.MenuAction.DELETE:
                    workflows.remove(picked.value)
                    _save(workflows)
                    if picked.value == workflow:
                        workflow = workflows[0] if workflows else None
                elif picked.action is tui.MenuAction.SELECT:
                    workflow = picked.value
                    _remember(workflows, [workflow])
                _open(workflow)
            elif values[0] == "/clear":
                _open(workflow)
            elif workflow is None:
                error = "Add a workflow first: /add <its curl command>"
            elif values[0] == "/recent":
                _show_recent(workflow, _signer(_workflow_group_of(workflow)))
            else:
                sent.append(values)
                _call(workflow, values, _workflow_group_of(workflow))
    finally:
        # Give the whole screen back to the shell, with its prompt under the boxes.
        ui.write(f"\x1b[r\x1b[{shutil.get_terminal_size().lines};1H\n", stderr=True)
