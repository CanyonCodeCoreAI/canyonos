# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`https: true` in `workflow_group.yaml`, around real deploys of the bundled Hello
World. A CI runner has no public IP, so a deploy there keeps HTTPS off; the setting is
still checked before the API is touched, and a workflow group that asks for HTTPS
needs an API key. The command a provisioned machine runs at each boot leaves a machine
without HTTPS alone.

The HTTPS stack itself runs against Pebble, Let's Encrypt's test ACME server, on a
Docker network: the API's compose files with the HTTPS overlay, the machine's public
IP being the HTTPS container's address there, so Pebble checks it over TLS-ALPN on
443 for real. That case needs to reach container addresses from this machine, which
only a Linux Docker engine allows."""

from __future__ import annotations

import contextlib
import importlib.resources
import json
import os
import re
import secrets
import shlex
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml

from canyonos.aws_provision import user_data

from .harness import (
    API_CONTAINER,
    API_IMAGE,
    CORE_IMAGE,
    DOCKER,
    STARTER,
    CliCase,
    deploy_starter,
    docker,
    needs_a_runtime,
    run_ok,
    runtime_environment,
    workflow_group_id,
    workflow_group_record,
)

DEPLOY_TIMEOUT = 600
HTTPS_CONTAINER = "canyonos-https"
STACK_PROJECT = "canyonos-stack"
PEBBLE_IMAGE = "ghcr.io/letsencrypt/pebble:2.10.3"
ACME_NETWORK = "canyonos-e2e-acme"
ACME_SUBNET = "10.231.7.0/24"
PEBBLE_IP = "10.231.7.2"
# The machine's public IP as Pebble sees it: the HTTPS container's address.
PUBLIC_HOST = "10.231.7.10"
# Pebble's own HTTPS (its directory) is signed by this test CA, in its image.
PEBBLE_MINICA = "/test/certs/pebble.minica.pem"


def _said(result: subprocess.CompletedProcess[str]) -> str:
    return " ".join((result.stdout + result.stderr).split())


def _set_https(config: Path, value: object) -> None:
    settings = yaml.safe_load(config.read_text(encoding="utf-8")) or {}
    settings["https"] = value
    config.write_text(yaml.safe_dump(settings, sort_keys=False), encoding="utf-8")


def _api_container_id() -> str:
    return docker("inspect", "--format", "{{.Id}}", API_CONTAINER)


def _stack_containers(*flags: str) -> list[str]:
    """The stack's running containers; with "-a", stopped ones too, which earlier
    cases leave behind."""
    return docker(
        "ps",
        *flags,
        "--filter",
        f"label=com.docker.compose.project={STACK_PROJECT}",
        "--format",
        "{{.Names}}",
    ).split()


def _stack_env(case: CliCase) -> list[str]:
    return (case.home / ".canyonos" / "stack" / ".env").read_text().splitlines()


def _api_port(case: CliCase) -> int:
    ports = json.loads((case.home / ".canyonos" / "stack" / "ports.json").read_text())
    return ports["api"]


@needs_a_runtime
def test_https_without_a_public_ip_keeps_the_api_on_http(deployed_workflow):
    """On a machine with no public IP, as a CI runner, `https: true` deploys as
    before: the API publishes its port on every interface, nothing listens on 443, and
    the stack's `.env` does not turn HTTPS on."""
    case, folder = deployed_workflow
    _set_https(folder / "workflow_group.yaml", True)

    deploy_starter(case, folder, f"--api-key={secrets.token_urlsafe(24)}")

    bindings = json.loads(
        docker("inspect", "--format", "{{json .NetworkSettings.Ports}}", API_CONTAINER)
    )
    published = [binding["HostIp"] for binding in bindings["8080/tcp"] or []]
    assert published and all(ip in ("0.0.0.0", "::", "") for ip in published), bindings
    assert "443/tcp" not in bindings, bindings
    assert HTTPS_CONTAINER not in _stack_containers("-a")
    assert "CANYONOS_HTTPS=1" not in _stack_env(case)


