# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Helpers for connecting to Redis."""

import time


def _wait_for_redis(redis_client, host, port, timeout=30, interval=1):
    """Wait until Redis accepts commands, surfacing network issues clearly."""
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            redis_client.set("__canyonos_redis_healthcheck__", "ok")
            return
        except Exception as exc:
            last_error = exc
            time.sleep(interval)

    raise TimeoutError(
        f"Timed out connecting to Redis at {host}:{port}. "
        "For EC2 machines, ensure the machine security group allows inbound "
        f"TCP {port} from the global controller host."
    ) from last_error
