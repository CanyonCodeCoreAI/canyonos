# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Fail when source code names a ticket, issue or pull request, or when a code comment
tells history or excuses a workaround. Run by `bun run check`."""

import re
import subprocess
import sys

CHECKS = [
    (
        "Names a ticket, issue or pull request: delete the reference.",
        re.compile(r"\bCAN-\d+|github\.com/\S+/(issues|pull)/\d+"),
        ["packages", "tests", "examples"],
    ),
    (
        "Tells history or excuses a workaround: fix the code or delete the comment "
        "(docs/contributing/STYLE.md#comments).",
        re.compile(
            r"(^|\s)(#|//).*\b(previously|used to|anymore|for now|workaround"
            r"|keep in sync|on purpose|intentionally)\b",
            re.IGNORECASE,
        ),
        ["*.py", "*.ts", "*.tsx"],
    ),
]

failed = False
for message, pattern, pathspec in CHECKS:
    paths = subprocess.run(
        ["git", "ls-files", "--", *pathspec], capture_output=True, text=True, check=True
    ).stdout.splitlines()
    hits = []
    for path in paths:
        try:
            with open(path, encoding="utf-8") as source:
                lines = source.read().splitlines()
        except (UnicodeDecodeError, IsADirectoryError, FileNotFoundError):
            continue
        hits += [
            f"  {path}:{number}: {line.strip()}"
            for number, line in enumerate(lines, 1)
            if pattern.search(line)
        ]
    if hits:
        failed = True
        print(message, *hits, sep="\n")
sys.exit(1 if failed else 0)