@needs_a_runtime
def test_an_https_that_is_no_boolean_stops_the_deploy_before_the_api(deployed_workflow):
    """`https` must be true or false, as the Global Controller reads it; anything else
    fails the deploy before the running API is touched."""
    case, folder = deployed_workflow
    key = secrets.token_urlsafe(24)
    deploy_starter(case, folder, f"--api-key={key}")
    api = _api_container_id()

    for value in ("", "no"):
        _set_https(workflow_group_record(case, folder) / "workflow_group.yaml", value)
        refused = case.run_cli(
            ["deploy", STARTER, "--serve", "false"],
            timeout=DEPLOY_TIMEOUT,
            env=runtime_environment(),
            cwd=folder,
        )

        said = f"https: {value!r}: {_said(refused)}"
        assert refused.returncode == 1, said
        assert _api_container_id() == api, f"the deploy replaced the API: {said}"
        assert "`https`" in said and "true or false" in said, said
        assert "Traceback" not in said, said


@needs_a_runtime
@pytest.mark.parametrize("no_key", [(), ("--no-api-key",)], ids=["none", "removed"])
def test_https_refuses_a_workflow_group_without_an_api_key(
    deployed_workflow, no_key: tuple[str, ...]
):
    """Over HTTPS anyone on the internet reaches the workflow calls, so a workflow group
    with `https: true` and no API key is refused before anything starts."""
    case, folder = deployed_workflow
    _set_https(folder / "workflow_group.yaml", True)

    refused = case.run_cli(
        ["deploy", STARTER, "--serve", "false", *no_key],
        timeout=DEPLOY_TIMEOUT,
        env=runtime_environment(),
        cwd=folder,
    )

    said = _said(refused)
    assert refused.returncode == 1, said
    assert "https: true" in said and "--api-key" in said, said
    assert "Traceback" not in said, said
    assert not _stack_containers(), "the refused deploy started the API"


def _boot_command() -> list[str]:
    """What a provisioned machine's boot unit runs, from `canyonos provision`'s
    boot script."""
    [command] = re.findall(
        r"^ExecStart=/bin/bash -lc '(.*)'$", user_data("1.0.0"), re.M
    )
    return shlex.split(command)


@needs_a_runtime
def test_the_boot_command_leaves_a_machine_without_https_alone(deployed_workflow):
    """At each boot a provisioned machine runs one command, there so a new public IP
    reaches an API that serves HTTPS. On a machine with nothing deployed it starts
    nothing; after a deploy without HTTPS it keeps the API as it is."""
    case, folder = deployed_workflow
    program, *args = _boot_command()
    assert program == "canyonos", program

    run_ok(case, args, timeout=DEPLOY_TIMEOUT, env=runtime_environment())
    assert not _stack_containers(), "the boot command started the stack"

    deploy_starter(case, folder, f"--api-key={secrets.token_urlsafe(24)}")
    api = _api_container_id()
    run_ok(case, args, timeout=DEPLOY_TIMEOUT, env=runtime_environment())
    assert _api_container_id() == api, "the boot command replaced the API"
    assert "canyonos-dashboard" not in _stack_containers()


# The HTTPS stack against Pebble.


def _package_file(name: str) -> Path:
    return Path(str(importlib.resources.files("canyonos").joinpath(name)))


def _pebble_config(folder: Path) -> Path:
    """Pebble's own config, but checking TLS-ALPN on 443, where Let's Encrypt does."""
    config = folder / "pebble-config.json"
    config.write_text(
        json.dumps(
            {
                "pebble": {
                    "listenAddress": "0.0.0.0:14000",
                    "managementListenAddress": "0.0.0.0:15000",
                    "certificate": "test/certs/localhost/cert.pem",
                    "privateKey": "test/certs/localhost/key.pem",
                    "httpPort": 80,
                    "tlsPort": 443,
                    "ocspResponderURL": "",
                    "externalAccountBindingRequired": False,
                    "retryAfter": {"authz": 1, "order": 1},
                    "keyAlgorithm": "ecdsa",
                    "profiles": {
                        "default": {"description": "", "validityPeriod": 7776000},
                        "shortlived": {"description": "", "validityPeriod": 518400},
                    },
                }
            }
        )
    )
    config.chmod(0o644)
    return config


