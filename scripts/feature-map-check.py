# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Fail when the feature map names a file, function or class that is gone. Run by
`bun run check`."""

import re
import subprocess
import sys
from pathlib import Path

MAP = Path(".agents/skills/verify-design/references/feature-map.md")
FOLDERS = ("packages/", "tests/", "docs/", "scripts/")
# `scaling` or `gc.orchestrator.set_replicas`, not `scaling.yaml`.
NAME = re.compile(r"(?!.*\.yaml$)[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")
DEFINED = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?"
    r"(?:def|class|function|const|interface|type|func(?:\s+\([^)]*\))?)\s+(\w+)"
    r"|^([A-Z_]+)\s*[:=]",
    re.M,
)

listed = subprocess.run(
    ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
    + [f"packages/*.{suffix}" for suffix in ("py", "ts", "tsx", "go")],
    capture_output=True,
    text=True,
    check=True,
).stdout.split("\0")
defined = set()
for name in listed:
    if name and Path(name).is_file():
        for match in DEFINED.finditer(Path(name).read_text(encoding="utf-8")):
            defined.add(match[1] or match[2])

failures = []
for number, line in enumerate(MAP.read_text(encoding="utf-8").splitlines(), 1):
    for named in re.findall(r"`([^`]+)`", line):
        if named.startswith(FOLDERS):
            if not Path(named).exists():
                failures.append(f"{MAP}:{number}: there is no file {named}")
        elif NAME.fullmatch(named) and named.rpartition(".")[2] not in defined:
            failures.append(f"{MAP}:{number}: nothing under packages/ defines {named}")

for failure in failures:
    print(failure)
sys.exit(1 if failures else 0)
