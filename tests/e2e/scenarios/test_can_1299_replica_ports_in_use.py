# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""On venv, a deploy comes up while other programs on the machine open connections: the
kernel may give one of those the port a starting replica's LLM gateway or proxy is to
listen on, seconds before it does."""

import contextlib
import socket
import threading
from pathlib import Path

import psutil
import pytest
from canyonos_core.reconciler.replicas import PROCESSES_DIR

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    VENV_DIR,
    canyonos,
    stop_workflow_group,
    workflow_dir,
    workflow_group_id,
)

GATEWAY_PORT_ENVS = ("CANYONOS_GATEWAY_PORT", "CANYONOS_PROXY_PORT")
KERNEL_SETTINGS = Path("/proc/sys/net/ipv4")


def _outgoing_ports() -> set[int]:
    """The ports the kernel may give an outgoing connection on this machine."""
    first, last = map(
        int, (KERNEL_SETTINGS / "ip_local_port_range").read_text().split()
    )
    ports = set(range(first, last + 1))
    reserved = (KERNEL_SETTINGS / "ip_local_reserved_ports").read_text().strip()
    for part in filter(None, reserved.split(",")):
        start, _, end = part.partition("-")
        ports -= set(range(int(start), int(end or start) + 1))
    return ports


class OtherProgram:
    """Opens connections from the gateway and proxy ports of the first replica process
    the workflow group of `directory` starts, once that process runs, and holds them
    until the `with` block ends. It gets only a port the kernel could give an outgoing
    connection and nothing holds yet. `replica_seen` says a replica process ran."""

    def __init__(self, directory: Path):
        self._directory = directory
        self._sockets: list[socket.socket] = []
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._watch, daemon=True)
        self.replica_seen = False
        self.ports: list[int] = []

    def __enter__(self):
        self._server = socket.create_server(("127.0.0.1", 0))
        self._outgoing = _outgoing_ports()
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._done.set()
        self._thread.join()
        for held in (*self._sockets, self._server):
            held.close()

    def _watch(self):
        while not self._done.wait(0.02):
            env = self._replica_env()
            if env is None:
                continue
            self.replica_seen = True
            for name in GATEWAY_PORT_ENVS:
                port = int(env.get(name) or 0)
                if port in self._outgoing:
                    self._connect_from(port)
            return

    def _replica_env(self) -> dict[str, str] | None:
        """The env of a running replica process of the workflow group, if it has one."""
        try:
            group = VENV_DIR / "workspace" / workflow_group_id(self._directory)
        except (AssertionError, LookupError, OSError, TypeError):
            return None
        contexts = (group / "docker_container").resolve()
        for pid_file in Path(PROCESSES_DIR).glob("*/pid"):
            with contextlib.suppress(OSError, ValueError, psutil.Error):
                process = psutil.Process(int(pid_file.read_text()))
                if Path(process.cwd()).is_relative_to(contexts):
                    env = process.environ()
                    # Until its exec, the new process still has its parent's env.
                    if "CANYONOS_LC_PORT" in env:
                        return env
        return None

    def _connect_from(self, port: int):
        connection = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            connection.bind(("127.0.0.1", port))
            connection.connect(self._server.getsockname())
        except OSError:
            connection.close()
            return
        self._sockets.append(connection)
        self.ports.append(port)


def test_a_deploy_survives_connections_opened_while_its_replica_starts(
    recorder, tmp_path
):
    if recorder.target != "venv":
        pytest.skip("only a venv replica's gateway listens on this machine's ports")
    directory = tmp_path / "starter"
    workflow_dir(directory).mkdir(parents=True)
    canyonos(recorder, ["new-app"], cwd=workflow_dir(directory))
    try:
        with OtherProgram(directory) as other:
            deploy = canyonos(
                recorder,
                [
                    "deploy",
                    "--target",
                    "venv",
                    str(workflow_dir(directory)),
                    "--serve",
                    "false",
                ],
                cwd=directory,
                timeout=DEPLOY_TIMEOUT,
                check=False,
            )
            assert other.replica_seen, f"no replica started\n{deploy.output[-3000:]}"
            assert deploy.code == 0, (
                f"the deploy failed once another program's connections had ports "
                f"{other.ports}\n{deploy.output[-3000:]}"
            )
            query = canyonos(
                recorder, ["query", "--json"], cwd=directory, timeout=300, check=False
            )
            assert query.code == 0, query.output[-3000:]
    finally:
        stop_workflow_group(recorder, directory, clean=True)
