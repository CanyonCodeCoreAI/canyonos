# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The EC2 key pair a deploy imports, from deploy to stop: a stop deletes it and says
so, a stop that may not delete it still terminates every machine and names what stays,
and one deleted in AWS during the deploy is imported again for the next machine.

The Global Controller and its reconciler run for real, as processes on this host. AWS is
a moto server behind a proxy that can refuse an action. The agent machines are records
in it whose private IPs are loopback addresses, where one Redis answers for all of them,
and `docker` and `ssh` are stand-ins. The image build never ends, so no replica starts:
only machines do."""

from __future__ import annotations

import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode

import boto3
import pytest
import redis
import requests
import yaml

from ..harness import REPO_ROOT, poll

MOTO = "moto[ec2,server]==5.2.5"
REGION = "us-east-1"
KEY_PAIR_PREFIX = "canyonos-ec2-"
MACHINES = 2
# A /28 is the smallest subnet, and its addresses fit in the 16 Redis can bind.
MACHINE_SUBNET = "127.110.2.0/28"
MACHINE_ADDRESSES = [f"127.110.2.{last}" for last in range(1, 15)]
MACHINE_REDIS_PORT = 6379
AWS_ENV = {
    "AWS_ACCESS_KEY_ID": "test",
    "AWS_SECRET_ACCESS_KEY": "test",
    "AWS_DEFAULT_REGION": REGION,
}
UNAUTHORIZED = """<?xml version="1.0" encoding="UTF-8"?>
<Response><Errors><Error><Code>UnauthorizedOperation</Code><Message>You are not \
authorized to perform this operation. User: arn:aws:sts::123456789012:assumed-role/\
controller/i-0 is not authorized to perform: ec2:{action} because no identity-based \
policy allows the ec2:{action} action</Message></Error></Errors>\
<RequestID>00000000-0000-0000-0000-000000000000</RequestID></Response>"""

# Every container is already running, here and on the machines, so none is started.
DOCKER = """#!/bin/sh
case "$*" in
  *json*) echo '{}' ;;
  inspect*) echo true ;;
  build*) exec sleep 900 ;;
esac
"""
SSH = """#!/bin/sh
case "$*" in
  *"docker inspect"*) echo true ;;
esac
"""
# Only where OpenSSH is not installed: the two calls the EC2 provider makes.
SSH_KEYGEN = """#!{python}
import sys
from cryptography.hazmat.primitives import serialization as s
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
path = sys.argv[sys.argv.index("-f") + 1]
if "-y" in sys.argv:
    key = s.load_ssh_private_key(open(path, "rb").read(), None)
else:
    key = Ed25519PrivateKey.generate()
    open(path, "wb").write(key.private_bytes(
        s.Encoding.PEM, s.PrivateFormat.OpenSSH, s.NoEncryption()))
public = key.public_key().public_bytes(s.Encoding.OpenSSH, s.PublicFormat.OpenSSH)
if "-y" in sys.argv:
    print(public.decode())
else:
    open(path + ".pub", "wb").write(public)