def _acme_overlay(folder: Path, minica: Path) -> Path:
    """What only this case adds to the HTTPS overlay: the HTTPS container on Pebble's
    network at the public IP, asking Pebble instead of Let's Encrypt and trusting
    Pebble's test CA for it."""
    overlay = folder / "acme.compose.yml"
    gateway = docker(
        "network", "inspect", "bridge", "-f", "{{(index .IPAM.Config 0).Gateway}}"
    )
    overlay.write_text(
        yaml.safe_dump(
            {
                "services": {
                    "https": {
                        "networks": {
                            "default": {},
                            "acme": {"ipv4_address": PUBLIC_HOST},
                        },
                        "environment": {
                            "CANYONOS_ACME_CA": "https://pebble:14000/dir",
                            "SSL_CERT_FILE": "/pebble-minica.pem",
                        },
                        "volumes": [f"{minica}:/pebble-minica.pem:ro"],
                        "ports": [f"{gateway}:443:443"],
                    }
                },
                "networks": {"acme": {"external": True, "name": ACME_NETWORK}},
            }
        ).replace("ports:", "ports: !override")
    )
    return overlay


def _compose(case: CliCase, overlay: Path, *args: str) -> None:
    """`docker compose` on the CLI's own stack with its `.env`, the HTTPS overlay and
    `overlay`, serving HTTPS at PUBLIC_HOST."""
    env_file = case.home / ".canyonos" / "stack" / ".env"
    https_dir = case.home / ".canyonos" / "https"
    https_dir.mkdir(exist_ok=True)
    done = subprocess.run(
        [
            "docker",
            "compose",
            "-p",
            "canyonos-stack",
            "--env-file",
            str(env_file),
            "-f",
            str(_package_file("stack.compose.yml")),
            "-f",
            str(_package_file("https.compose.yml")),
            "-f",
            str(overlay),
            *args,
        ],
        capture_output=True,
        text=True,
        timeout=300,
        env={
            **os.environ,
            **DOCKER,
            "CANYONOS_HTTPS": "1",
            "CANYONOS_HTTPS_DIR": str(https_dir),
            "CANYONOS_HTTPS_USER": f"{os.getuid()}:{os.getgid()}",
            "CANYONOS_PUBLIC_HOST": PUBLIC_HOST,
        },
    )
    assert done.returncode == 0, done.stdout + done.stderr + _port_443_holders()


def _port_443_holders() -> str:
    """The sockets on port 443 and each container's published ports, for a failed up."""
    shown = ""
    for command in (
        ["sudo", "-n", "ss", "-tanp", "sport = :443"],
        ["docker", "ps", "-a", "--format", "{{.Names}} {{.Ports}}"],
    ):
        done = subprocess.run(
            command, capture_output=True, text=True, env={**os.environ, **DOCKER}
        )
        shown += f"\n$ {shlex.join(command)}\n{done.stdout}{done.stderr}"
    return shown


def _pebble_root() -> str:
    """The root Pebble signs certificates with, made when it started."""
    context = ssl.create_default_context(cafile=None)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with urllib.request.urlopen(
        f"https://{PEBBLE_IP}:15000/roots/0", context=context, timeout=10
    ) as reply:
        return reply.read().decode()


def _https_context(root: str) -> ssl.SSLContext:
    context = ssl.create_default_context(cadata=root)
    context.check_hostname = True
    return context


def _served_certificate(context: ssl.SSLContext) -> bytes:
    """The certificate PUBLIC_HOST serves on 443, checked against Pebble's root for
    that IP."""
    with socket.create_connection((PUBLIC_HOST, 443), timeout=10) as raw:
        with context.wrap_socket(raw, server_hostname=PUBLIC_HOST) as tls:
            return tls.getpeercert(binary_form=True)


