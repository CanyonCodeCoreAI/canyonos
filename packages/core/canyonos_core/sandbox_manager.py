# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The sandbox manager `run_python` calls. `canyonos deploy` runs it in a container on
the workflow group's Docker network when `workflow_group.yaml` has a `sandbox:`
section. Each sandbox is a Docker container on the machine `sandbox.host` names,
driven over SSH with `sudo docker`, or on this machine's Docker without a host. See
SANDBOX_DESIGN.md.

    POST   /sandboxes           -> {"sandbox_id": "..."}
    POST   /sandboxes/<id>/run  {"source": "...", "timeout_s": 5}
                                -> {"stdout", "stderr", "exit_code", "timed_out"}
    DELETE /sandboxes/<id>      -> {}

Only containers on the workflow group's network reach it, so it takes no token."""

import json
import os
import re
import shlex
import signal
import subprocess
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Keep in sync with sandbox_client.py.
PORT = 8700
IMAGE = "python:3.12-slim"
MAX_TIMEOUT_S = 30
# A sandbox removes itself after this long, so one never destroyed can't outlive it.
MAX_LIFETIME_S = 3600
OUTPUT_LIMIT = 64 * 1024
# `timeout` exits 124 when it stopped the snippet, 137 when it had to kill it.
TIMED_OUT_CODES = (124, 137)
ROUTE = re.compile(r"/sandboxes(?:/([0-9a-f]{32})(/run)?)?")
# Docker commands that never return are given up on after this long; the first
# `docker run` on a machine also pulls IMAGE.
DOCKER_TIMEOUT_S = 300
SANDBOX_LABEL = "canyonos.sandbox"
# What `canyonos stop` removes a workflow group's containers by on this machine.
PROJECT_LABEL = "com.docker.compose.project"
SSH_KEY = "/run/canyonos-sandbox/ssh_key"

# Set by `canyonos deploy`: the workflow group's Docker group, and `user@host` of the
# machine sandboxes run on, unset for this machine's Docker.
GROUP = os.environ.get("CANYONOS_SANDBOX_GROUP", "canyonos")
HOST = os.environ.get("CANYONOS_SANDBOX_HOST")

# The sandboxes this process created; any of this workflow group's left from an
# earlier run are removed at start.
sandboxes = set()


def create() -> str:
    sandbox_id = uuid.uuid4().hex
    _docker(
        "run", "--detach", "--rm", "--name", _container(sandbox_id),
        "--label", f"{SANDBOX_LABEL}={GROUP}", "--label", f"{PROJECT_LABEL}={GROUP}",
        "--network", "none", "--memory", "256m", "--cpus", "1", "--pids-limit", "64",
        "--read-only", "--tmpfs", "/tmp:size=64m", "--workdir", "/tmp",
        "--env", "HOME=/tmp", "--user", "nobody", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        IMAGE, "sleep", str(MAX_LIFETIME_S),
    )  # fmt: skip
    sandboxes.add(sandbox_id)
    return sandbox_id


def run(sandbox_id: str, source: str, timeout_s: float) -> dict:
    if not isinstance(source, str):
        raise ValueError("source must be a string")
    if not 0 < float(timeout_s) <= MAX_TIMEOUT_S:
        raise ValueError(f"timeout_s must be over 0 and at most {MAX_TIMEOUT_S}")
    # `timeout` runs inside the container, so a snippet that overruns is killed there,
    # not just the `docker exec` waiting on it.
    result = subprocess.run(
        _command("exec", "--interactive", _container(sandbox_id),
                 "timeout", "--kill-after=1", str(timeout_s), "python3", "-"),
        input=source, capture_output=True, text=True, timeout=float(timeout_s) + 30,
    )  # fmt: skip
    # SSH exits 255 when it can't reach the machine; Docker names its own failures.
    if (HOST and result.returncode == 255) or result.stderr.startswith(
        "Error response from daemon:"
    ):
        raise subprocess.CalledProcessError(
            result.returncode, result.args, result.stdout, result.stderr
        )
    return {
        "stdout": result.stdout[:OUTPUT_LIMIT],
        "stderr": result.stderr[:OUTPUT_LIMIT],
        "exit_code": result.returncode,
        "timed_out": result.returncode in TIMED_OUT_CODES,
    }


