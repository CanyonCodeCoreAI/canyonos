# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Checks the Python beside a workflow's config that the schema can't read: a class the
controller loads by name, or a method the executor calls without awaiting. What each
agent's packages would do in its image is checked in `package_checks`."""

import argparse
import ast
import json
import os
import sys
import textwrap
from collections import Counter
from typing import NamedTuple

from canyonos_core.package_checks import check_packages
from canyonos_core.schema import CONFIG_PATH, check_workflow
from canyonos_shared.agent_image import FLAT_FILES
from canyonos_shared.findings import ERROR, WARNING

UNCHECKED = 2
WRAP_WIDTH = 78


class ManifestNotFound(RuntimeError):
    """Raised by `validate_root` when the workflow has no manifest to check."""


class Finding(NamedTuple):
    """One rejected contract: where it is written, what breaks if it ships, and
    whether it stops the deploy (`ERROR`) or is only shown (`WARNING`)."""

    code: str
    path: str
    line: int
    summary: str
    mechanism: str
    level: str = ERROR


def _parse(path):
    """`(AST, None)` or `(None, error)`, without importing the file."""
    try:
        with open(path, "rb") as handle:
            source = handle.read()
    except OSError as exc:
        return None, str(exc)
    try:
        return ast.parse(source, filename=path), None
    except SyntaxError as exc:
        return None, f"{exc.msg} (line {exc.lineno})"
    except ValueError as exc:
        # A null byte, which Python 3.10 reports as ValueError.
        return None, str(exc)


def _parameter_names(node):
    """Every keyword-callable parameter, excluding `self`/`cls`."""
    args = node.args
    positional = [arg.arg for arg in args.args]
    if not args.posonlyargs and positional and positional[0] in ("self", "cls"):
        positional = positional[1:]
    return positional + [arg.arg for arg in args.kwonlyargs]


def _positional_only(node, sent):
    """Parameters before `/` that a call passing `sent` by keyword breaks: a required
    one is never filled; a name sent to one raises TypeError or goes to `**kwargs`."""
    names = [arg.arg for arg in node.args.posonlyargs]
    if names and names[0] in ("self", "cls"):
        names = names[1:]
    required = _required_parameters(node)
    return [name for name in names if name in required or name in sent]


def _required_parameters(node):
    """Parameters with no default, excluding `self`/`cls`."""
    args = node.args
    positional = [arg.arg for arg in args.posonlyargs + args.args]
    if positional and positional[0] in ("self", "cls"):
        positional = positional[1:]
    if args.defaults:
        positional = positional[: len(positional) - len(args.defaults)]
    kwonly = [
        arg.arg
        for arg, default in zip(args.kwonlyargs, args.kw_defaults)
        if default is None
    ]
    return positional + kwonly


def _module_path(entrypoint):
    """The dotted module name an entrypoint has inside the container."""
    normalized = os.path.normpath(entrypoint.replace("\\", "/"))
    return os.path.splitext(normalized)[0].replace(os.sep, "/").replace("/", ".")


class _Class(NamedTuple):
    """A class statement, and the file and module it was read from."""

    node: ast.ClassDef
    path: str
    tree: ast.Module


# A name only running the module could resolve: a call, package, star import or branch.
_UNREADABLE = "unreadable"


def _inside(root, path):
    """Whether `path` resolves to a file under `root`, symlinks followed."""
    real_root = os.path.realpath(root)
    try:
        common = os.path.commonpath([real_root, os.path.realpath(path)])
    except ValueError:
        # A different drive on Windows.
        return False
    return common == real_root


def _binds(node, name):
    """Whether anything inside `node` binds `name`."""
    for child in ast.walk(node):
        if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if child.name == name:
                return True
        elif isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
            if child.id == name:
                return True
        elif isinstance(child, (ast.Import, ast.ImportFrom)):
            for alias in child.names:
                if alias.name == "*" or (alias.asname or alias.name) == name:
                    return True
    return False


def _imported_parts(root, path, node):
    """The dotted module an `ImportFrom` in `path` reads, split, a relative one
    resolved against `path`."""
    if node.level:
        package = os.path.dirname(os.path.relpath(path, root))
        for _ in range(node.level - 1):
            package = os.path.dirname(package)
        parts = package.split(os.sep) if package else []
    else:
        parts = []
    return parts + (node.module.split(".") if node.module else [])


