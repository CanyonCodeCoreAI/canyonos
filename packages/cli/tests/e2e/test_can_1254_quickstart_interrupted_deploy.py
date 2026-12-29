# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Ctrl-C while `canyonos quickstart` waits for its deploy ends the run, which says the
deploy is still running instead of that it succeeded."""

from __future__ import annotations

import json
import re

import pexpect
import pytest

from .harness import DEPLOY_TIMEOUT, CliCase
from .test_quickstart import (  # noqa: F401
    ANSI,
    CTRL_C,
    DEPLOY_STEP,
    PROMPT,
    STARTER_MENU,
    can_deploy,
    no_docker,
    redis_server,
)


@pytest.mark.usefixtures("can_deploy")
def test_ctrl_c_while_quickstart_deploys_says_it_is_still_running(cli_case: CliCase):
    child = cli_case.spawn_cli(["quickstart"], timeout=DEPLOY_TIMEOUT).child
    child.expect(STARTER_MENU)
    child.send("\r")
    child.expect(PROMPT)
    child.send("\r")
    child.expect(DEPLOY_STEP)
    child.expect(PROMPT)
    child.send("\r")
    child.expect("Deploying agents")
    child.send(CTRL_C)

    prompted = child.expect([pexpect.EOF, PROMPT]) == 1
    shown = " ".join(ANSI.sub("", child.before).split())
    child.close()

    assert "deployed successfully" not in shown, shown
    assert not prompted, f"quickstart went on to another step: {shown}"
    assert child.exitstatus == 1, shown
    assert re.search(r"\bstill (running|deploying|starting)\b", shown), shown
    assert "canyonos status" in shown, shown

    listed = cli_case.run_cli(["list", "--json"], timeout=60).stdout
    [group] = json.loads(listed)["workflow_groups"]
    assert group["running"] is True, group
