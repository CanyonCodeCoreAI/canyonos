# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Fail when core writes a metric nothing stores, sends a user to the wrong config file,
names a provider outside the providers package, has a function nothing uses, sends a call
that can wait forever, times a wait with a clock that can jump, types a Redis key in two
files, reads a call's `failed` field by hand, decides that a replica is lost anywhere but in
request_end.py, writes a failed call's record by hand, decides on its own whether a lost
call runs again, or parses a workflow's file or tests that a path is inside a folder without
the shared helper. Run by `bun run check`."""

import ast
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

from canyonos_core.reconciler import providers
from canyonos_core.schema import manifest

CORE = Path("packages/core/canyonos_core")
SHARED = Path("packages/core/shared/canyonos_shared")
CLI = Path("packages/cli/canyonos")
METRICS = CORE / "schema/otel_metrics.py"
# Writes spans and log records, whose attributes share the metrics' prefixes.
TRACES = CORE / "controller/utils/otel_writer.py"
CALLS = CORE / "controller/proto/local_controller.proto"
WORKFLOW_FILES = SHARED / "workflow_files.py"
# The function in WORKFLOW_FILES to call in place of each, by the end of its name.
HELPERS = {"ast.parse": "parse_file", "commonpath": "is_inside"}
# Parses the bytes the import system has already read.
PARSES_READ_BYTES = (CORE / "controller/lazy_values.py", "compile_source")
REQUEST_END = CORE / "controller/utils/request_end.py"
# Reads a message that just arrived, not a call's record.
ARRIVED = (
    CORE / "controller/local_controller_frontend.py",
    "int(bool(data.get('failed', 0)))",
)
FAILURE_BUILDER = "failure_record"
# What a lost replica is judged by.
LOST_CALL_RULES = {
    "HEARTBEAT_MISSED_LIMIT",
    "GONE_AFTER_HEARTBEATS",
    "GoneFromRouting",
    "why_lost",
    "heartbeats",
    "ROUTING_REPLICAS_KEY",
}
# Writes the routing table.
ROUTING = CORE / "reconciler/routing.py"
LIMITS = CORE / "controller/governance.py"
RERUN_COUNTS = {"reruns", "max_reruns"}
# The one that decides whether a call runs again, and two that ask if reruns are on.
RERUN_DECISIONS = {
    (CORE / "controller/utils/request_end.py", "may_run_again"),
    (CORE / "controller/future.py", "__init__"),
    (CORE / "llm_gateway/replay.py", "enabled"),
}
METRIC = re.compile(r"canyonos\.(agent|machine|redis)\.[a-z_.]+")
# These name the replica a record came from.
ATTRIBUTES = {"canyonos.agent.name", "canyonos.agent.port"}
# Words of two letters or more, and `{}` for each value, joined by colons.
REDIS_KEY = re.compile(r"[a-z_]{2,}(:([a-z_]{2,}|\{\}))+")
# Where a function's name counts as a use of it.
CODE = "*.py *.ts *.tsx *.go *.sh *.yml *.yaml *.toml *.json *Dockerfile*".split()
# Python, its import system, ast visitors, http.server and mitmproxy call these by name.
CALLED_BY_LIBRARIES = re.compile(
    r"__\w+__|visit_\w+|do_[A-Z]+|get_code|tls_clienthello|requestheaders"
    r"|responseheaders"
)

failures = []


def fail(path, line, message):
    failures.append(f"{path}:{line}: {message}")


def strings(tree):
    """Each string in a parsed module but its docstrings, with its node; an f-string is
    one string, `{}` standing for each value."""
    skipped = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            skipped |= {id(part) for part in node.values}
            yield (
                node,
                "".join(
                    part.value if isinstance(part, ast.Constant) else "{}"
                    for part in node.values
                ),
            )
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in skipped
        ):
            yield node, node.value


def check_metrics(trees):
    listed = {text for _, text in strings(trees[METRICS])} | ATTRIBUTES
    for path, tree in trees.items():
        if path == TRACES:
            continue
        for node, text in strings(tree):
            if METRIC.fullmatch(text) and text not in listed:
                fail(
                    path,
                    node.lineno,
                    f"nothing stores the metric {text}: list it in {METRICS.name}",
                )


def check_setting_files(trees):
    group_only = "|".join(
        re.escape(key)
        for key in sorted(manifest._WORKFLOW_GROUP_KEYS - manifest._WORKFLOW_KEYS)
    )
    setting = re.compile(rf"(?<![\w.-])({group_only})(?::(?!//)|\.[a-z_]+)")
    for path, tree in trees.items():
        for node, text in strings(tree):
            if "workflow_config.yaml" not in text or "workflow_group.yaml" in text:
                continue
            for key in setting.findall(text):
                fail(
                    path,
                    node.lineno,
                    f"{key} is set in workflow_group.yaml: name that file instead",
                )


def check_provider_names(trees):
    names = {
        *providers.NAMES,
        *providers.RENAMED,
        *providers.RENAMED_SECTIONS,
        *(schema.SECTION for schema in providers.SCHEMAS.values()),
    } - {None}

    def named(node):
        return isinstance(node, ast.Constant) and node.value in names

    for path, tree in trees.items():
        if path.is_relative_to(CORE / "reconciler/providers"):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Subscript):
                found = named(node.slice)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                found = node.func.attr == "get" and any(map(named, node.args[:1]))
            elif isinstance(node, ast.Compare) and "provider" in ast.unparse(node):
                found = "providers.DEFAULT" in ast.unparse(node) or any(
                    map(named, ast.walk(node))
                )
            else:
                continue
            if found:
                fail(
                    path,
                    node.lineno,
                    f"`{ast.unparse(node)}` depends on one provider: add what it needs "
                    "to reconciler/providers/__init__.py and call that",
                )


def functions(tree):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node


def check_unused(trees):
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", *CODE],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    words = Counter()
    for path in {Path(name) for name in listed if name}:
        if path.is_file():
            words.update(re.findall(r"\w+", path.read_text(encoding="utf-8")))
    for path, tree in trees.items():
        for function in functions(tree):
            name = function.name
            # `@app.route("/")` and the like hand the function to a library.
            registered = any(
                isinstance(decorator, ast.Call) for decorator in function.decorator_list
            )
            if (
                words[name] == 1
                and not registered
                and not CALLED_BY_LIBRARIES.fullmatch(name)
            ):
                fail(path, function.lineno, f"nothing uses {name}: delete it")


def check_timeouts(trees):
    calls = re.findall(r"rpc (\w+)\(", CALLS.read_text(encoding="utf-8"))
    for path, tree in trees.items():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            called = ast.unparse(node.func).removesuffix(".future").rpartition(".")
            if (
                called[0]
                and called[2] in calls
                and not any(keyword.arg == "timeout" for keyword in node.keywords)
            ):
                fail(
                    path,
                    node.lineno,
                    f"{called[2]} waits forever on a stuck replica: pass `timeout=`",
                )


def check_clock(trees):
    def operands(node):
        if isinstance(node, ast.BinOp):
            return [node.left, node.right]
        if isinstance(node, ast.Compare):
            return [node.left, *node.comparators]
        return [node]

    def names(node):
        return {part.id for part in operands(node) if isinstance(part, ast.Name)}

    def reads_clock(node):
        return "time.time()" in map(ast.unparse, operands(node))

    for path, tree in trees.items():
        for function in functions(tree):
            times = {}
            for node in ast.walk(function):
                if (
                    isinstance(node, ast.Assign)
                    and isinstance(node.targets[0], ast.Name)
                    and (reads_clock(node.value) or names(node.value) & times.keys())
                ):
                    times.setdefault(node.targets[0].id, node.lineno)
            for node in ast.walk(function):
                if not isinstance(node, (ast.Compare, ast.BinOp)):
                    continue
                timed = names(node) & times.keys()
                if reads_clock(node) or len(timed) > 1:
                    for name in sorted(timed):
                        fail(
                            path,
                            times.pop(name),
                            f"{function.name} times {name} with time.time(), which can "
                            "jump: use time.monotonic()",
                        )


def check_redis_keys(trees):
    lines_by_key = {}
    for path, tree in trees.items():
        for node, text in strings(tree):
            if REDIS_KEY.fullmatch(text):
                lines_by_key.setdefault(text, {}).setdefault(path, node.lineno)
    for key, lines in lines_by_key.items():
        (path, line), *others = lines.items()
        if others:
            places = ", ".join(f"{other}:{at}" for other, at in others)
            fail(
                path,
                line,
                f"the Redis key {key} is typed in {places} too: name it once, in "
                "canyonos_shared/redis_keys.py, and import it",
            )


def check_failed_reads(trees):
    for path, tree in trees.items():
        shared = {
            id(node)
            for function in functions(tree)
            if (path, function.name) == (REQUEST_END, "call_failed")
            for node in ast.walk(function)
        }
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Compare, ast.Call)) or id(node) in shared:
                continue
            code = ast.unparse(node)
            if isinstance(node, ast.Compare):
                by_hand = "'1'" in code
            else:
                by_hand = ast.unparse(node.func) == "int"
            if by_hand and re.search(r"\bfailed\b", code) and (path, code) != ARRIVED:
                fail(
                    path,
                    node.lineno,
                    f"`{code}` reads a call's failed field by hand: use call_failed or "
                    f"call_ended from {REQUEST_END.name}",
                )


def check_workflow_files(trees):
    for path, tree in trees.items():
        if path == WORKFLOW_FILES:
            continue
        allowed = {
            id(node)
            for function in functions(tree)
            if (path, function.name) == PARSES_READ_BYTES
            for node in ast.walk(function)
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if "mode='eval'" in map(ast.unparse, node.keywords):
                    allowed.add(id(node.func))
                continue
            if isinstance(node, ast.ImportFrom):
                names = [f"{node.module}.{alias.name}" for alias in node.names]
            elif isinstance(node, ast.Attribute):
                names = [ast.unparse(node)]
            else:
                continue
            for name in names:
                for replaced, helper in HELPERS.items():
                    if f".{name}".endswith(f".{replaced}") and id(node) not in allowed:
                        fail(
                            path,
                            node.lineno,
                            f"call {helper} from {SHARED.name}/{WORKFLOW_FILES.name} "
                            f"instead of {name}",
                        )


def check_lost_calls(trees):
    known = {
        getattr(node, "name", None) or getattr(node, "id", None)
        for node in ast.walk(trees[REQUEST_END])
    }
    for name in sorted(LOST_CALL_RULES - known):
        fail(REQUEST_END, 1, f"{name} is gone: update LOST_CALL_RULES in this check")
    for path, tree in trees.items():
        if path == REQUEST_END:
            continue
        allowed = {"ROUTING_REPLICAS_KEY"} if path == ROUTING else set()
        # Each rule this module can use by a name of its own: imported, or set at the top.
        named = {
            target.id: target.id
            for node in tree.body
            if isinstance(node, ast.Assign)
            for target in node.targets
            if isinstance(target, ast.Name)
        } | {
            alias.asname or alias.name: alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                used = node.attr
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                used = named.get(node.id)
            else:
                continue
            if used in LOST_CALL_RULES - allowed:
                fail(
                    path,
                    node.lineno,
                    f"{used} is for deciding that a replica is lost: leave that to "
                    f"LostCalls in {REQUEST_END.name}",
                )


def check_failure_records(trees):
    built = {
        id(node)
        for function in functions(trees[REQUEST_END])
        if function.name == FAILURE_BUILDER
        for node in ast.walk(function)
    }
    for path, tree in trees.items():
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Dict)
                and id(node) not in built
                and any(
                    isinstance(key, ast.Constant)
                    and key.value == "failed"
                    and isinstance(value, ast.Constant)
                    and value.value == 1
                    for key, value in zip(node.keys, node.values)
                )
            ):
                fail(
                    path,
                    node.lineno,
                    "writes a failed call's record by hand: use "
                    f"{FAILURE_BUILDER} in {REQUEST_END.name}",
                )


def check_reruns(trees):
    def names(node):
        for part in ast.walk(node):
            yield getattr(part, "id", None) or getattr(part, "attr", None)
            if isinstance(part, ast.Call):
                yield from (getattr(arg, "value", None) for arg in part.args)
            elif isinstance(part, ast.Subscript):
                yield getattr(part.slice, "value", None)

    for path, tree in trees.items():
        allowed = {
            id(node)
            for function in functions(tree)
            if (path, function.name) in RERUN_DECISIONS
            for node in ast.walk(function)
        }
        for node in ast.walk(tree):
            if id(node) in allowed:
                continue
            if isinstance(node, ast.Compare) and RERUN_COUNTS.intersection(names(node)):
                fail(
                    path,
                    node.lineno,
                    f"`{ast.unparse(node)}` decides whether a call runs again: call "
                    "request_end.may_run_again",
                )
            elif path != LIMITS and "MAX_RERUNS_KEY" in (
                getattr(node, "id", None),
                getattr(node, "attr", None),
            ):
                fail(
                    path,
                    node.lineno,
                    "reads max_reruns itself: call governance.max_reruns",
                )


def parsed(folder):
    return {
        path: ast.parse(path.read_text(encoding="utf-8"))
        for path in sorted(folder.rglob("*.py"))
    }


core = parsed(CORE)
check_metrics(core)
check_setting_files(core | parsed(CLI))
check_provider_names(core)
check_unused(core)
check_timeouts(core)
check_clock(core)
check_redis_keys(core | parsed(SHARED))
check_failed_reads(core)
check_workflow_files(core | parsed(SHARED))
check_lost_calls(core)
check_failure_records(core)
check_reruns(core)

for failure in failures:
    print(failure)
sys.exit(1 if failures else 0)
