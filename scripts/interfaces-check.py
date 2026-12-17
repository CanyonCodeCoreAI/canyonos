# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Check that every implementation an interface's entry point names is banned from direct
import in its package's pyproject.toml and, for a registry of modules, checked against the
Protocol under `if TYPE_CHECKING:` and changed nowhere but its literal. Reads the files under
the root it is given, never runs them."""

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


def _named_modules(tree, name, package):
    """The modules the dict `name` names (each value's first string), or those the function
    `name` imports what it calls from; None for a class defined beside it, which can't be
    banned. `package` is the module's own, for its relative imports."""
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
            modules = set()
            for n in ast.walk(node):
                if isinstance(n, ast.Call):
                    first, *rest = ast.unparse(n.func).split(".")
                    if first in local:
                        modules.add(None)
                    elif imported.get(first, "").startswith("canyonos"):
                        modules.add(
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
    for path, name, protocol, loads, pyproject in INTERFACES:
        tree = _parse(root, path, ast.parse)
        lint = _parse(root, pyproject, tomllib.loads)["tool"]["ruff"]["lint"]
        banned = lint["flake8-tidy-imports"]["banned-api"]
        checked = _checked_modules(tree, protocol)
        for module in _named_modules(tree, name, list(Path(path).parts[2:-1])):
            if module is None:
                failures.append(
                    f"{path}: move each class {name} calls to its own module, banned in {pyproject}"
                )
                continue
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
    for failure in failures:
        print(failure, file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
