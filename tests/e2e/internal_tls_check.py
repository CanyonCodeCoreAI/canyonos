# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A Kubernetes project's internal traffic checked for mutual TLS from one of its own pods:
its Redis and a replica's gRPC each refuse a plaintext client, a TLS client without a
certificate and one whose certificate another CA signed, and take the project's
certificate. It reads Redis's address, the pod's Redis login and its certificate from
the pod's env. Inside the project, since a port-forward ends at the first connection the pod
resets. scripts/kind/e2e.sh runs it in the Global Controller's pod:

    kubectl exec -i <pod> -- python - --grpc-target <replica host>:<port> \\
        < tests/e2e/internal_tls_check.py
"""

from __future__ import annotations

import argparse
import base64
import datetime
import os
import sys
import tempfile
from pathlib import Path

import grpc
import redis
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

TIMEOUT_SECONDS = 5


def _foreign_certificate(folder: Path) -> tuple[Path, Path]:
    """A client certificate and key another CA signed, as files in `folder`."""
    now = datetime.datetime.now(datetime.timezone.utc)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "another CA")])
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (
        x509.CertificateBuilder()
        .subject_name(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "canyonos-client")])
        )
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(hours=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(ca_key, hashes.SHA256())
    )
    cert_path, key_path = folder / "foreign.crt", folder / "foreign.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


def _own_certificate(folder: Path) -> tuple[Path, Path, Path]:
    """The pod's CA certificate, certificate and key, from its env, as files in `folder`."""
    paths = []
    for env, name in (
        ("CANYONOS_TLS_CA_CERT", "ca.crt"),
        ("CANYONOS_TLS_CERT", "tls.crt"),
        ("CANYONOS_TLS_KEY", "tls.key"),
    ):
        path = folder / name
        path.write_bytes(base64.b64decode(os.environ[env]))
        paths.append(path)
    ca, cert, key = paths
    return ca, cert, key


def _redis_answers(**tls) -> bool:
    client = redis.Redis(
        host=os.environ["CANYONOS_REDIS_HOST"],
        port=int(os.environ["CANYONOS_REDIS_PORT"]),
        username=os.environ.get("CANYONOS_REDIS_USERNAME") or None,
        password=os.environ["CANYONOS_REDIS_PASSWORD"],
        socket_timeout=TIMEOUT_SECONDS,
        socket_connect_timeout=TIMEOUT_SECONDS,
        **tls,
    )
    try:
        return client.ping() is True
    except (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError):
        return False
    finally:
        client.close()


def _grpc_answers(target: str, credentials: grpc.ChannelCredentials | None) -> bool:
    channel = (
        grpc.secure_channel(target, credentials)
        if credentials
        else grpc.insecure_channel(target)
    )
    try:
        grpc.channel_ready_future(channel).result(timeout=TIMEOUT_SECONDS)
        return True
    except grpc.FutureTimeoutError:
        return False
    finally:
        channel.close()


def problems(grpc_target: str) -> list[str]:
    found = []
    with tempfile.TemporaryDirectory() as scratch:
        ca, cert, key = _own_certificate(Path(scratch))
        foreign_cert, foreign_key = _foreign_certificate(Path(scratch))
        trusted = {"ssl": True, "ssl_ca_certs": str(ca)}
        redis_cases = {
            "a plaintext client": ({}, False),
            "a TLS client with no certificate": (trusted, False),
            "a certificate another CA signed": (
                {
                    **trusted,
                    "ssl_certfile": str(foreign_cert),
                    "ssl_keyfile": str(foreign_key),
                },
                False,
            ),
            "the project's certificate": (
                {**trusted, "ssl_certfile": str(cert), "ssl_keyfile": str(key)},
                True,
            ),
        }
        for case, (tls, wanted) in redis_cases.items():
            if _redis_answers(**tls) != wanted:
                found.append(f"Redis {'refused' if wanted else 'answered'} {case}")
        root = ca.read_bytes()
        grpc_cases = {
            "a plaintext client": (None, False),
            "a TLS client with no certificate": (
                grpc.ssl_channel_credentials(root),
                False,
            ),
            "a certificate another CA signed": (
                grpc.ssl_channel_credentials(
                    root, foreign_key.read_bytes(), foreign_cert.read_bytes()
                ),
                False,
            ),
            "the project's certificate": (
                grpc.ssl_channel_credentials(root, key.read_bytes(), cert.read_bytes()),
                True,
            ),
        }
        for case, (credentials, wanted) in grpc_cases.items():
            if _grpc_answers(grpc_target, credentials) != wanted:
                found.append(
                    f"a replica's gRPC {'refused' if wanted else 'answered'} {case}"
                )
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--grpc-target", required=True, help="a replica's host:port")
    found = problems(parser.parse_args().grpc_target)
    for line in found:
        print(line)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
