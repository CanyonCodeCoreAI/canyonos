# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Core's processes share state through Redis, so each key two of them use is written
in one place, and the checks `bun run check` runs fail once a key is typed in a second
file. The checks run on a copy of this checkout, where a test can add a file."""

import ast
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
CORE = Path("packages/core/canyonos_core")
CHECKS = ("scripts/core-rules-check.py", "scripts/copied-values-check.py")
# The keys that were typed in two or more core files, `{}` standing for an ID or a name.
SHARED_KEYS = {
    "affinity:{}",
    "agent:{}:hourly_cost",
    "agent:{}:instances",
    "agent_instance:{}",
    "budget:on_max_cost",
    "controller:{}:draining",
    "controller:{}:metrics",
    "controller:{}:status",
    "future:{}",
    "future:{}:consumers",
    "future:{}:logs",
    "future:{}:model",
    "governance:config",
    "governance:spend",
    "llm_prices:models",
    "llms:config",
    "machine:{}:metrics",
    "policy:rules",
    "prompts:config",
    "request:completed",
    "request:{}:context",
    "request:{}:cost",
    "request:{}:future",
    "request:{}:futures",
    "request:{}:locked",
    "request:{}:waiting",
    "request:{}:{}",
    "router:urls",
    "scaling:config",
    "telemetry:delivered:{}",
}


def _strings(tree):
    """Each string in a parsed module, `{}` standing for each value in an f-string."""
    parts = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            parts |= {id(part) for part in node.values}
            yield "".join(
                part.value if isinstance(part, ast.Constant) else "{}"
                for part in node.values
            )
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in parts
        ):
            yield node.value


def test_each_shared_key_is_typed_in_at_most_one_core_file():
    files = {}
    for path in sorted((REPO / CORE).rglob("*.py")):
        typed = set(_strings(ast.parse(path.read_text(encoding="utf-8"))))
        for key in typed & SHARED_KEYS:
            files.setdefault(key, []).append(str(path.relative_to(REPO / CORE)))
    repeated = {key: paths for key, paths in files.items() if len(paths) > 1}
    assert not repeated, "\n".join(
        f"{key} is typed in {', '.join(paths)}"
        for key, paths in sorted(repeated.items())
    )


def _checks(checkout):
    """Run both checks in `checkout`: whether they pass, and their output."""
    runs = [
        subprocess.run(
            [sys.executable, check],
            cwd=checkout,
            capture_output=True,
            text=True,
            timeout=120,
        )
        for check in CHECKS
    ]
    output = "".join(run.stdout + run.stderr for run in runs)
    assert "Traceback" not in output, output
    return all(run.returncode == 0 for run in runs), output


@pytest.fixture(scope="module")
def checkout(tmp_path_factory):
    """A copy of this checkout, which passes the checks before a test adds to it."""
    copy = tmp_path_factory.mktemp("checkout")
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    for name in set(listed) - {""}:
        if (REPO / name).is_file():
            (copy / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO / name, copy / name, follow_symlinks=False)
    subprocess.run(["git", "init", "-q"], cwd=copy, check=True)
    passed, output = _checks(copy)
    assert passed, output
    return copy


@pytest.fixture
def add_core_file(checkout):
    """Add a module to the copy's core that holds each key given, and remove it after
    the test."""
    added = []

    def add(name, *keys):
        path = checkout / CORE / "controller" / name
        assert not path.exists(), path
        added.append(path)
        lines = []
        for number, key in enumerate(keys):
            literal = (
                f'f"{key.replace("{}", "{__name__}")}"' if "{}" in key else f'"{key}"'
            )
            lines.append(f"PROBE_KEY_{number} = {literal}\n")
        path.write_text("".join(lines), encoding="utf-8")

    yield add
    for path in added:
        path.unlink(missing_ok=True)


@pytest.mark.parametrize(
    "key",
    ["future:{}", "request:{}:waiting", "controller:{}:status", "prompts:config"],
)
def test_typing_a_shared_key_in_another_file_fails_the_checks(
    checkout, add_core_file, key
):
    add_core_file("can_1314_probe.py", key)
    passed, output = _checks(checkout)
    assert not passed, f"{key} typed by hand in another core file passes the checks"
    assert key in output or "can_1314_probe.py" in output, output


def test_a_new_key_may_be_typed_in_one_core_file_but_not_two(checkout, add_core_file):
    key = "request:{}:probe"
    add_core_file("can_1314_probe_one.py", key, key, "Probe said: {}")
    passed, output = _checks(checkout)
    assert passed, output

    add_core_file("can_1314_probe_two.py", "Probe said: {}")
    passed, output = _checks(checkout)
    assert passed, output

    add_core_file("can_1314_probe_three.py", key)
    passed, output = _checks(checkout)
    assert not passed, f"{key} typed by hand in two core files passes the checks"
    assert key in output or "can_1314_probe_" in output, output