def destroy(sandbox_id: str) -> None:
    sandboxes.discard(sandbox_id)
    # A sandbox past MAX_LIFETIME_S is already gone.
    _docker("rm", "--force", _container(sandbox_id), missing_ok=True)


def remove_all() -> None:
    """Remove every sandbox of this workflow group, this run's and any an earlier run
    left."""
    listed = _docker(
        "ps", "--all", "--quiet", "--filter", f"label={SANDBOX_LABEL}={GROUP}"
    ).split()
    if listed:
        _docker("rm", "--force", *listed, missing_ok=True)
    sandboxes.clear()


def _container(sandbox_id: str) -> str:
    return f"canyonos-sandbox-{sandbox_id}"


def _command(*args: str) -> list[str]:
    """`docker args` on the sandbox machine: here, or over SSH as `sudo docker`, the way
    CanyonOS runs Docker on its EC2 machines."""
    if not HOST:
        return ["docker", *args]
    return [
        "ssh", "-T", "-i", SSH_KEY,
        "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "UserKnownHostsFile=/tmp/canyonos-sandbox-known-hosts",
        "-o", "ConnectTimeout=10",
        # One connection serves every command, so each costs no new SSH handshake.
        "-o", "ControlMaster=auto", "-o", "ControlPath=/tmp/canyonos-sandbox-ssh-%C",
        "-o", "ControlPersist=300",
        HOST, shlex.join(["sudo", "-n", "docker", *args]),
    ]  # fmt: skip


def _docker(*args: str, missing_ok: bool = False) -> str:
    result = subprocess.run(
        _command(*args), capture_output=True, text=True, timeout=DOCKER_TIMEOUT_S
    )
    if result.returncode and not (missing_ok and "No such container" in result.stderr):
        raise subprocess.CalledProcessError(
            result.returncode, result.args, result.stdout, result.stderr
        )
    return result.stdout


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        self._handle("POST")

    def do_DELETE(self):
        self._handle("DELETE")

    def _handle(self, method: str) -> None:
        route = ROUTE.fullmatch(self.path)
        if route is None:
            return self._reply(404, {"error": "no such route"})
        sandbox_id, is_run = route.groups()
        if sandbox_id is not None and sandbox_id not in sandboxes:
            return self._reply(404, {"error": f"no sandbox {sandbox_id}"})
        try:
            if method == "POST" and sandbox_id is None:
                return self._reply(200, {"sandbox_id": create()})
            if method == "POST" and is_run:
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length))
                result = run(sandbox_id, body["source"], body.get("timeout_s", 5))
                return self._reply(200, result)
            if method == "DELETE" and sandbox_id is not None and not is_run:
                destroy(sandbox_id)
                return self._reply(200, {})
        except (KeyError, TypeError, ValueError) as error:
            return self._reply(400, {"error": f"bad request: {error}"})
        except subprocess.CalledProcessError as error:
            return self._reply(500, {"error": (error.stderr or "").strip()})
        except subprocess.TimeoutExpired:
            return self._reply(500, {"error": "the sandbox machine did not answer"})
        self._reply(405, {"error": "method not allowed"})

    def _reply(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _stop(signum, frame):
    raise KeyboardInterrupt


def main() -> None:
    # `canyonos stop` stops this container; the sandboxes go with it.
    signal.signal(signal.SIGTERM, _stop)
    try:
        remove_all()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        # Every call reports the same failure, so the deploy itself carries on.
        print(
            f"Can't reach the sandbox machine yet: {error.stderr or error}", flush=True
        )
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(
        f"Sandbox manager on port {PORT}, sandboxes on {HOST or 'this machine'}",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        remove_all()


if __name__ == "__main__":
    main()
