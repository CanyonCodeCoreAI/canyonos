# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""GPU utilization reporting via nvidia-smi."""
# NVIDIA-smi is inaccurate, will need to change it in the future

import subprocess

_MIB_TO_BYTES = 1024 * 1024


def read_gpu_metrics():
    """Return (utilization_percent, memory_used_bytes, memory_free_bytes) for GPU 0.

    All zero if nvidia-smi is unavailable or errors.
    """
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=utilization.gpu,memory.used,memory.free",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if result.returncode != 0:
            return 0.0, 0, 0
        first_line = result.stdout.strip().splitlines()[0]
        util, mem_used_mib, mem_free_mib = (
            part.strip() for part in first_line.split(",")
        )
        return (
            float(util),
            int(float(mem_used_mib)) * _MIB_TO_BYTES,
            int(float(mem_free_mib)) * _MIB_TO_BYTES,
        )
    except (
        FileNotFoundError,
        subprocess.SubprocessError,
        ValueError,
        IndexError,
    ):
        return 0.0, 0, 0


def read_gpu_percent():
    """Return current GPU utilization percent; 0.0 if unavailable."""
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=utilization.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if result.returncode != 0:
            return 0.0
        first_line = result.stdout.strip().splitlines()[0]
        return float(first_line)
    except (
        FileNotFoundError,
        subprocess.SubprocessError,
        ValueError,
        IndexError,
    ):
        return 0.0
