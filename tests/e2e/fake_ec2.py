# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A stand-in for the part of the EC2 API the EC2 provider calls, so a scenario can
deploy with `provider: ec2-pool` without an AWS account. Every machine it launches is
this one: its private address is `localhost`, so its replicas run here."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs
from xml.sax.saxutils import escape


class _Refused(Exception):
    """An error EC2 answers a call with: its code, message and HTTP status."""

    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code, self.status = code, status


@dataclass
class Machine:
    """A machine the stand-in launched, with the key pair it was launched with."""

    machine_id: str
    launch_id: str
    key_name: str
    state: str


class FakeEc2(ThreadingHTTPServer):
    """The stand-in, listening on a free port of every address of this machine. It
    keeps the key pairs and machines it was asked for, and refuses the `denied` actions
    as AWS does for a role that lacks the permission. With `launches_fail`, each machine
    is terminated as it launches, as AWS does with one it can't start."""

    daemon_threads = True

    def __init__(self):
        super().__init__(("0.0.0.0", 0), _Handler)
        # Where the Global Controller's container reaches it.
        self.url = f"http://host.docker.internal:{self.server_port}"
        self.lock = threading.Lock()
        self.key_pairs: set[str] = set()
        self.machines: dict[str, Machine] = {}
        self.denied: set[str] = set()
        self.launches_fail = False
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def running(self) -> list[Machine]:
        """The machines not terminated."""
        with self.lock:
            return [m for m in self.machines.values() if m.state == "running"]

    def answer(self, action: str, call: dict[str, str]) -> str:
        """The XML inside the response to one call."""
        with self.lock:
            if action in self.denied:
                raise _Refused(
                    "UnauthorizedOperation",
                    f"You are not authorized to perform: ec2:{action}.",
                    403,
                )
            return getattr(self, f"_{action}")(call)

    def _DescribeInstanceTypes(self, call):
        return (
            "<instanceTypeSet><item><vCpuInfo><defaultVCpus>2</defaultVCpus></vCpuInfo>"
            "<memoryInfo><sizeInMiB>4096</sizeInMiB></memoryInfo></item>"
            "</instanceTypeSet>"
        )

    def _ImportKeyPair(self, call):
        name = call["KeyName"]
        if name in self.key_pairs:
            raise _Refused("InvalidKeyPair.Duplicate", f"{name} already exists.")
        self.key_pairs.add(name)
        return f"<keyName>{escape(name)}</keyName>"

    def _DeleteKeyPair(self, call):
        self.key_pairs.discard(call["KeyName"])
        return "<return>true</return>"

    def _RunInstances(self, call):
        name = call["KeyName"]
        if name not in self.key_pairs:
            raise _Refused(
                "InvalidKeyPair.NotFound", f"The key pair '{name}' does not exist"
            )
        machine_id = f"i-{len(self.machines):017x}"
        state = "terminated" if self.launches_fail else "running"
        machine = Machine(machine_id, call["ClientToken"], name, state)
        self.machines[machine_id] = machine
        return f"<instancesSet>{_item(machine)}</instancesSet>"

    def _DescribeInstances(self, call):
        if call.get("Filter.1.Name") == "client-token":
            launch_id = call["Filter.1.Value.1"]
            found = [m for m in self.machines.values() if m.launch_id == launch_id]
        else:
            found = [self.machines[call["InstanceId.1"]]]
        items = "".join(_item(machine) for machine in found)
        return (
            "<reservationSet><item><instancesSet>"
            f"{items}</instancesSet></item></reservationSet>"
        )

    def _TerminateInstances(self, call):
        self.machines[call["InstanceId.1"]].state = "terminated"
        return "<instancesSet/>"


def _item(machine: Machine) -> str:
    return (
        f"<item><instanceId>{machine.machine_id}</instanceId>"
        f"<instanceState><name>{machine.state}</name></instanceState>"
        f"<keyName>{escape(machine.key_name)}</keyName>"
        "<privateIpAddress>localhost</privateIpAddress>"
        "<ipAddress>127.0.0.1</ipAddress></item>"
    )


class _Handler(BaseHTTPRequestHandler):
    server: FakeEc2

    def do_POST(self):
        """Answer one EC2 call in the API's XML."""
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        call = {name: values[0] for name, values in parse_qs(body).items()}
        action = call["Action"]
        try:
            status, answer = 200, self.server.answer(action, call)
            payload = f"<{action}Response>{answer}</{action}Response>"
        except _Refused as error:
            status = error.status
            payload = (
                f"<Response><Errors><Error><Code>{error.code}</Code>"
                f"<Message>{escape(str(error))}</Message></Error></Errors></Response>"
            )
        self.send_response(status)
        self.send_header("Content-Type", "text/xml")
        self.send_header("Content-Length", str(len(payload.encode())))
        self.end_headers()
        self.wfile.write(payload.encode())

    def log_message(self, format, *args):
        """Skip the default line per request on stderr."""
