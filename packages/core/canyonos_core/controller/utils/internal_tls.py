# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""This container's certificate for the workflow group's internal traffic, from the
Global Controller on Docker or the operator on Kubernetes. With it, Redis and controller
gRPC use mutual TLS; without it (a project on an external Redis), both stay plaintext."""

import base64
import os
import tempfile
import threading

from canyonos_shared.internal_tls import CA_CERT_ENV, CERT_ENV, KEY_ENV

CREDENTIAL_ENVS = (CA_CERT_ENV, CERT_ENV, KEY_ENV)

# `export_files` sets these for `connection_options` and the agent's own Redis clients.
REDIS_TLS_ENV = "CANYONOS_REDIS_TLS"
REDIS_CA_FILE_ENV = "CANYONOS_REDIS_CA_FILE"
REDIS_CERT_FILE_ENV = "CANYONOS_REDIS_CERT_FILE"
REDIS_KEY_FILE_ENV = "CANYONOS_REDIS_KEY_FILE"
_FILES = (
    (CA_CERT_ENV, "ca.crt", REDIS_CA_FILE_ENV),
    (CERT_ENV, "tls.crt", REDIS_CERT_FILE_ENV),
    (KEY_ENV, "tls.key", REDIS_KEY_FILE_ENV),
)

_export_lock = threading.Lock()


def enabled(environ=None):
    """True when this container was given its certificate, so internal traffic is TLS."""
    env = os.environ if environ is None else environ
    return all(env.get(name) for name in CREDENTIAL_ENVS)


def credentials(environ=None):
    """The CA certificate, this container's certificate and its key, as PEM bytes."""
    env = os.environ if environ is None else environ
    ca, cert, key = (base64.b64decode(env[name]) for name in CREDENTIAL_ENVS)
    return ca, cert, key


def export_files():
    """Once per container, write the CA certificate, this container's certificate and
    key to a folder only this user reads, and point the CANYONOS_REDIS_* TLS variables
    at them, for this process and every process it starts."""
    if not enabled():
        return
    with _export_lock:
        if all(
            os.path.isfile(os.environ.get(file_env, "")) for _, _, file_env in _FILES
        ):
            return
        folder = tempfile.mkdtemp(prefix="canyonos-tls-")
        for (_, file_name, file_env), pem in zip(_FILES, credentials()):
            path = os.path.join(folder, file_name)
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as output:
                output.write(pem)
            os.environ[file_env] = path
        os.environ[REDIS_TLS_ENV] = "true"