def _source_file(root, parts):
    """The file the module `parts` (a dotted name, split) is read from, or None outside
    the workflow."""
    base = os.path.join(root, *parts)
    for candidate in (base + ".py", os.path.join(base, "__init__.py")):
        if os.path.isfile(candidate) and _inside(root, candidate):
            return candidate
    return None


def _imported_file(root, path, node):
    """The source file an `ImportFrom` reads, or None outside the workflow."""
    return _source_file(root, _imported_parts(root, path, node))


def _resolve_class(root, path, tree, name, seen=frozenset()):
    """What `name` is at module level, as the controller's getattr(module, name) finds
    it: a `_Class`, None, or `_UNREADABLE`."""
    if (path, name) in seen:
        return _UNREADABLE
    seen = seen | {(path, name)}

    binding = None
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == name:
            binding = _Class(node, path, tree)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id == name for t in targets):
                value = node.value
                binding = (
                    _resolve_class(root, path, tree, value.id, seen)
                    if isinstance(value, ast.Name)
                    else _UNREADABLE
                )
        elif isinstance(node, ast.ImportFrom):
            alias = next(
                (
                    a
                    for a in node.names
                    if a.name == "*" or (a.asname or a.name) == name
                ),
                None,
            )
            if alias is not None:
                binding = _UNREADABLE
                imported = _imported_file(root, path, node)
                if alias.name != "*" and imported is not None:
                    imported_tree, _ = _parse(imported)
                    if imported_tree is not None:
                        binding = _resolve_class(
                            root, imported, imported_tree, alias.name, seen
                        )
        elif _binds(node, name):
            binding = _UNREADABLE
    return binding


def _methods(root, cls, seen=frozenset()):
    """`({name: (node, path) or None}, complete)` for a class and its bases."""
    methods = {}
    for node in cls.node.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            methods[node.name] = (node, cls.path)
        else:
            for child in ast.walk(node):
                if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                    methods[child.id] = None
    complete = "__getattr__" not in methods
    seen = seen | {(cls.path, cls.node.name)}
    for base in cls.node.bases:
        if isinstance(base, ast.Name) and base.id == "object":
            continue
        resolved = (
            _resolve_class(root, cls.path, cls.tree, base.id)
            if isinstance(base, ast.Name)
            else _UNREADABLE
        )
        if not isinstance(resolved, _Class) or (
            (resolved.path, resolved.node.name) in seen
        ):
            complete = False
            continue
        inherited, base_complete = _methods(root, resolved, seen)
        complete = complete and base_complete
        for name, found in inherited.items():
            methods.setdefault(name, found)
    return methods, complete


def _check_adapter(report, root, entrypoint_path, agent_spec):
    """The class the controller loads, and the methods it calls on it."""
    tree, error = _parse(entrypoint_path)
    if tree is None:
        report.add(
            "CANYON-ADAPTER-CLASS",
            entrypoint_path,
            0,
            f"the entrypoint does not parse: {error}",
            "The agent's replica can't load it, so the agent would not start.",
        )
        return

    cls = _resolve_class(root, entrypoint_path, tree, agent_spec.name)
    if cls is _UNREADABLE:
        return
    if cls is None:
        defined = [node.name for node in tree.body if isinstance(node, ast.ClassDef)]
        found = ", ".join(defined) if defined else "no classes at all"
        report.add(
            "CANYON-ADAPTER-CLASS",
            entrypoint_path,
            1,
            f"no class named `{agent_spec.name}` at module level (found: {found})",
            "The agent's replica loads the class by the entry's name, so the agent "
            "would not start. The two names must be exactly the same.",
        )
        return

    methods, complete = _methods(root, cls)
    _check_constructor(report, agent_spec.name, methods)
    for function in agent_spec.functions:
        _check_method(report, cls.path, agent_spec.name, function, methods, complete)


def _check_constructor(report, name, methods):
    """The controller constructs the agent with no arguments."""
    if methods.get("__init__") is None:
        return
    init, path = methods["__init__"]
    required = _required_parameters(init)
    if not required:
        return
    report.add(
        "CANYON-ADAPTER-INIT",
        path,
        init.lineno,
        f"`{name}.__init__` requires {', '.join(required)}",
        "The agent's replica calls it with no arguments, so the agent would not "
        "start. Read configuration from the environment inside __init__ instead.",
    )


