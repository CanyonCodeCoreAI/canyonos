# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Commands on a machine whose extra certificate authority is named only by
`SSL_CERT_FILE` or `SSL_CERT_DIR`, as behind a proxy that intercepts TLS: a case's
command reaches an HTTPS server that authority signed."""

from __future__ import annotations

import json
import ssl
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from .harness import CliCase
from .platform_stub import DEFAULT_ACCOUNT
from .session_files import write_session


@dataclass(frozen=True)
class HttpsPlatform:
    """A platform on 127.0.0.1 whose certificate only `certificate` vouches for."""

    url: str
    certificate: Path


class _Account(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.dumps(DEFAULT_ACCOUNT).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


def _openssl(*args: str) -> str:
    return subprocess.run(
        ["openssl", *args], check=True, capture_output=True, text=True, timeout=30
    ).stdout.strip()


@pytest.fixture
def https_platform(tmp_path: Path) -> Iterator[HttpsPlatform]:
    folder = tmp_path / "authority"
    folder.mkdir()
    settings = folder / "openssl.cnf"
    settings.write_text(
        "[req]\n"
        "distinguished_name = name\n"
        "x509_extensions = extensions\n"
        "prompt = no\n"
        "[name]\n"
        "CN = CanyonOS E2E proxy\n"
        "[extensions]\n"
        "basicConstraints = critical, CA:TRUE\n"
        "keyUsage = critical, digitalSignature, keyCertSign\n"
        "subjectKeyIdentifier = hash\n"
        "subjectAltName = IP:127.0.0.1\n"
    )
    certificate, key = folder / "ca.pem", folder / "ca.key"
    _openssl(
        *("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2"),
        *("-config", str(settings), "-keyout", str(key), "-out", str(certificate)),
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Account)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield HttpsPlatform(f"https://127.0.0.1:{server.server_port}", certificate)
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def _assert_whoami_reaches(platform: HttpsPlatform, case: CliCase) -> None:
    write_session(case.home, platform.url)
    result = case.run_cli(["whoami", "--json"], timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["account"] == DEFAULT_ACCOUNT


def test_a_command_trusts_the_authority_in_ssl_cert_file(
    https_platform: HttpsPlatform,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
):
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setenv("SSL_CERT_FILE", str(https_platform.certificate))

    _assert_whoami_reaches(https_platform, request.getfixturevalue("cli_case"))


def test_a_command_trusts_the_authorities_in_ssl_cert_dir(
    https_platform: HttpsPlatform,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    tmp_path: Path,
):
    # OpenSSL finds an authority in a folder by the hash of its subject.
    authorities = tmp_path / "authorities"
    authorities.mkdir()
    certificate = https_platform.certificate
    subject_hash = _openssl("x509", "-noout", "-hash", "-in", str(certificate))
    (authorities / f"{subject_hash}.0").write_bytes(certificate.read_bytes())
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.setenv("SSL_CERT_DIR", str(authorities))

    _assert_whoami_reaches(https_platform, request.getfixturevalue("cli_case"))
