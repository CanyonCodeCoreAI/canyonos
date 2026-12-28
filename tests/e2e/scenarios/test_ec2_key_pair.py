# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The key pair a workflow group's EC2 machines launch with, against a stand-in for the
EC2 API whose machines are all this one: a launch imports it again once it was deleted
in AWS, and `canyonos stop` deletes it with the last machine, even one that never came
up, or logs that it is left when the role may not. The cases are steps on one workflow
group: once one fails, the rest are skipped."""

from concurrent.futures import ThreadPoolExecutor

import pytest
import yaml

from ..conftest import DEPLOY_TIMEOUT
from ..fake_ec2 import FakeEc2
from ..harness import (
    canyonos,
    poll,
    record,
    stage,
    stop_workflow_group,
    workflow_dir,
    workflow_group_id,
)
from ..workflows import load_workflow

pytestmark = pytest.mark.steps

MACHINE_TYPE = "t3.medium"
MACHINES = 2
LAUNCH_TIMEOUT = 60


@pytest.fixture(scope="module")
def ec2():
    """The stand-in for the EC2 API."""
    server = FakeEc2()
    yield server
    server.shutdown()


@pytest.fixture(scope="module")
def group(recorder, images, ec2, tmp_path_factory):
    """helloworld's workflow group folder, set to run on a pool of the stand-in's
    machines. Stopped afterwards, whatever the cases did."""
    directory = stage(
        recorder, load_workflow("helloworld"), tmp_path_factory.mktemp("ec2"), {}
    )
    config = directory / "workflow_group.yaml"
    settings = yaml.safe_load(config.read_text())
    settings["provider"] = "ec2-pool"
    settings["ec2-pool"] = {
        "region": "us-east-1",
        "machine_type": {MACHINE_TYPE: MACHINES},
        "subnet_id": "subnet-0",
        "security_group_ids": ["sg-0"],
    }
    config.write_text(yaml.safe_dump(settings))
    (directory / ".env").write_text(
        f"AWS_ENDPOINT_URL_EC2={ec2.url}\n"
        "AWS_ACCESS_KEY_ID=fake\nAWS_SECRET_ACCESS_KEY=fake\n"
    )
    yield directory
    ec2.denied.clear()
    stop_workflow_group(recorder, directory, clean=True)


def _deploy(recorder, group):
    canyonos(
        recorder,
        ["deploy", str(workflow_dir(group)), "--serve", "false"],
        cwd=group,
        timeout=DEPLOY_TIMEOUT,
    )


def _stop(recorder, group) -> str:
    """Stop the workflow group and return what its Global Controller logged."""
    with ThreadPoolExecutor() as background:
        logs = background.submit(
            canyonos, recorder, ["logs"], cwd=workflow_dir(group), check=False
        )
        stop = stop_workflow_group(recorder, group)
        assert stop is not None and stop.code == 0, stop
        return logs.result().output


def test_every_machine_launches_with_the_workflow_groups_key_pair(recorder, group, ec2):
    _deploy(recorder, group)
    (key_name,) = ec2.key_pairs
    assert key_name.startswith(f"canyonos-ec2-{workflow_group_id(group)}-")
    assert [machine.key_name for machine in ec2.running()] == [key_name] * MACHINES


def test_a_launch_imports_a_key_pair_deleted_in_aws_again(recorder, group, ec2):
    (key_name,) = ec2.key_pairs
    ec2.key_pairs.clear()
    config = record(group) / "workflow_group.yaml"
    settings = yaml.safe_load(config.read_text())
    settings["ec2-pool"]["machine_type"] = {MACHINE_TYPE: MACHINES + 1}
    config.write_text(yaml.safe_dump(settings))
    canyonos(recorder, ["sync", str(workflow_dir(group))], cwd=group)
    poll(
        lambda: len(ec2.running()) == MACHINES + 1,
        timeout=LAUNCH_TIMEOUT,
        interval=1,
        what="the machine the config adds",
    )
    assert ec2.key_pairs == {key_name}


def test_the_stop_deletes_the_key_pair_with_the_last_machine(recorder, group, ec2):
    (key_name,) = ec2.key_pairs
    log = _stop(recorder, group)
    assert ec2.running() == []
    assert ec2.key_pairs == set()
    assert f"Deleted key pair {key_name}" in log, log


def test_a_role_that_may_not_delete_key_pairs_still_stops(recorder, group, ec2):
    _deploy(recorder, group)
    (key_name,) = ec2.key_pairs
    ec2.denied.add("DeleteKeyPair")
    log = _stop(recorder, group)
    assert ec2.running() == []
    assert ec2.key_pairs == {key_name}
    (warning,) = [line for line in log.splitlines() if key_name in line]
    assert "stale" in warning and "ec2:DeleteKeyPair" in warning, warning


def test_the_stop_deletes_the_key_pair_of_machines_that_never_came_up(
    recorder, group, ec2
):
    ec2.denied.clear()
    ec2.key_pairs.clear()
    ec2.launches_fail = True
    launched = len(ec2.machines)
    with ThreadPoolExecutor() as background:
        background.submit(_deploy, recorder, group)
        poll(
            lambda: len(ec2.machines) >= launched + MACHINES,
            timeout=DEPLOY_TIMEOUT,
            interval=1,
            what="the machines to launch",
        )
        (key_name,) = ec2.key_pairs
        log = _stop(recorder, group)
    assert ec2.key_pairs == set()
    assert f"Deleted key pair {key_name}" in log, log
