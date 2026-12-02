# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Check that core's and the CLI's kubernetes names.py name every object as the
operator does: both give each case of the operator's
internal/builders/testdata/object_names.json (which its Go tests check too) its name.
Run by `bun run kubernetes-names:check`, part of `bun run check`; the two files must
also stay the same file, which that command checks first."""

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CASES = ROOT / "packages/operator/internal/builders/testdata/object_names.json"
COPIES = [
    ROOT / "packages/core/canyonos_core/kubernetes/names.py",
    ROOT / "packages/cli/canyonos/kubernetes_names.py",
]


def _load(path):
    spec = importlib.util.spec_from_file_location(f"names_{path.parent.name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    cases = json.loads(CASES.read_text(encoding="utf-8"))["cases"]
    failures = []
    for path in COPIES:
        names = _load(path)
        for case in cases:
            got = names.object_name(case["project"], case["suffix"])
            if got != case["name"]:
                failures.append(
                    f"{path.relative_to(ROOT)}: object_name({case['project']!r}, "
                    f"{case['suffix']!r}) = {got!r}, the operator gives {case['name']!r}"
                )
    for failure in failures:
        print(failure, file=sys.stderr)
    if not failures:
        print(f"{len(cases)} names agree with the operator's")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
