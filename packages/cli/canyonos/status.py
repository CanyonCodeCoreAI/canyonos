# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
Logic for `canyonos status`: reports whether a deploy is currently running,
and if so, where the workflow (and, if up, the dashboard) answer and which of its
parts are unhealthy.
"""

from canyonos import workflow_group, records, ui
from canyonos.api import (
    ApiError,
    NoDeployError,
    deploy_health,
    docker_api_url,
    reachable_endpoint,
    require_state,
    workflow_group_status,
)
from canyonos.context import run_list
from canyonos.deploy import summary_body
from canyonos.errors import CommandError
from canyonos.rotate_redis_password import report_rotation
from canyonos.targets import target


def run_status():
    """Run `canyonos status`: show whether a deploy is running, where to reach and query
    it, each agent's last launch error and each failed health check. Returns 0 when it
    is healthy, 1 when a check fails, 3 when none runs; raises when it can't be read."""
    report, failure = _read_status()
    ui.json_result.update(report)
    if failure is not None:
        raise failure
    if not report["running"]:
        return NoDeployError.exit_code
    checks = _health_checks()
    ui.json_result["checks"] = checks
    failed = [check for check in checks if not check["ok"]]
    for check in failed:
        line = f"{check['name']}: {check['detail']}"
        report["errors"].append(line)
        ui.fail(line)
        if check["fix"]:
            ui.hint(f"  -> {check['fix']}")
    return 1 if failed else 0


def _health_checks():
    """The running deploy's checks, each with its `name`, `ok`, `detail` and `fix`: the
    CanyonOS API's of the workflow group, then its target's own."""
    try:
        checks = deploy_health(require_state())["checks"]
    except ApiError as e:
        checks = [
            {"name": "Workflow group", "ok": False, "detail": str(e), "fix": None}
        ]
    return checks + target().health_checks()


def _report_status():
    """Show the status in the terminal and return it, as `_read_status` reads it."""
    report, failure = _read_status()
    if failure is not None:
        ui.fail(failure)
    return report


def _read_status():
    """Show the status in the terminal and return (report, error): the API's status of
    the deploy plus its target, workflow group and addresses, with read failures in
    `errors`; `error` is what kept it from being read at all, or None."""
    report = {
        "running": False,
        "target": workflow_group.configured_target(),
        "kubernetes": target().place(),
        "workflow_group": workflow_group.workflow_group_name(),
        "controller_url": None,
        "endpoint": None,
        "dashboard_url": None,
        "agents": None,
        "machine_errors": None,
        "errors": [],
        # `--json`'s failure code, e.g. version_mismatch for another CanyonOS release.
        "failure_code": None,
    }
    try:
        state = require_state()
        status = workflow_group_status(state) or {}
        report.update(status)
    except NoDeployError as e:
        if workflow_group.in_record() or not records.names():
            ui.warn(e)
            return report, None
        unnamed = (
            "This folder belongs to no workflow group and none is selected. Name one: "
            "`canyonos status <workflow group>`."
        )
        report["errors"].append(unnamed)
        ui.warn(unnamed)
        run_list()
        return report, None
    except (ApiError, RuntimeError) as e:
        report["errors"].append(str(e))
        failure_code = e.error_code if isinstance(e, CommandError) else None
        report["failure_code"] = failure_code or "failed"
        return report, e
    if not status.get("running"):
        ui.warn("No workflow group is currently running.")
        return report, None

    report["controller_url"] = state.get("api_url") or docker_api_url()
    ui.ok("Workflow group is running.")

    if report["endpoint"] is None:
        ui.warn(
            "Could not read the running workflow group's endpoint. Run `canyonos logs` to see why."
        )
    else:
        report["endpoint"] = reachable_endpoint(state, report["endpoint"])
    for agent in report["agents"] or []:
        if agent["launch_error"]:
            ui.warn(
                f"{agent['name']} could not start a replica: {agent['launch_error']}"
            )
        last_failure = agent.get("last_failure")
        if agent.get("crashlooping") and last_failure:
            ui.warn(
                f"{agent['name']}'s replicas keep failing: "
                f"{agent['failures_last_hour']} in the last hour. "
                f"Last: {last_failure['reason']}"
            )
    rotation = report.get("redis_password_rotation")
    if isinstance(rotation, dict) and rotation["state"] != "rotated":
        line = f"Redis password rotation {rotation['state']}"
        if rotation["message"]:
            line += f": {rotation['message']}"
        report_rotation(rotation["state"], line)

    report["dashboard_url"] = target().dashboard_url()
    ui.blank()
    keyed = not state.get("auth_disabled", False)
    ui.panel(
        summary_body(
            report["dashboard_url"],
            report["endpoint"],
            keyed,
            state["workflow_group_id"],
        )
    )
    return report, None