def _wait_for_certificate(context: ssl.SSLContext, timeout: float = 120) -> bytes:
    deadline = time.monotonic() + timeout
    while True:
        try:
            return _served_certificate(context)
        except (OSError, ssl.SSLError):
            if time.monotonic() > deadline:
                raise
            time.sleep(1)


def _request(
    url: str,
    method: str,
    *,
    key: str | None = None,
    body: dict | None = None,
    context: ssl.SSLContext | None = None,
) -> tuple[int, str]:
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = json.dumps(body or {}).encode() if method == "POST" else None
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30, context=context) as reply:
            return reply.status, reply.read().decode()
    except urllib.error.HTTPError as refused:
        return refused.code, refused.read().decode()


def _host_port_open(port: int) -> bool:
    """Whether another container reaches `port` on this machine, through the host
    gateway, as a workflow group's containers reach the host."""
    probe = (
        "const s=require('net').connect("
        f"{port},'host.docker.internal');"
        "s.on('connect',()=>process.exit(0));"
        "s.on('error',()=>process.exit(1));"
        "setTimeout(()=>process.exit(2),5000);"
    )
    image = docker("inspect", "--format", "{{.Config.Image}}", API_CONTAINER)
    done = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--add-host",
            "host.docker.internal:host-gateway",
            "--entrypoint",
            "bun",
            image,
            "-e",
            probe,
        ],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, **DOCKER},
    )
    return done.returncode == 0


@contextlib.contextmanager
def _images_kept_through_clean_all():
    """`clean --all` removes the CanyonOS images by name and tag, the core and API
    images the later cases deploy with included: keep each under another name, which
    the clean leaves, and name it back after."""
    kept = {
        image: f"canyonos-e2e-kept/{image}"
        for image in (CORE_IMAGE, API_IMAGE)
        if image
    }
    for image, copy in kept.items():
        docker("tag", image, copy)
    try:
        yield
    finally:
        for image, copy in kept.items():
            docker("tag", copy, image)
            docker("image", "rm", copy)


@pytest.fixture
def acme_network(tmp_path: Path):
    """Pebble on a network of its own, checking TLS-ALPN on 443, with its test CA
    copied out for Caddy to trust its directory with; removed after the case."""
    remove = {**os.environ, **DOCKER}
    subprocess.run(
        ["docker", "rm", "--force", "canyonos-e2e-pebble"],
        capture_output=True,
        env=remove,
    )
    docker("network", "create", "--subnet", ACME_SUBNET, ACME_NETWORK)
    try:
        docker(
            "run",
            "--detach",
            "--name",
            "canyonos-e2e-pebble",
            "--network",
            ACME_NETWORK,
            "--network-alias",
            "pebble",
            "--ip",
            PEBBLE_IP,
            "--env",
            "PEBBLE_VA_NOSLEEP=1",
            "--volume",
            f"{_pebble_config(tmp_path)}:/pebble-config.json:ro",
            PEBBLE_IMAGE,
            "-config",
            "/pebble-config.json",
        )
        minica = tmp_path / "pebble-minica.pem"
        docker("cp", f"canyonos-e2e-pebble:{PEBBLE_MINICA}", str(minica))
        minica.chmod(0o644)
        yield minica
    finally:
        for command in (
            ["docker", "logs", "canyonos-e2e-pebble"],
            ["docker", "logs", HTTPS_CONTAINER],
        ):
            logged = subprocess.run(command, capture_output=True, text=True, env=remove)
            print(f"$ {' '.join(command)}\n{logged.stdout}{logged.stderr}")
        for command in (
            ["docker", "rm", "--force", "canyonos-e2e-pebble", HTTPS_CONTAINER],
            ["docker", "network", "rm", ACME_NETWORK],
        ):
            subprocess.run(command, capture_output=True, env=remove)


