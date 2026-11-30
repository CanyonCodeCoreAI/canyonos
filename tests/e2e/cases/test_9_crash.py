# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A Global Controller that crashes comes back: Docker starts its container again, even
after the reloads of test_8_sync, the restarted controller is up again, and the deploy
answers. test_9_teardown then checks its stop still removes everything, Redis included."""

import pytest

from ..harness import canyonos, docker, greets, poll

pytestmark = pytest.mark.trait("lifecycle")

RESTART_TIMEOUT = 300
STARTED = "Global controller started"


def test_a_crashed_global_controller_is_started_again(recorder, deployed):
    controller = f"{deployed.group}-global-controller"
    policy = docker(
        recorder, ["inspect", "-f", "{{.HostConfig.RestartPolicy.Name}}", controller]
    ).output.strip()
    assert policy == "on-failure", policy

    # From inside, as a crash would: Docker never restarts a container `docker kill` stopped.
    docker(recorder, ["exec", controller, "sh", "-c", "kill -KILL -1"], check=False)

    def up_again():
        restarts = docker(
            recorder, ["inspect", "-f", "{{.RestartCount}}", controller]
        ).output.strip()
        logs = docker(recorder, ["logs", controller]).output
        if restarts != "1" or logs.count(STARTED) != 2:
            return False
        status = canyonos(recorder, ["status", "--json"], cwd=deployed.dir, check=False)
        return status.code == 0 and status.json()["phase"] == "up"

    poll(up_again, timeout=RESTART_TIMEOUT, what="the Global Controller up again")
    greets(recorder, deployed.dir, "after a crash")