def _check_method(report, class_path, class_name, function, methods, complete):
    """One declared function against the method it is generated from."""
    if function.name not in methods:
        if not complete:
            return
        report.add(
            "CANYON-ADAPTER-SIGNATURE",
            class_path,
            0,
            f"`{class_name}` has no method `{function.name}`",
            "Its `functions` entry gives callers a stub for it; the controller then "
            f"answers \"Agent {class_name} has no method '{function.name}'\".",
        )
        return
    if methods[function.name] is None:
        return
    method, path = methods[function.name]

    if isinstance(method, ast.AsyncFunctionDef):
        report.add(
            "CANYON-ADAPTER-ASYNC",
            path,
            method.lineno,
            f"`{class_name}.{function.name}` is `async def`",
            "The executor calls method(**args) with no await, so Redis receives "
            "'<coroutine object ...>'. Keep the signature synchronous and call "
            "asyncio.run(...) inside the body.",
        )

    declared = [argument.name for argument in function.arguments]
    positional_only = _positional_only(method, declared)
    if positional_only:
        report.add(
            "CANYON-ADAPTER-SIGNATURE",
            path,
            method.lineno,
            f"`{class_name}.{function.name}` takes "
            f"{', '.join(positional_only)} positional-only (before `/`)",
            "The controller does method(**args), passing every argument by "
            "keyword, so a parameter before `/` never receives it: TypeError at "
            "request time, or with **kwargs the value lands there and the "
            "parameter keeps its default. Move it after the `/`.",
        )

    actual = _parameter_names(method)
    missing = (
        []
        if method.args.kwarg is not None
        else [
            name
            for name in declared
            if name not in actual and name not in positional_only
        ]
    )
    if missing:
        report.add(
            "CANYON-ADAPTER-SIGNATURE",
            path,
            method.lineno,
            f"`{class_name}.{function.name}` has no parameter "
            f"{', '.join(repr(name) for name in missing)}, but its `functions` "
            "entry declares it",
            "The controller does method(**args) with the declared argument "
            "names. A mismatch is TypeError: unexpected keyword argument, at "
            "request time.",
        )

    unfilled = [
        name
        for name in _required_parameters(method)
        if name not in declared and name not in positional_only
    ]
    if unfilled:
        report.add(
            "CANYON-ADAPTER-SIGNATURE",
            path,
            method.lineno,
            f"`{class_name}.{function.name}` requires {', '.join(unfilled)}, "
            "which its `functions` entry does not declare",
            "Only declared arguments are ever sent, and the generated stub "
            "gives none of them a default. Declare them in the agent's "
            "functions or default them in the signature.",
        )


def _check_flat_collisions(report, root):
    """A workflow module at the source root the runtime's own copy lands on."""
    for entry in sorted(os.listdir(root)):
        if entry not in FLAT_FILES:
            continue
        path = os.path.join(root, entry)
        if not os.path.isfile(path):
            continue
        report.add(
            "CANYON-FLAT-COLLISION",
            path,
            1,
            f"a workflow module named `{entry}` sits at the root of the source copy",
            "The shared CanyonOS Core runtime is copied flat into the image "
            f"after the workflow sweep, so this file is replaced by Core's own "
            f"{entry}. Rename it or move it into a package directory.",
        )


def _check_package_reexport(report, root, agent_spec):
    """The entrypoint's package must not import from the entrypoint itself."""
    package, _, module = _module_path(agent_spec.entrypoint).rpartition(".")
    if not package:
        return
    init_path = os.path.join(root, *package.split("."), "__init__.py")
    if not os.path.isfile(init_path):
        return

    tree, _ = _parse(init_path)
    if tree is None:
        return

    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        target = node.module or ""
        if node.level:
            hit = target == module or (
                not node.module and any(alias.name == module for alias in node.names)
            )
        else:
            hit = target in (module, f"{package}.{module}")
        if not hit:
            continue
        report.add(
            "CANYON-PACKAGE-REEXPORT",
            init_path,
            node.lineno,
            f"`{package}/__init__.py` re-exports from `{module}`, the "
            f"entrypoint for {agent_spec.name}",
            f"Any peer image that imports anything from `{package}` re-runs "
            "this re-export against the stub and dies at container startup with "
            f"ImportError. Point `entrypoint` at a module `{package}/"
            "__init__.py` does not re-export from; add one that imports the "
            "real module if every existing module is re-exported.",
        )
        return