"""


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@contextmanager
def _process(command, **options):
    """A process in its own group, killed with its children afterwards."""
    process = subprocess.Popen(command, start_new_session=True, **options)
    try:
        yield process
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


class Aws:
    """The AWS account: what is in it, and which actions it refuses."""

    def __init__(self, moto_url: str):
        self.moto_url = moto_url
        self.denied: set[str] = set()
        self.ec2 = boto3.client(
            "ec2",
            region_name=REGION,
            endpoint_url=moto_url,
            aws_access_key_id="test",
            aws_secret_access_key="test",
        )

    def key_pairs(self) -> list[str]:
        return [
            pair["KeyName"]
            for pair in self.ec2.describe_key_pairs()["KeyPairs"]
            if pair["KeyName"].startswith(KEY_PAIR_PREFIX)
        ]

    def running(self) -> dict[str, dict]:
        """Every machine that is not terminated, by its EC2 id."""
        return {
            machine["InstanceId"]: machine
            for reservation in self.ec2.describe_instances()["Reservations"]
            for machine in reservation["Instances"]
            if machine["State"]["Name"] in ("pending", "running")
        }


@pytest.fixture
def aws(tmp_path):
    """An empty AWS account and the URL the Global Controller reaches it at, through a
    proxy that answers the actions in `denied` as AWS does without the permission."""
    port = _free_port()
    with (
        open(tmp_path / "moto.log", "wb") as log,
        _process(
            ["uv", "tool", "run", "--from", MOTO, "moto_server", "-p", str(port)],
            env={**os.environ, **AWS_ENV, "MOTO_ENABLE_KEYPAIR_VALIDATION": "true"},
            stdout=log,
            stderr=log,
        ),
    ):
        account = Aws(f"http://127.0.0.1:{port}")

        def answers():
            try:
                return requests.get(f"{account.moto_url}/moto-api/", timeout=2).ok
            except requests.RequestException:
                return False

        poll(answers, timeout=180, interval=0.5, what="the moto server")

        launched = {}

        class Proxy(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                form = {
                    key: values[0] for key, values in parse_qs(body.decode()).items()
                }
                action = form.get("Action")
                # moto has no client-token filter: name the machine it launched instead.
                if form.get("Filter.1.Name") == "client-token":
                    form["Filter.1.Name"] = "instance-id"
                    token = form["Filter.1.Value.1"]
                    form["Filter.1.Value.1"] = launched.get(token, "i-none")
                    body = urlencode(form).encode()
                if action in account.denied:
                    status, content = 403, UNAUTHORIZED.format(action=action).encode()
                else:
                    headers = {**self.headers, "Content-Length": str(len(body))}
                    answer = requests.post(
                        account.moto_url + self.path,
                        data=body,
                        headers=headers,
                        timeout=30,
                    )
                    status, content = answer.status_code, answer.content
                    if action == "RunInstances" and answer.ok:
                        machine_id = re.search(r"<instanceId>([^<]+)", answer.text)
                        launched[form["ClientToken"]] = machine_id[1]
                self.send_response(status)
                self.send_header("Content-Type", "text/xml")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def log_message(self, *args):
                pass

        proxy = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        account.url = f"http://127.0.0.1:{proxy.server_port}"
        try:
            yield account
        finally:
            proxy.shutdown()
            proxy.server_close()


@contextmanager
def _redis_server(port: int, addresses: list[str], folder: Path):
    folder.mkdir()
    with (
        open(folder / "output.log", "wb") as log,
        _process(
            ["redis-server", "--port", str(port), "--bind", *addresses]
            + ["--protected-mode", "no", "--save", "", "--dir", str(folder)],
            stdout=log,
            stderr=log,
        ) as process,
    ):
        client = redis.Redis(
            host=addresses[0], port=port, decode_responses=True, client_name="e2e-test"
        )

        def answers():
            assert process.poll() is None, (folder / "output.log").read_text()
            try:
                return client.ping()
            except redis.ConnectionError:
                return False

        poll(answers, timeout=20, interval=0.2, what=f"Redis on port {port}")
        yield client


class Deploy:
    """A Global Controller deploying the pool app."""

    def __init__(self, process, log: Path, group: str, records):
        self.process = process
        self.log = log
        self.key_pair_prefix = f"{KEY_PAIR_PREFIX}{group}-"
        self.records = records

    def output(self) -> str:
        return self.log.read_text(errors="replace")

    def wait_for(self, predicate, what, timeout):
        """Poll until `predicate` holds, failing with the Global Controller's output if
        it exits or takes too long."""

        def check():
            assert self.process.poll() is None, self.output()[-6000:]
            return predicate()

        try:
            return poll(check, timeout=timeout, interval=0.5, what=what)
        except AssertionError as error:
            raise AssertionError(f"{error}\n{self.output()[-6000:]}") from None

    def machines_up(self) -> list[str]:
        """The EC2 ids of the machines the reconciler has finished starting."""
        records = map(self.records.hgetall, self.records.keys("machine_record:*"))
        return [r["machine_id"] for r in records if r.get("private_host")]

    def stop(self) -> str:
        """Stop it as `canyonos stop` does, and return what it logged while stopping."""
        before = len(self.output())
        self.process.send_signal(signal.SIGTERM)
        try:
            code = self.process.wait(timeout=150)
        except subprocess.TimeoutExpired:
            raise AssertionError(f"still stopping:\n{self.output()[-6000:]}") from None
        time.sleep(0.5)
        assert code == 0, self.output()[-6000:]
        return self.output()[before:]


@pytest.fixture
def deploy(aws, tmp_path):
    """The pool app deployed on two EC2 machines, both up."""
    if shutil.which("redis-server") is None:
        pytest.skip("needs redis-server, which only the venv runs install")

    vpc = aws.ec2.create_vpc(CidrBlock=MACHINE_SUBNET)["Vpc"]["VpcId"]
    subnet = aws.ec2.create_subnet(VpcId=vpc, CidrBlock=MACHINE_SUBNET)["Subnet"]
    group_id = aws.ec2.create_security_group(
        GroupName="agents", Description="agents", VpcId=vpc
    )["GroupId"]

    redis_port = _free_port()
    group = str(uuid.uuid4())
    workspace = tmp_path / "workspace"
    shutil.copytree(
        REPO_ROOT / "tests" / "e2e" / "ec2_pool",
        workspace / "ec2pool",
        ignore=shutil.ignore_patterns("pool.py", "workflow_group.yaml", "__pycache__"),
    )
    (workspace / "workflow_group.yaml").write_text(
        yaml.safe_dump(
            {
                "workflow_group_id": group,
                "provider": "ec2-pool",
                "poll_interval": 1,
                "logs": False,
                "redis": {"host": "localhost", "port": redis_port, "db": 0},
                "ec2-pool": {
                    "region": REGION,
                    "machine_type": {"t3.micro": MACHINES},
                    "subnet_id": subnet["SubnetId"],
                    "security_group_ids": [group_id],
                },
            }
        )
    )

    # There before Python starts, which ignores a missing PYTHONPATH folder for good.
    (workspace / "grpc_stubs").mkdir()

    tools = tmp_path / "tools"
    tools.mkdir()
    stand_ins = {"docker": DOCKER, "ssh": SSH}
    if shutil.which("ssh-keygen") is None:
        stand_ins["ssh-keygen"] = SSH_KEYGEN.format(python=sys.executable)
    for name, script in stand_ins.items():
        (tools / name).write_text(script)
        (tools / name).chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **{
            name: value
            for name, value in os.environ.items()
            if not name.startswith(("AWS_", "CANYONOS_"))
        },
        **AWS_ENV,
        "AWS_ENDPOINT_URL": aws.url,
        "HOME": str(home),
        "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
        "PYTHONPATH": str(workspace / "grpc_stubs"),
        "PYTHONUNBUFFERED": "1",
    }

    log_path = tmp_path / "global_controller.log"
    with (
        _redis_server(redis_port, ["127.0.0.1"], tmp_path / "redis") as records,
        _redis_server(
            MACHINE_REDIS_PORT, MACHINE_ADDRESSES, tmp_path / "machine-redis"
        ),
        open(log_path, "wb") as log,
        _process(
            [sys.executable, "-m", "canyonos_core.cli", "deploy"],
            cwd=workspace,
            env=env,
            stdout=log,
            stderr=log,
        ) as process,
    ):
        deployed = Deploy(process, log_path, group, records)
        deployed.wait_for(
            lambda: len(deployed.machines_up()) == MACHINES,
            "both machines to start",
            timeout=150,
        )
        yield deployed


def _only_key_pair(aws, deploy) -> str:
    [name] = aws.key_pairs()
    assert name.startswith(deploy.key_pair_prefix), name
    return name


def _lines_naming(name: str, output: str) -> list[str]:
    return [line for line in output.splitlines() if name in line]


def test_stop_deletes_the_key_pair_it_imported_and_logs_it(aws, deploy):
    key_pair = _only_key_pair(aws, deploy)

    logged = deploy.stop()

    assert aws.running() == {}, logged
    assert aws.key_pairs() == [], logged
    assert any(
        re.search(r"delet|remov", line, re.IGNORECASE)
        for line in _lines_naming(key_pair, logged)
    ), logged


def test_stop_without_the_permission_still_ends_cleanly_and_names_the_key_pair_left(
    aws, deploy
):
    key_pair = _only_key_pair(aws, deploy)
    aws.denied.add("DeleteKeyPair")

    logged = deploy.stop()

    assert aws.running() == {}, logged
    assert aws.key_pairs() == [key_pair], logged
    assert deploy.records.keys("machine_record:*") == [], logged
    assert any(
        re.search(r"permi|authori[sz]|allow|DeleteKeyPair", line, re.IGNORECASE)
        for line in _lines_naming(key_pair, logged)
    ), logged


def test_a_key_pair_deleted_in_aws_is_imported_again_for_the_next_machine(aws, deploy):
    key_pair = _only_key_pair(aws, deploy)
    first = set(aws.running())
    lost = sorted(first)[0]

    aws.ec2.delete_key_pair(KeyName=key_pair)
    aws.ec2.terminate_instances(InstanceIds=[lost])

    deploy.wait_for(
        lambda: (
            len(deploy.machines_up()) == MACHINES and lost not in deploy.machines_up()
        ),
        "a new machine to replace the lost one",
        timeout=60,
    )
    [replacement] = set(aws.running()) - first
    assert aws.running()[replacement]["KeyName"] == key_pair
    assert aws.key_pairs() == [key_pair]
