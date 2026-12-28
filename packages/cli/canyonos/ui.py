# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
Everything the CLI writes to the terminal, in one palette, set of symbols and spinner.

Messages are emitted as literal text, never as rich markup, so a path or an
error containing square brackets can't be swallowed as a style tag.
"""

import os
import re
import sys
from contextlib import contextmanager
from types import SimpleNamespace

from rich.console import Console
from rich.prompt import Prompt
from rich.text import Text

from canyonos.os_support import is_terminal
from canyonos.theme import GRADIENT, GREEN, WHITE

# Rich wraps piped output at 80 columns; this keeps a long line, like a curl, whole.
_PIPED_WIDTH = 1000

console = Console(width=None if is_terminal(sys.stdout) else _PIPED_WIDTH)
# For notices that aren't the result, so `--json` stdout stays one JSON object.
err_console = Console(
    stderr=True, width=None if is_terminal(sys.stderr) else _PIPED_WIDTH
)
_messages = console
# Every message `fail` showed, for a `--json` result's `errors`.
failures = []
# What a command reports in its `--json` result besides `ok` and `errors`.
json_result = {}
_FEEDBACK_COMMAND = re.compile(r"^canyonos feedback '[^'\n]+'$", re.MULTILINE)


def set_quiet(quiet):
    """Silence every helper here, so a `--json` command emits only its payload."""
    console.quiet = err_console.quiet = quiet


@contextmanager
def to_stderr():
    """Show the block's messages on stderr, so stdout carries only what `result`
    writes, such as the sign-in link `canyonos serve` prints."""
    global _messages
    _messages = err_console
    try:
        yield
    finally:
        _messages = console


def result(text):
    """Write `text` alone on one line of stdout, never wrapped: the value a script
    captures with `$(canyonos ...)`."""
    console.print(Text(str(text)), soft_wrap=True)


def write(text, stderr=False):
    """Write `text` exactly as given, even when quiet: a `--json` result, log lines
    passed through, or terminal control codes."""
    stream = sys.stderr if stderr else sys.stdout
    stream.write(text)
    stream.flush()


def feedback_command(message):
    """The `canyonos feedback` command a crash and the CanyonOS API's 500 put on a line of
    `message`, or None. Only one quoted argument counts, so it is safe to paste."""
    found = _FEEDBACK_COMMAND.search(str(message))
    return found and found.group()


def drop_output():
    """Discard what is still to be written to a stdout that takes no more: its reader,
    such as the `head` in `canyonos logs | head`, has gone, or its disk is full."""
    os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def _emit(message, style, symbol=None, target=None):
    parts = [(f"{symbol} ", style)] if symbol else []
    parts.append((str(message), WHITE if symbol else style))
    for line in Text.assemble(*parts).split("\n", allow_blank=True):
        whole = feedback_command(line.plain) is not None
        (target or _messages).print(line, soft_wrap=whole)


def say(message):
    """Show a plain message in the terminal."""
    _emit(message, WHITE)


def heading(message):
    """Show a section heading in the terminal, in bold."""
    _emit(message, f"bold {GREEN}")


def ok(message):
    """Show a success message in the terminal, marked with a green ✓."""
    _emit(message, GREEN, "✓")


def note(message):
    """Show a success message on stderr, marked with a green ✓, even while the helpers
    are quiet, so a `--json` command still says what it did."""
    quiet, err_console.quiet = err_console.quiet, False
    try:
        _emit(message, GREEN, "✓", err_console)
    finally:
        err_console.quiet = quiet


def fail(message):
    """Show an error message on stderr, marked with a red ✗, and keep it in `failures`,
    and the command that reports it, if any, in the `--json` result."""
    failures.append(str(message))
    if command_to_copy := feedback_command(message):
        json_result["feedback_command"] = command_to_copy
    _emit(message, "bold red", "✗", err_console)


def would_remove(what):
    """Show one thing `--dry-run` found that the command would remove, and list it under
    `would_remove` in the `--json` result."""
    json_result.setdefault("would_remove", []).append(what)
    say(f"Would remove {what}")


def would_change(what):
    """Show one thing `--dry-run` found that `deploy` or `sync` would do, and list it
    under `would_change` in the `--json` result."""
    json_result.setdefault("would_change", []).append(what)
    say(f"Would {what}")


def root_cause(message):
    """Show the line that explains a failure on stderr, marked with a bright red ✗, and
    keep it in `failures`."""
    failures.append(str(message))
    err_console.print(Text(f"✗ Root Cause: {message}", style="bold bright_red"))


def warn(message):
    """Show a warning on stderr, marked with a yellow !."""
    _emit(message, "yellow", "!", err_console)


def notice(message, urgent=False):
    """Show a warning on stderr, apart from the command's own output: marked with a
    yellow !, or a bold red one when `urgent`."""
    _emit(message, "bold red" if urgent else "yellow", "!", err_console)


def hint(message):
    """Show a dimmed hint in the terminal, such as the next command to run."""
    _emit(message, "dim")


def command(text):
    """Show a command to copy in the terminal, dimmed and never wrapped, so even a long
    one pastes back as one line."""
    _messages.print(Text(str(text), style="dim"), soft_wrap=True)


def blank():
    _messages.print()


def gradient(text):
    """Print `text` line by line down the brand ramp (the `init` banner)."""
    for line, color in zip(text.splitlines(), GRADIENT):
        console.print(line, style=color)


def panel(renderable):
    """Show a Rich panel or table in the terminal; hidden when `--json` output is on.
    Piped, it is only as wide as its longest line, so no line wraps."""
    width = None if is_terminal(sys.stdout) else console.measure(renderable).maximum
    console.print(renderable, width=width)


def ask(question, default="", suffix=": "):
    """Read one line of typed text from the terminal."""
    if not sys.stdin.isatty():
        return default
    prompt = Prompt(
        Text(str(question), style=GREEN), console=console, show_default=False
    )
    prompt.prompt_suffix = suffix
    try:
        return prompt(default=default).strip()
    except EOFError:
        return default


def secret(question):
    """Ask for a value that must not be echoed, such as an API key.

    Returns "" without asking when there is no terminal to read from.
    """
    if not sys.stdin.isatty():
        return ""
    return Prompt.ask(
        Text(str(question), style=WHITE), console=console, password=True
    ).strip()


@contextmanager
def status(message):
    """Show a spinner and `message` in the terminal while the `with` block runs.
    Piped, print `message` and each update as a plain line instead."""
    if not is_terminal(sys.stdout):
        say(message)
        yield SimpleNamespace(update=say)
        return
    with console.status(message) as spinner:
        yield spinner
