# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Fail when a core module imports something that isn't there where it runs. Run by
`bun run check`."""

import ast
import sys
from pathlib import Path

CORE = Path("packages/core/canyonos_core")
AGENT_IMAGE = Path("packages/core/shared/canyonos_shared/agent_image.py")
# Each may import only the standard library and these modules.
STDLIB_ONLY = {
    "controller/utils/internal_tls.py": ("canyonos_shared",),
    "controller/utils/replica_identity.py": (),
    "deploy_runner.py": ("canyonos_core.deploy_progress",),
}
FLAT_FILE = (
    "Agent images get this file without the rest of canyonos_core: import it in a "
    "`try` whose `except ImportError` imports the flat copy."
)
STDLIB = "It runs without the other packages, or before they load: import only the standard library."
RECONCILER = "Only the reconciler launches and removes replicas."
MACHINES = "Only the reconciler starts and removes machines."
KUBERNETES = "Kubernetes code stays in kubernetes/: only the modules that hand over to it import it."
KUBERNETES_IMPORTERS = {
    "cli.py",
    "controller/orchestrator.py",
    "schema/kubernetes_block.py",
}

failures = {}


def imports(path):
    """Each import in `path` as (line, module), with `from a import b` also as `a.b`."""
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom) and not node.level:
            yield node.lineno, node.module
            for alias in node.names:
                yield node.lineno, f"{node.module}.{alias.name}"


def guarded_lines(path):
    """The lines inside a `try` that falls back on ImportError, or under
    `if TYPE_CHECKING:`."""
    lines = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if (
            isinstance(node, ast.Try)
            and any(
                handler.type is not None and "ImportError" in ast.unparse(handler.type)
                for handler in node.handlers
            )
        ) or (isinstance(node, ast.If) and ast.unparse(node.test) == "TYPE_CHECKING"):
            for statement in node.body:
                lines.update(range(statement.lineno, statement.end_lineno + 1))
    return lines


def under(module, parent):
    return module == parent or module.startswith(f"{parent}.")


def flat_files():
    """The core files `stub_generator.py` copies alone into agent images."""
    for node in ast.parse(AGENT_IMAGE.read_text()).body:
        if (
            isinstance(node, ast.Assign)
            and ast.unparse(node.targets[0]) == "FLAT_SOURCES"
        ):
            return [
                CORE.joinpath(*parts) for parts in ast.literal_eval(node.value).values()
            ]
    raise SystemExit(f"FLAT_SOURCES not found in {AGENT_IMAGE}")


def fail(path, line, module, why):
    failures.setdefault(f"{path}:{line}", f"imports {module}. {why}")


for path in flat_files():
    guarded = guarded_lines(path)
    for line, module in imports(path):
        if (
            under(module, "canyonos_core")
            and not under(module, "canyonos_core.llm_gateway")
            and line not in guarded
        ):
            fail(path, line, module, FLAT_FILE)
for name, allowed in STDLIB_ONLY.items():
    for line, module in imports(CORE / name):
        if module.split(".")[0] not in sys.stdlib_module_names and not any(
            under(module, a) for a in allowed
        ):
            fail(CORE / name, line, module, STDLIB)
for path in CORE.rglob("*.py"):
    name = path.relative_to(CORE).as_posix()
    for line, module in imports(path):
        if not name.startswith("reconciler/") and under(
            module, "canyonos_core.reconciler.replica_provisioner"
        ):
            fail(path, line, module, RECONCILER)
        if name != "reconciler/reconciler.py" and under(
            module, "canyonos_core.reconciler.machine_provisioner"
        ):
            fail(path, line, module, MACHINES)
        if (
            not name.startswith("kubernetes/")
            and name not in KUBERNETES_IMPORTERS
            and under(module, "canyonos_core.kubernetes")
        ):
            fail(path, line, module, KUBERNETES)

for where, message in failures.items():
    print(f"{where}: {message}")
sys.exit(1 if failures else 0)
