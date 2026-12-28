# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Check that every implementation an interface's entry point names is banned from direct
import in its package's pyproject.toml and, for a registry of modules, checked against the
Protocol under `if TYPE_CHECKING:` and changed nowhere but its literal. Outside the target
entry points and the modules that implement one target alone, flags code that checks a
target or reads CANYONOS_TARGET. Reads the files under the root it is given, never runs them."""

import ast
import sys
import tomllib
from pathlib import Path

# Entry point file, the registry dict or function there, the Protocol (None: ty checks the
# return type), what the entry point loads from each module the dict names, the ban's pyproject.
INTERFACES = [
    (
        "packages/core/canyonos_core/reconciler/providers/__init__.py",
        "_PACKAGES",
        "ReconcilerProvider",
        "._provider",
        "packages/core/pyproject.toml",
    ),
    (
        "packages/cli/canyonos/targets/__init__.py",
        "TARGETS",
        "Target",
        "",
        "packages/cli/pyproject.toml",
    ),
    (
        "packages/core/canyonos_core/controller/orchestrator.py",
        "orchestrator_for",
        None,
        None,
        "packages/core/pyproject.toml",
    ),
    (
        "packages/core/canyonos_core/controller/orchestrator.py",
        "_RUNTIMES",
        "Runtime",
        "",
        "packages/core/pyproject.toml",
    ),
    (
        "packages/core/canyonos_core/llm_gateway/providers/__init__.py",
        "build_registry",
        None,
        None,
        "packages/core/pyproject.toml",
    ),
]

MUTATORS = {
    "update",
    "setdefault",
    "pop",
    "popitem",
    "clear",
    "__setitem__",
    "__delitem__",
    "__ior__",
}

# The registries that pick by target: their entry points, and each module one alone
# implements, may check the target.
TARGET_PICKERS = {"TARGETS", "orchestrator_for", "_RUNTIMES"}
# An unset target, "", is Docker.
TARGET_NAMES = {"", "docker", "kubernetes", "venv"}
# What reads a target: a `target` name, attribute or key, CANYONOS_TARGET, TARGET_ENV.
TARGET_READS = {"target", "CANYONOS_TARGET", "TARGET_ENV"}
# Code outside the interfaces that still checks a target or reads CANYONOS_TARGET, as
# "file:enclosing function", each with why it may.
TARGET_CHECKS_ALLOWED = {
    # The config check: Kubernetes needs its kubernetes: section.
    "packages/core/canyonos_core/schema/manifest.py:_target",
    # The config check: toy on Docker, and venv, need the local provider.
    "packages/core/canyonos_core/schema/manifest.py:load_deployment",
    "packages/core/canyonos_core/schema/manifest.py:load_workflow_group",
    # The config load: venv always runs toy.
    "packages/core/canyonos_core/schema/manifest.py:load_deployment_config",
    "packages/core/canyonos_core/schema/manifest.py:load_workflow_group_config",
    # Refuses to run the Kubernetes Global Controller anywhere else.
    "packages/core/canyonos_core/kubernetes/run_gc.py:run",
    # A Kubernetes-only setting: its in-cluster build reads keys from a Secret.
    "packages/core/canyonos_core/workspace_jobs.py:_keys_in_secret",
}


def _named_modules(tree, name, package):
    """The modules the dict `name` names (each value's first string), or those the function
    `name` imports what it calls from, once per name it calls; None for a class defined
    beside it, which can't be banned. `package` is the module's own, for its relative imports."""
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name
            for target in node.targets
        ):
            return [
                next(
                    n.value
                    for n in ast.walk(value)
                    if isinstance(n, ast.Constant) and isinstance(n.value, str)
                )
                for value in node.value.values
            ]
        if isinstance(node, ast.FunctionDef) and node.name == name:
            imported = {}
            for n in ast.walk(tree):
                if isinstance(n, ast.ImportFrom):
                    base = package[: len(package) - n.level + 1] if n.level else []
                    module = ".".join([*base, *filter(None, [n.module])])
                    imported |= {
                        a.asname or a.name: f"{module}.{a.name}" for a in n.names
                    }
                elif isinstance(n, ast.Import):
                    for a in n.names:
                        bound = a.asname or a.name.split(".")[0]
                        imported[bound] = a.name if a.asname else bound
            local = {n.name for n in tree.body if isinstance(n, ast.ClassDef)}
            modules = []
            for func in {
                ast.unparse(n.func) for n in ast.walk(node) if isinstance(n, ast.Call)
            }:
                first, *rest = func.split(".")
                if first in local:
                    modules.append(None)
                elif imported.get(first, "").startswith("canyonos"):
                    modules.append(
                        ".".join([imported[first], *rest]).rpartition(".")[0]
                    )
            return sorted(modules, key=str)
    raise SystemExit(f"No {name} found")


def _checked_modules(tree, protocol):
    """The modules assigned to `protocol` under the module's `if TYPE_CHECKING:`."""
    for node in tree.body:
        if (
            isinstance(node, ast.If)
            and getattr(node.test, "id", None) == "TYPE_CHECKING"
        ):
            aliases = {
                alias.asname or alias.name: f"{n.module}.{alias.name}"
                for n in node.body
                if isinstance(n, ast.ImportFrom)
                for alias in n.names
            }
            return {
                aliases[n.value.id]
                for n in node.body
                if isinstance(n, ast.AnnAssign)
                and getattr(n.annotation, "id", None) == protocol
                and getattr(n.value, "id", None) in aliases
            }
    return set()


def _changes(tree, name):
    """The lines that assign, change or delete `name`, by name or as an attribute."""

    def named(n):
        return getattr(n, "id", getattr(n, "attr", None)) == name

    return [
        n.lineno
        for n in ast.walk(tree)
        if (named(n) and not isinstance(getattr(n, "ctx", ast.Load()), ast.Load))
        or (
            isinstance(n, ast.Subscript)
            and named(n.value)
            and not isinstance(n.ctx, ast.Load)
        )
        or (isinstance(n, ast.Attribute) and named(n.value) and n.attr in MUTATORS)
    ]


def _reads_target(node, aliases):
    """Whether `node` reads a target: `configured_target()`, `target()`, a TARGET_READS
    name, attribute, `.get()` or `[]`, or a name in `aliases`, past str(), .casefold()
    and .lower()."""
    while isinstance(node, (ast.Call, ast.Subscript)):
        if isinstance(node, ast.Subscript):
            node = node.slice
            continue
        name = getattr(node.func, "attr", getattr(node.func, "id", None))
        if name in ("configured_target", "target"):
            return True
        if name in ("str", "get", "getenv") and node.args:
            node = node.args[0]
        elif name in ("casefold", "lower"):
            node = node.func.value
        else:
            return False
    if isinstance(node, ast.Name) and node.id in aliases:
        return True
    name = getattr(node, "attr", getattr(node, "id", getattr(node, "value", None)))
    return isinstance(name, str) and (name in TARGET_READS or name.endswith("_target"))


def _names_a_target(node):
    """Whether `node` is a target's name, or a tuple, list or set holding one."""
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return any(_names_a_target(element) for element in node.elts)
    return isinstance(node, ast.Constant) and node.value in TARGET_NAMES


def _target_checks(tree):
    """The (line, enclosing function or None) of each comparison or `match` of a target
    with a target's name, `not` of a target, and use of TARGET_ENV or "CANYONOS_TARGET",
    in `tree`. A name its function assigns a target to reads one too."""
    found = set()

    def visit(node, function, aliases):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
            aliases = set(aliases)
            for n in ast.walk(node):
                if isinstance(n, (ast.Assign, ast.AnnAssign)) and n.value:
                    if _reads_target(n.value, aliases):
                        names = n.targets if isinstance(n, ast.Assign) else [n.target]
                        aliases |= {t.id for t in names if isinstance(t, ast.Name)}
        if isinstance(node, ast.Compare):
            sides = [node.left, *node.comparators]
            if any(
                isinstance(op, (ast.Eq, ast.NotEq, ast.In, ast.NotIn))
                and (
                    (_reads_target(a, aliases) and _names_a_target(b))
                    or (_reads_target(b, aliases) and _names_a_target(a))
                )
                for op, a, b in zip(node.ops, sides, sides[1:])
            ):
                found.add((node.lineno, function))
        elif (
            (
                isinstance(node, ast.Match)
                and _reads_target(node.subject, aliases)
                and any(
                    isinstance(p, ast.MatchValue) and _names_a_target(p.value)
                    for case in node.cases
                    for p in ast.walk(case.pattern)
                )
            )
            or (
                isinstance(node, ast.UnaryOp)
                and isinstance(node.op, ast.Not)
                and _reads_target(node.operand, aliases)
            )
            or "TARGET_ENV" in (getattr(node, "id", None), getattr(node, "attr", None))
            or (isinstance(node, ast.Constant) and node.value == "CANYONOS_TARGET")
        ):
            found.add((node.lineno, function))
        for child in ast.iter_child_nodes(node):
            visit(child, function, aliases)

    visit(tree, None, set())
    return sorted(found, key=str)


def _read(root, path):
    """The text of `path` under `root`, refusing a symlink that leads outside `root`."""
    file = (root / path).resolve()
    if not file.is_relative_to(root.resolve()):
        raise SystemExit(f"{path}: leads outside {root}")
    return file.read_text(encoding="utf-8")


def _parse(root, path, parse):
    """`path` under `root` parsed; only its name on an error, as a traceback would print its lines."""
    try:
        return parse(_read(root, path))
    except (SyntaxError, ValueError):
        raise SystemExit(f"{path}: could not be parsed") from None


def _covered(module, prefixes):
    return any(module == p or module.startswith(p + ".") for p in prefixes)


def main():
    root = (
        Path(sys.argv[1])
        if len(sys.argv) > 1
        else Path(__file__).resolve().parent.parent
    )
    failures = []
    # The target entry points and single-target implementations, where a target may be checked.
    target_files = {
        Path(path) for path, name, *_ in INTERFACES if name in TARGET_PICKERS
    }
    for path, name, protocol, loads, pyproject in INTERFACES:
        tree = _parse(root, path, ast.parse)
        lint = _parse(root, pyproject, tomllib.loads)["tool"]["ruff"]["lint"]
        banned = lint["flake8-tidy-imports"]["banned-api"]
        checked = _checked_modules(tree, protocol)
        modules = _named_modules(tree, name, list(Path(path).parts[2:-1]))
        for module in sorted(set(modules), key=str):
            if module is None:
                failures.append(
                    f"{path}: move each class {name} calls to its own module, banned in {pyproject}"
                )
                continue
            if name in TARGET_PICKERS and modules.count(module) == 1:
                target_files.add(
                    Path(
                        *Path(path).parts[:2], *f"{module}{loads or ''}".split(".")
                    ).with_suffix(".py")
                )
            if not _covered(module, banned):
                failures.append(
                    f"{path}: add {module} to {pyproject}'s banned-api, so only its interface imports it"
                )
            if protocol and f"{module}{loads}" not in checked:
                failures.append(
                    f"{path}: assign {module}{loads} to {protocol} under `if TYPE_CHECKING:`, so ty checks it"
                )
        if protocol:
            for file in sorted(root.joinpath(*Path(path).parts[:2]).rglob("*.py")):
                file = file.relative_to(root)
                lines = _changes(_parse(root, file, ast.parse), name)
                if file == Path(path):
                    lines = lines[1:]  # its literal
                failures += [
                    f"{file}:{line}: change {name} only in its literal in {path}"
                    for line in lines
                ]
    for package in sorted({Path(path).parts[:2] for path, *_ in INTERFACES}):
        for file in sorted(root.joinpath(*package).rglob("*.py")):
            file = file.relative_to(root)
            if file in target_files or "tests" in file.parts:
                continue
            failures += [
                f"{file}:{line}: ask the target's interface instead of checking the "
                "target or reading CANYONOS_TARGET"
                for line, function in _target_checks(_parse(root, file, ast.parse))
                if f"{file.as_posix()}:{function}" not in TARGET_CHECKS_ALLOWED
            ]
    for failure in failures:
        print(failure, file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
