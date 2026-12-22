# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
Hand an agent's workflow `.env` to its containers.

Containers on this machine read it directly, remote ones get a short-lived 0600
copy, and either way it reaches Docker as `--env-file`.
"""

import logging
import os
import tempfile
from contextlib import contextmanager

logger = logging.getLogger(__name__)


@contextmanager
def env_file_args(controller, env_file_path, host, user, is_local):
    """Yield the `docker run` flags handing `env_file_path` to a container. A remote
    host gets a 0600 copy, deleted when the `with` body ends, by when the container
    holds the values: keep that body tight around `docker run`."""
    if not env_file_path:
        yield []
        return

    if is_local:
        yield ["--env-file", env_file_path]
        return

    remote_path = controller._push_file(env_file_path, host, user=user)
    try:
        yield ["--env-file", remote_path]
    finally:
        _remove_remote_copy(controller, remote_path, host, user)


@contextmanager
def values_env_file_args(values, remote=None, prefix="canyonos-"):
    """Yield `docker run` flags giving a container `values`, {name: value}, in a private
    env file deleted when the `with` body ends: keep it tight around `docker run`. With
    `remote` as `(controller, host, ssh user)`, the file is copied there."""
    descriptor, path = tempfile.mkstemp(prefix=prefix, suffix=".env")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            for name, value in values.items():
                output.write(f"{name}={value}\n")
        controller, host, user = remote or (None, None, None)
        with env_file_args(controller, path, host, user, remote is None) as args:
            yield args
    finally:
        os.remove(path)


def _remove_remote_copy(controller, remote_path, host, user):
    """Delete a remote copy. Best effort -- never masks the caller's error."""
    try:
        remote_dir = os.path.dirname(remote_path)
        result = controller._run_cmd(["rm", "-rf", remote_dir], host, user=user)
        if getattr(result, "returncode", 0) != 0:
            logger.warning("Failed to delete env file copy %s on %s", remote_path, host)
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "Failed to delete env file copy %s on %s: %s", remote_path, host, e
        )
