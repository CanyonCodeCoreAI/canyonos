# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Decides how many agent calls one replica runs at once, lowering the limit when memory
or CPU runs short. Calls held back on a full CPU queue up, so `queue_length_total`
scaling adds replicas."""

import os

MAX_WORKERS = int(os.environ.get("CANYONOS_MAX_WORKERS", 512))


class WorkerLimit:
    """How many calls a replica runs at once: the configured maximum, lowered to how many
    fit in its memory and held while its CPU is full. Updated once per metrics tick."""

    def __init__(
        self,
        configured_max_workers: int,
        base_memory_bytes: int,
        memory_limit_bytes: int,
        has_swap: bool,
    ):
        self._configured_max_workers = configured_max_workers
        # Memory the replica uses once its agent is loaded, before any call runs.
        self._base_memory = base_memory_bytes
        # Set from the agent's resources memory; past it the kernel kills the replica.
        self._memory_limit = memory_limit_bytes
        self._has_swap = has_swap
        self._highest_memory = base_memory_bytes
        # 0 until a tick sees 4 or more calls running at a new memory high.
        self._memory_per_call = 0.0
        self._memory_cap = None
        self._ticks_held_back_with_room = 0
        self._cpu_full = False

    def update(
        self,
        running_calls: int,
        queued_calls: int,
        memory_used_bytes: int,
        cpu_used_percent: float,
    ) -> int:
        """Take one tick's running and queued calls, the memory in use now and the CPU use
        as a percent of the limit; return the new limit."""
        # Without swap a giant call restarts the replica, resetting the estimate.
        if self._has_swap:
            if memory_used_bytes < 0.5 * self._highest_memory:
                self._highest_memory = memory_used_bytes
            calls_held_back = (
                self._memory_cap is not None
                and queued_calls > 0
                and running_calls >= self._memory_cap - 1
            )
            held_back_with_room = (
                calls_held_back and memory_used_bytes < 0.5 * self._memory_limit
            )
            self._ticks_held_back_with_room = (
                self._ticks_held_back_with_room + 1 if held_back_with_room else 0
            )
            if self._ticks_held_back_with_room > 9:
                measured_per_call = (
                    1.1
                    * (memory_used_bytes - self._base_memory)
                    / max(running_calls, 1)
                )
                self._memory_per_call = max(
                    0.9 * self._memory_per_call, measured_per_call
                )

        # Only a new high says how big calls are; below it, memory may be what earlier calls left behind.
        if memory_used_bytes > self._highest_memory:
            self._highest_memory = memory_used_bytes
            if running_calls >= 4:
                # 1.1 leaves room for running calls that are still growing.
                measured_per_call = (
                    1.1 * (memory_used_bytes - self._base_memory) / running_calls
                )
                if measured_per_call > self._memory_per_call:
                    self._memory_per_call = measured_per_call
                else:
                    self._memory_per_call = (
                        0.8 * self._memory_per_call + 0.2 * measured_per_call
                    )
        max_workers = self._configured_max_workers
        if self._memory_per_call:
            self._memory_cap = max(
                1,
                int(
                    (0.85 * self._memory_limit - self._base_memory)
                    // self._memory_per_call
                ),
            )
            max_workers = min(max_workers, self._memory_cap)

        # A full CPU only spreads the same work over more calls, so new ones wait until it frees up.
        if cpu_used_percent >= 90:
            self._cpu_full = True
        elif cpu_used_percent < 70:
            self._cpu_full = False
        if self._cpu_full:
            max_workers = min(max_workers, max(running_calls, 1))
        return max_workers
