# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Port probing, Docker port-clash helpers and this machine's port claims, shared by
the CLI and CanyonOS core."""

from __future__ import annotations

import json
import os
import re
import socket
import time

# How Docker, Docker Desktop and Docker on Windows word a port that's already taken.
PORT_CONFLICT_MARKERS = (
    "port is already allocated",
    "address already in use",
    "ports are not available",
    "only one usage of each socket address",
)
# The host port in a Docker port-clash message, such as "Bind for 0.0.0.0:8080 failed".
_CLASHED_PORT = re.compile(r"(?:\d{1,3}(?:\.\d{1,3}){3}|\[[0-9a-fA-F:]*\]):(\d+)")

DEFAULT_MAX_PORT_ATTEMPTS = 500
# The lock every pick of a port on this machine is made under.
PORTS_LOCK_FILE = os.path.join("~", ".canyonos", "ports.lock")
# Ports handed out on this machine but maybe not bound yet, each with when it was claimed.
PORT_CLAIMS_FILE = os.path.join("~", ".canyonos", "port-claims.json")
PORT_CLAIM_SECONDS = 60


def next_port(port: int, skip: frozenset[int] = frozenset()) -> int:
    """The first port after `port` that is not in `skip`."""
    port += 1
    while port in skip:
        port += 1
    return port


def is_port_conflict(stderr: str | None) -> bool:
    """True if `docker run` stderr indicates the published host port was taken."""
    text = (stderr or "").lower()
    return any(marker in text for marker in PORT_CONFLICT_MARKERS)


def clashed_port(stderr: str | None) -> int | None:
    """The host port a `docker run` or `docker compose up` could not publish because
    something holds it, or None when it failed otherwise or its message names none."""
    if not is_port_conflict(stderr):
        return None
    match = _CLASHED_PORT.search(stderr or "")
    return int(match.group(1)) if match else None


def is_port_free(port: int, host: str = "0.0.0.0") -> bool:
    """True if `port` binds on `host`; blind to ports Docker publishes from another
    namespace. SO_REUSEADDR skips TIME_WAIT sockets (off on Windows: it passes live
    listeners there); on macOS it lets a wildcard bind pass a one-address listener."""
    probe_hosts = (host, "127.0.0.1") if host == "0.0.0.0" else (host,)
    return all(_can_bind(probe_host, port) for probe_host in probe_hosts)


def _can_bind(host: str, port: int) -> bool:
    """Bind a throwaway socket to `host:port` and report whether it worked."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        if os.name != "nt":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, port))  # lgtm[py/bind-socket-all-network-interfaces]
        except OSError:
            return False
    return True


def find_free_port(
    start: int,
    max_attempts: int = DEFAULT_MAX_PORT_ATTEMPTS,
    host: str = "0.0.0.0",
    skip: frozenset[int] = frozenset(),
) -> int:
    """First bindable port at or after `start` that is not in `skip` (ports kept for
    something not started yet), scanning up to `max_attempts`."""
    for port in range(start, min(start + max_attempts, 65536)):
        if port not in skip and is_port_free(port, host):
            return port
    raise RuntimeError(
        f"no free port found after {max_attempts} attempts starting at {start}"
    )


def claimed_ports() -> dict[int, float]:
    """The ports in PORT_CLAIMS_FILE claimed less than PORT_CLAIM_SECONDS ago, each with
    when."""
    try:
        with open(os.path.expanduser(PORT_CLAIMS_FILE), encoding="utf-8") as f:
            claims = json.load(f)
    except FileNotFoundError:
        return {}
    now = time.time()
    return {
        int(port): at for port, at in claims.items() if now - at < PORT_CLAIM_SECONDS
    }


def claim_ports(ports) -> None:
    """Add `ports` to PORT_CLAIMS_FILE, claimed now, and drop the claims that lapsed.
    Called under PORTS_LOCK_FILE's lock, in the hold that picked them."""
    path = os.path.expanduser(PORT_CLAIMS_FILE)
    claims = {**claimed_ports(), **dict.fromkeys(ports, time.time())}
    with open(f"{path}.tmp", "w", encoding="utf-8") as f:
        json.dump(claims, f)
    os.replace(f"{path}.tmp", path)
