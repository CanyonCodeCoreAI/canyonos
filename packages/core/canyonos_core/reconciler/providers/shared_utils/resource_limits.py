# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Default CPU/memory/GPU bounds applied to every container the controller launches."""

DEFAULT_CPU = 1
DEFAULT_MEMORY_MB = 512
DEFAULT_GPU = 0


def resource_limit_args(resources=None):
    """`docker run` --cpus/--memory/--gpus flags for an agent's `resources:` (cores, MB,
    count)."""
    resources = resources or {}
    cpu = resources.get("cpu") or DEFAULT_CPU
    memory = resources.get("memory") or DEFAULT_MEMORY_MB
    gpu = resources.get("gpu") or DEFAULT_GPU
    args = ["--cpus", str(cpu), "--memory", f"{memory}m"]
    # Docker refuses even `--gpus 0` on a host without the NVIDIA runtime.
    if gpu:
        args.extend(["--gpus", str(gpu)])
    return args