# Calls that write to a path they are given: its position and its keyword.
_WRITING_CALLS = {
    "open": (0, "file"),
    "io.open": (0, "file"),
    "codecs.open": (0, "filename"),
    "os.makedirs": (0, "name"),
    "os.mkdir": (0, "path"),
    "shutil.copy": (1, "dst"),
    "shutil.copy2": (1, "dst"),
    "shutil.copyfile": (1, "dst"),
    "shutil.copytree": (1, "dst"),
    "shutil.move": (1, "dst"),
    "sqlite3.connect": (0, "database"),
    "logging.FileHandler": (0, "filename"),
    "logging.handlers.RotatingFileHandler": (0, "filename"),
    "logging.handlers.TimedRotatingFileHandler": (0, "filename"),
    "logging.basicConfig": (None, "filename"),
}
# Methods of a pathlib.Path that write to it.
_PATH_WRITES = frozenset({"write_text", "write_bytes", "mkdir", "touch", "open"})
# The position of the mode of the calls above that read unless it says otherwise.
_MODE_POSITIONS = {"open": 1, "io.open": 1, "codecs.open": 1, "Path.open": 0}
# Methods of pandas, matplotlib, PIL and numpy that save to their first argument.
_SAVES = frozenset(
    {"to_csv", "to_excel", "to_json", "to_parquet", "to_pickle", "savefig", "save"}
)
# Calls that give a path built from their first argument, and the working folder.
_PATH_FROM_FIRST = frozenset(
    {
        "pathlib.Path",
        "pathlib.PurePath",
        "os.path.join",
        "os.path.abspath",
        "os.path.dirname",
        "os.path.normpath",
        "os.path.realpath",
        "os.fspath",
        "str",
    }
)
_PATH_METHODS = frozenset(
    {"resolve", "absolute", "joinpath", "with_name", "with_suffix"}
)
_WORKING_FOLDER = frozenset({"os.getcwd", "pathlib.Path.cwd"})


def _imported_names(tree):
    """`{local name: dotted name}` of each module and name a file imports absolutely."""
    names = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                first = alias.name.split(".")[0]
                names[alias.asname or first] = alias.name if alias.asname else first
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for alias in node.names:
                names[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return names


def _dotted(node, imports):
    """The dotted name `node` is written as, its imports resolved, or None."""
    attributes = []
    while isinstance(node, ast.Attribute):
        attributes.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    return ".".join([imports.get(node.id, node.id), *reversed(attributes)])


def _bound_once(tree):
    """`{name: value}` of each name the file binds once, and by a plain assignment:
    not again as a parameter, a loop variable or by another assignment."""
    values, bindings = {}, Counter()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bindings[node.id] += 1
        elif isinstance(node, ast.arg):
            bindings[node.arg] += 1
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        else:
            continue
        if isinstance(target, ast.Name):
            values[target.id] = value
    return {name: value for name, value in values.items() if bindings[name] == 1}


def _is_relative(text):
    """Whether the string `text` is a relative file path: not absolute, a drive's, a
    home folder's, a URL or SQLite's `:memory:`."""
    return bool(
        text
        and not text.startswith(("/", "\\", "~", ":"))
        and not (len(text) > 1 and text[1] == ":")
        and "://" not in text
    )


def _inside_app(node, imports, constants, seen=frozenset()):
    """Whether the path `node` gives is in the agent's working folder or beside its
    code: relative, or built from `__file__` or the working folder."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str) and _is_relative(node.value)
    if isinstance(node, ast.JoinedStr):
        first = node.values[0] if node.values else None
        if isinstance(first, ast.FormattedValue):
            return _inside_app(first.value, imports, constants, seen)
        return first is not None and _inside_app(first, imports, constants, seen)
    if isinstance(node, ast.Name):
        if node.id == "__file__":
            return True
        if node.id in seen or node.id not in constants:
            return False
        return _inside_app(constants[node.id], imports, constants, seen | {node.id})
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Div, ast.Add)):
        return _inside_app(node.left, imports, constants, seen)
    if isinstance(node, ast.Attribute) and node.attr in ("parent", "parents"):
        return _inside_app(node.value, imports, constants, seen)
    if isinstance(node, ast.Subscript):
        return _inside_app(node.value, imports, constants, seen)
    if not isinstance(node, ast.Call):
        return False
    name = _dotted(node.func, imports)
    if name in _WORKING_FOLDER:
        return True
    if name in _PATH_FROM_FIRST:
        return bool(node.args) and _inside_app(node.args[0], imports, constants, seen)
    return (
        isinstance(node.func, ast.Attribute)
        and node.func.attr in _PATH_METHODS
        and _inside_app(node.func.value, imports, constants, seen)
    )


def _argument(call, position, keyword):
    """The argument a call passes at `position` or as `keyword`, or None."""
    if position is not None and len(call.args) > position:
        argument = call.args[position]
        return None if isinstance(argument, ast.Starred) else argument
    return next((k.value for k in call.keywords if k.arg == keyword), None)


def _writes(call, kind):
    """Whether a call of `kind` that reads unless its mode says otherwise writes:
    its mode is written out and has w, a, x or +."""
    if kind not in _MODE_POSITIONS:
        return True
    mode = _argument(call, _MODE_POSITIONS[kind], "mode")
    return (
        isinstance(mode, ast.Constant)
        and isinstance(mode.value, str)
        and any(letter in mode.value for letter in "wax+")
    )


def _written_path(call, imports, constants):
    """The path a call writes to inside the agent's working folder, or None."""
    name = _dotted(call.func, imports)
    if name in _WRITING_CALLS:
        path = _argument(call, *_WRITING_CALLS[name])
        kind = name
    elif not isinstance(call.func, ast.Attribute):
        return None
    elif call.func.attr in _PATH_WRITES:
        path = call.func.value
        kind = "Path.open" if call.func.attr == "open" else call.func.attr
    elif call.func.attr in _SAVES:
        path = _argument(call, 0, "path")
        kind = call.func.attr
    else:
        return None
    if path is None or not _writes(call, kind):
        return None
    return path if _inside_app(path, imports, constants) else None


def _is_main_block(node):
    """Whether `node` is an `if __name__ == "__main__":`, which an import never runs."""
    test = node.test if isinstance(node, ast.If) else None
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == "__name__"
        and len(test.comparators) == 1
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value == "__main__"
    )


