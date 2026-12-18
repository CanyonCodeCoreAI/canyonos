# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""CanyonOS model access through the LLM gateway: an OpenAI SDK call to the host of
CANYONOS_MODEL_URL is caught by the proxy, recorded and priced, and carries the
workflow attribution headers, which no other host gets; without the variable, the call
passes by as before. The checkout's gateway runs in a container of the agent base
image, beside a Redis, and model_access_check.py makes the calls from inside it."""

import datetime
import uuid
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from canyonos_core.stub_generator import agent_base_image

from ..harness import REPO_ROOT, docker

MODEL_HOST = "models.canyonos.test"
CHECK = Path(__file__).parent.parent / "model_access_check.py"
CORE = REPO_ROOT / "packages" / "core" / "canyonos_core"
SHARED = REPO_ROOT / "packages" / "core" / "shared" / "canyonos_shared"
# The checkout's gateway where an agent image has it: the package, the flat modules it
# falls back to, and canyonos_shared, which they import.
GATEWAY_FILES = {
    SHARED: "/gateway/canyonos_shared",
    CORE / "__init__.py": "/gateway/canyonos_core/__init__.py",
    CORE / "llm_gateway": "/gateway/canyonos_core/llm_gateway",
    CORE / "controller" / "governance.py": "/gateway/canyonos_governance.py",
    CORE / "controller" / "utils" / "redis_client.py": "/gateway/redis_client.py",
    CORE
    / "controller"
    / "utils"
    / "internal_tls.py": "/gateway/canyonos_internal_tls.py",
}
REDIS_IMAGE = "redis:7-alpine"
CLIENT_PACKAGES = ["openai==3.65.0", "redis==8.1.0"]


def _write_certificates(directory: Path) -> None:
    """A certificate authority and, signed by it, the stand-in passthrough's
    certificate for MODEL_HOST, as PEM files in `directory`."""
    now = datetime.datetime.now(datetime.timezone.utc)
    valid = (now - datetime.timedelta(minutes=5), now + datetime.timedelta(days=1))
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "model access check")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(valid[0])
        .not_valid_after(valid[1])
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_cert_sign=True,
                crl_sign=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    key = ec.generate_private_key(ec.SECP256R1())
    certificate = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, MODEL_HOST)]))
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(valid[0])
        .not_valid_after(valid[1])
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(MODEL_HOST)]), critical=False
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    (directory / "ca.pem").write_bytes(ca.public_bytes(pem))
    (directory / "model.pem").write_bytes(certificate.public_bytes(pem))
    (directory / "model-key.pem").write_bytes(
        key.private_bytes(
            pem,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )


def test_model_access_calls_are_caught_and_attributed(recorder, tmp_path):
    certs = tmp_path / "certs"
    certs.mkdir()
    _write_certificates(certs)
    name = f"canyonos-model-access-{uuid.uuid4().hex[:8]}"
    redis = f"{name}-redis"
    docker(recorder, ["network", "create", name])
    try:
        docker(
            recorder,
            ["run", "-d", "--rm", "--name", redis, "--network", name, REDIS_IMAGE],
        )
        check = docker(
            recorder,
            [
                "run",
                "--rm",
                "--network",
                name,
                "--add-host",
                f"{MODEL_HOST}:127.0.0.1",
                "-e",
                f"MODEL_HOST={MODEL_HOST}",
                "-e",
                f"REDIS_HOST={redis}",
                *(
                    argument
                    for source, target in {
                        **GATEWAY_FILES,
                        CHECK: "/check/model_access_check.py",
                        certs: "/check/certs",
                    }.items()
                    for argument in ("-v", f"{source}:{target}:ro")
                ),
                agent_base_image(str(tmp_path)),
                "sh",
                "-c",
                "pip install --quiet --root-user-action=ignore "
                f"{' '.join(CLIENT_PACKAGES)} && python /check/model_access_check.py",
            ],
            timeout=600,
        )
        print(check.stdout)
    finally:
        docker(recorder, ["rm", "-f", redis], check=False)
        docker(recorder, ["network", "rm", name], check=False)
