# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The core modules every agent image carries, copied flat into its root beside the
agent's own files. `stub_generator.py` copies them; `lazy_values.py`, itself one of
them, tells them from the workflow's code; `canyonos validate` refuses a workflow file
that one would replace. Also the Python an agent image runs by default, which
`stub_generator.py` builds on and `canyonos new-app` writes."""

# Each file's name in the image root, and its path under canyonos_core. The canyonos_
# prefix keeps a generic name off the app's own files.
FLAT_SOURCES = {
    "future.py": ("controller", "future.py"),
    "canyonos_context.py": ("controller", "canyonos_context.py"),
    "gateway_headers.py": ("controller", "gateway_headers.py"),
    "canyonos_governance.py": ("controller", "governance.py"),
    "canyonos_health.py": ("controller", "health.py"),
    "local_controller.py": ("controller", "local_controller.py"),
    "local_controller_frontend.py": ("controller", "local_controller_frontend.py"),
    "redis_client.py": ("controller", "utils", "redis_client.py"),
    "canyonos_internal_tls.py": ("controller", "utils", "internal_tls.py"),
    "canyonos_replica_identity.py": ("controller", "utils", "replica_identity.py"),
    "canyonos_replica_output.py": ("controller", "utils", "replica_output.py"),
    "canyonos_request_end.py": ("controller", "utils", "request_end.py"),
    "grpc_options.py": ("controller", "utils", "grpc_options.py"),
    "log_entry.py": ("controller", "utils", "log_entry.py"),
    "gpu_metrics.py": ("controller", "utils", "gpu_metrics.py"),
    "log_handler.py": ("controller", "utils", "log_handler.py"),
    "human_input.py": ("controller", "utils", "human_input.py"),
    "canyonos_lazy.py": ("controller", "lazy_values.py"),
    "worker_controller.py": ("controller", "utils", "worker_controller.py"),
}

FLAT_FILES = frozenset(FLAT_SOURCES)
# The flat files a replica runs: the output wrapper, which runs the Local Controller.
REPLICA_COMMAND = ("canyonos_replica_output.py", "local_controller.py")

# The Python agents run on when their workflow has no .python-version, one of
# stub_generator.IMAGE_PYTHON_VERSIONS, and what `canyonos new-app` writes in one: the
# newest most packages publish wheels for, since a package with none fails the build
# for want of a compiler.
DEFAULT_IMAGE_PYTHON_VERSION = "3.13"