def _loaded_files(root, entrypoint_paths):
    """`{path: tree}` of each workflow file agents run: their entrypoints, and the
    workflow modules those import, through any number of files."""
    loaded = {}
    pending = list(entrypoint_paths)
    while pending:
        path = pending.pop()
        if path in loaded:
            continue
        tree, _ = _parse(path)
        if tree is None:
            continue  # an entrypoint's is CANYON-ADAPTER-CLASS
        loaded[path] = tree
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = alias.name.split(".")
                    pending += [
                        _source_file(root, parts[:end])
                        for end in range(1, len(parts) + 1)
                    ]
            elif isinstance(node, ast.ImportFrom):
                parts = _imported_parts(root, path, node)
                pending.append(_source_file(root, parts))
                pending += [
                    _source_file(root, [*parts, alias.name]) for alias in node.names
                ]
        pending = [file for file in pending if file is not None]
    return loaded


def _check_relative_writes(report, root, entrypoint_paths):
    """Writes into /app, the agent's working folder, which is read-only on Kubernetes."""
    for path, tree in sorted(_loaded_files(root, entrypoint_paths).items()):
        imports, constants = _imported_names(tree), _bound_once(tree)
        for statement in tree.body:
            if _is_main_block(statement):
                continue
            for node in ast.walk(statement):
                if not isinstance(node, ast.Call):
                    continue
                written = _written_path(node, imports, constants)
                if written is None:
                    continue
                shown = ast.unparse(written)
                if len(shown) > 60:
                    shown = shown[:59] + "…"
                report.warn(
                    "CANYON-RELATIVE-WRITE",
                    path,
                    node.lineno,
                    f"`{ast.unparse(node.func)}` writes to `{shown}`, inside the "
                    "workflow folder",
                    "An agent runs in /app, its image's copy of the workflow folder, "
                    "so a relative path, or one beside `__file__`, lands there. On "
                    "Kubernetes /app is read-only and the write fails with OSError: "
                    "[Errno 30] Read-only file system. Elsewhere the file stays with "
                    "that one replica and is gone when the replica is replaced. Write "
                    "scratch files under /tmp, as `tempfile` does, and keep what must "
                    "last, or what other replicas read, in a store outside the replica.",
                )


class _Report:
    """The findings so far, with every path written relative to the workflow root."""

    def __init__(self, root):
        self.root = root
        self.findings = []

    def add(self, code, path, line, summary, mechanism, level=ERROR):
        self.findings.append(
            Finding(code, self.relative(path), line or 0, summary, mechanism, level)
        )

    def warn(self, code, path, line, summary, mechanism):
        self.add(code, path, line, summary, mechanism, WARNING)

    def relative(self, path):
        if not path:
            return ""
        try:
            return os.path.relpath(path, self.root)
        except ValueError:
            # A different drive on Windows: the absolute path is all there is.
            return path