@needs_a_runtime
@pytest.mark.skipif(
    sys.platform != "linux", reason="reaches container addresses, as only Linux allows"
)
def test_https_against_pebble(deployed_workflow, acme_network: Path):
    """The HTTPS stack gets a certificate for the public IP from Pebble over TLS-ALPN,
    then lets through every workflow call route, with the workflow group's key still
    checked, and nothing else; the API's own port answers this machine only. A restart
    keeps the certificate, the API keeps serving while Caddy is down, and `canyonos
    clean --all` removes what Caddy wrote."""
    case, folder = deployed_workflow
    key = secrets.token_urlsafe(24)
    endpoint, output = deploy_starter(case, folder, f"--api-key={key}")
    group = workflow_group_id(case, folder)
    workflow = endpoint.rsplit("/", 1)[1]
    [arguments] = re.findall(r"-d '(\{[^']*\})'", output)[:1]
    overlay = _acme_overlay(case.root, acme_network)

    _compose(case, overlay, "up", "--detach", "--wait", "api", "https")

    root = _pebble_root()
    context = _https_context(root)
    certificate = _wait_for_certificate(context)
    public = f"https://{PUBLIC_HOST}"
    local = f"http://127.0.0.1:{_api_port(case)}"

    status, body = _request(f"{public}/{workflow}", "POST", context=context)
    assert status == 401, body
    status, body = _request(
        f"{public}/{workflow}",
        "POST",
        key=key,
        body=json.loads(arguments),
        context=context,
    )
    assert status == 202, body
    request_id = json.loads(body)["request_id"]

    # Every route the Caddyfile lets through, as packages/api's runtime.routes.ts
    # serves them: the API answers each over HTTPS as it does on its own port.
    under_workflow = f"/v1/workflow-groups/{group}/workflows/{workflow}"
    allowed = [
        ("POST", f"/{workflow}"),
        ("POST", f"/{workflow}?agent=HelloAgent"),
        ("GET", f"/status/{request_id}"),
        ("GET", f"{under_workflow}/questions"),
        ("POST", f"{under_workflow}/requests/{request_id}/answers"),
        ("POST", f"{under_workflow}/webhooks/slack"),
    ]
    for method, path in allowed:
        over_https = _request(public + path, method, key=key, context=context)
        direct = _request(local + path, method, key=key)
        assert over_https[1], f"{method} {path} stopped at Caddy: {over_https}"
        assert over_https[0] == direct[0], (method, path, over_https, direct)
    forbidden = [
        ("GET", "/v1/readyz"),
        ("GET", "/v1/workflow-groups"),
        ("POST", "/v1/workflow-groups"),
        ("GET", f"/{workflow}"),
        ("GET", f"/v1/workflow-groups/{group}"),
        ("GET", f"{under_workflow}/requests"),
        ("GET", f"{under_workflow}/requests/{request_id}"),
        ("GET", f"/status/{request_id}/more"),
        ("POST", f"{under_workflow}/questions"),
    ]
    for method, path in forbidden:
        assert _request(public + path, method, key=key, context=context) == (404, ""), (
            method,
            path,
        )
        assert _request(local + path, method, key=key) != (404, ""), (method, path)

    assert _host_port_open(443), "another container does not reach 443 at all"
    assert not _host_port_open(_api_port(case)), "another container reaches the API"

    docker("restart", HTTPS_CONTAINER)
    assert _wait_for_certificate(context) == certificate, "a restart got a new one"

    api = _api_container_id()
    docker("exec", HTTPS_CONTAINER, "kill", "-TERM", "1")
    assert _request(f"{local}/v1/readyz", "GET")[0] == 200
    assert _wait_for_certificate(context) == certificate
    assert _api_container_id() == api, "Caddy's exit restarted the API"
    restarts = docker("inspect", "--format", "{{.RestartCount}}", HTTPS_CONTAINER)
    assert int(restarts) >= 1, "Caddy did not come back on its own"

    with _images_kept_through_clean_all():
        run_ok(
            case,
            ["clean", "--all", "--yes"],
            timeout=DEPLOY_TIMEOUT,
            env=runtime_environment(),
        )
    assert not (case.home / ".canyonos").exists()
