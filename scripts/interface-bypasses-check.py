# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Warn about each change since the base commit it is given, in the checkout it runs in,
that could get around the interface checks: a suppression, `cast(` or dynamic import in
core's or the CLI's Python, a changed [tool.ruff] or [tool.ty] in a pyproject.toml, or a
changed stub, ruff.toml, ty.toml or ignore file. Prints GitHub warning annotations and
never fails."""

import re
import subprocess
import sys
import tomllib

PATHS = [
    "packages/core",
    "packages/cli",
    "pyproject.toml",
    "ruff.toml",
    ".ruff.toml",
    "ty.toml",
    ".ignore",
    ".gitignore",
]
CONFIG_FILES = {"ruff.toml", ".ruff.toml", "ty.toml", ".ignore", ".gitignore"}
PYTHON_BYPASS = re.compile(
    r"noqa|ruff:\s*disable|(ty|type):\s*ignore|no_type_check|import_module|__import__|\bcast\(",
    re.IGNORECASE,
)
HINT = "This may get around the interface checks. Put the code behind the interface if you can (AGENTS.md, Interfaces)."


def _git(*args, check=False):
    return subprocess.run(
        ["git", "-c", "core.quotepath=off", *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=check,
    ).stdout  # fmt: skip


def _tool_tables(commit, path):
    """The [tool.ruff] and [tool.ty] tables of `path` at `commit`, or None when unreadable."""
    try:
        tool = tomllib.loads(_git("show", f"{commit}:{path}")).get("tool", {})
    except tomllib.TOMLDecodeError:
        return None
    return tool.get("ruff"), tool.get("ty")


def main():
    base = sys.argv[1]
    # --text and no drivers: a PR's .gitattributes can't hide a file's lines.
    diff = _git(
        "diff", "--unified=0", "--text", "--no-ext-diff", "--no-textconv", "--no-renames",
        base, "HEAD", "--", *PATHS, check=True,
    )  # fmt: skip
    path, line_number, in_header = None, 0, False
    # Split on newlines only: splitlines() also splits on characters a line may contain.
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            # "a/<path> b/<path>", each quoted when the path has special characters.
            pair = line.removeprefix("diff --git ")
            quoted = pair.startswith('"')
            path = pair[3 if quoted else 2 :][: (len(pair) - (9 if quoted else 5)) // 2]
            in_header = True
            name = path.rpartition("/")[2]
            if name in CONFIG_FILES or name.endswith(".pyi"):
                print(f"::warning file={path}::Changed {name}. {HINT}")
            elif name == "pyproject.toml" and _tool_tables(base, path) != _tool_tables(
                "HEAD", path
            ):
                print(
                    f"::warning file={path}::Changed [tool.ruff] or [tool.ty]. {HINT}"
                )
        elif line.startswith("@@"):
            in_header = False
            line_number = int(re.match(r"@@ -\S+ \+(\d+)", line).group(1))
        elif line.startswith("+") and not in_header:
            if path.endswith((".py", ".pyi")) and PYTHON_BYPASS.search(line):
                print(f"::warning file={path},line={line_number}::{HINT}")
            line_number += 1


if __name__ == "__main__":
    main()