def validate_root(root, keys_in_secret=False, toy=False, packages=False):
    """Every violation in the workflow at `root`, schema first, contracts after.
    `keys_in_secret` is `check_workflow`'s; `toy` when its workflow group runs in toy
    mode; `packages` to also resolve each agent's packages with uv, which needs the
    network (see `package_checks`)."""
    root = os.path.abspath(root)
    if not os.path.isfile(os.path.join(root, CONFIG_PATH)):
        raise ManifestNotFound(
            f"{CONFIG_PATH} not found in {root}, so nothing was checked."
        )

    report = _Report(root)
    manifest, violations = check_workflow(root, keys_in_secret)
    for violation in violations:
        report.add(
            "CANYON-SCHEMA",
            violation.path,
            violation.line,
            f"{violation.field}: {violation.message}"
            if violation.field
            else violation.message,
            "The in-container deploy runs this same check before it generates a "
            "single stub, and rejects the workflow rather than building it.",
        )

    if manifest is None:
        return _sorted(report.findings)

    entrypoint_paths = []
    for agent_spec in manifest.agents:
        entrypoint_path = os.path.join(root, agent_spec.entrypoint)
        if not os.path.isfile(entrypoint_path) or not _inside(root, entrypoint_path):
            continue  # reported by check_workflow
        entrypoint_paths.append(entrypoint_path)
        _check_adapter(report, root, entrypoint_path, agent_spec)
        _check_package_reexport(report, root, agent_spec)

    _check_flat_collisions(report, root)
    check_packages(report, root, manifest, toy=toy, compile_packages=packages)
    _check_relative_writes(report, root, entrypoint_paths)
    return _sorted(report.findings)


def _sorted(findings):
    """Errors, then warnings, each grouped by code, then by where they are."""
    return sorted(
        findings,
        key=lambda finding: (
            finding.level != ERROR,
            finding.code,
            finding.path,
            finding.line,
        ),
    )


def count(findings, level):
    """How many of `findings` are at `level`."""
    return sum(finding.level == level for finding in findings)


def payload(root, findings):
    """The JSON object `--json` prints, and the CLI renders from."""
    return {
        "root": root,
        "errors": count(findings, ERROR),
        "warnings": count(findings, WARNING),
        "findings": [finding._asdict() for finding in findings],
    }


def finding_text(finding):
    """Return the lines `canyonos validate` prints for one finding, joined by newlines:
    a warning's first line starts `warning:`. Used here and by the server's workflow
    upload, which sends them to the CLI."""
    where = finding.path
    if where and finding.line:
        where = f"{where}:{finding.line}"
    label = "warning: " if finding.level == WARNING else ""
    lines = [f"{label}{finding.code}  {where}".rstrip()]
    for text, indent in ((finding.summary, "    "), (finding.mechanism, "      ")):
        lines += [
            indent + line for line in textwrap.wrap(text, WRAP_WIDTH - len(indent))
        ]
    return "\n".join(lines)


def tally(findings):
    """The line that ends the findings: `2 error(s), 1 warning(s).`, or `clean.`."""
    counts = [
        f"{number} {level}(s)"
        for level in (ERROR, WARNING)
        if (number := count(findings, level))
    ]
    return f"{', '.join(counts)}." if counts else "clean."


def _print_text(findings):
    for finding in findings:
        print(finding_text(finding))
        print()
    print(tally(findings))


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m canyonos_core.validate",
        description="Check a workflow against the CanyonOS contract.",
    )
    parser.add_argument(
        "root",
        nargs="?",
        default=".",
        help="the workflow directory holding config/ (default: the cwd)",
    )
    parser.add_argument("--json", action="store_true", help="emit findings as JSON")
    parser.add_argument(
        "--toy",
        action="store_true",
        help="check as for a workflow group in toy mode, which installs a workflow's "
        "agents' packages together",
    )
    parser.add_argument(
        "--packages",
        action="store_true",
        help="also resolve each agent's packages with uv for Linux, from wheels "
        "alone; needs the network",
    )
    args = parser.parse_args(argv)

    try:
        findings = validate_root(args.root, toy=args.toy, packages=args.packages)
    except ManifestNotFound as error:
        print(str(error), file=sys.stderr)
        if args.json:
            print(
                json.dumps(
                    {
                        "root": os.path.abspath(args.root),
                        "errors": None,
                        "warnings": None,
                        "error": str(error),
                    }
                )
            )
        return UNCHECKED
    if args.json:
        print(json.dumps(payload(os.path.abspath(args.root), findings)))
    else:
        _print_text(findings)
    return 1 if count(findings, ERROR) else 0


if __name__ == "__main__":
    sys.exit(main())
