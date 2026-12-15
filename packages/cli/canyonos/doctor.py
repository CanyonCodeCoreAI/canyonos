# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
Logic for `canyonos doctor`: a checklist of environment checks, split into a
pre-deploy view (no Global Controller deploy running yet) and a post-deploy
view (one is up). Each check just reports pass/fail plus a suggested fix --
nothing here attempts to auto-fix anything.
"""

import shutil
import subprocess
from urllib.parse import urlsplit

from canyonos import ui
from canyonos.api import ApiError, deploy_health, is_running, workflow_group_status
from canyonos.dashboard_stack import (
    LOCAL_DATABASE_URL,
    _container_health,
    _container_name,
    _endpoint_healthy,
    running_api_database_url,
    running_api_port,
    running_web_port,
)
from canyonos.init import docker_running, docker_start_command, load_state
from canyonos.targets import target


def _compose_available():
    result = subprocess.run(["docker", "compose", "version"], capture_output=True)
    return result.returncode == 0


def _docker_daemon_fix():
    """Names the command for the active docker context, since `canyonos deploy`
    would run exactly that itself."""
    command = docker_start_command()
    if command:
        return f"run `{' '.join(command)}` -- or just run `canyonos deploy <workflow folder>`, which starts it for you"
    return "start your Docker runtime (on Linux: `sudo systemctl start docker`)"


def _pre_deploy_checks():
    """Return the checks `canyonos doctor` runs before any deploy, each with its fix."""
    return [
        (
            "Docker installed",
            lambda: shutil.which("docker") is not None,
            "install Docker: https://docs.docker.com/get-docker/",
        ),
        (
            "Docker daemon running",
            docker_running,
            _docker_daemon_fix(),
        ),
        (
            "Docker Compose available",
            _compose_available,
            "update Docker to a version that includes Compose v2 (needed for `canyonos serve`)",
        ),
    ]


def _print_check(label, ok, detail, fix):
    """Print one check: a ✓ line with what it checked, when there is a `detail`, or a ✗
    line and its fix. Adds it to the `--json` result's `checks` and returns `ok`."""
    ui.json_result.setdefault("checks", []).append(
        {"name": label, "ok": ok, "detail": detail, "fix": None if ok else fix}
    )
    if ok:
        ui.ok(f"{label:<24}{detail}" if detail else label)
    else:
        ui.fail(label)
        ui.hint(f"  -> {fix}")
    return ok


def _postgres_check():
    """The CanyonOS API's database: the stack's own Postgres container, healthy, or a
    Postgres of yours, named without its password."""
    database_url = running_api_database_url()
    if database_url not in (None, LOCAL_DATABASE_URL):
        where = urlsplit(database_url)
        return _print_check(
            "Postgres",
            True,
            f"a Postgres of yours, {where.hostname}:{where.port or 5432}{where.path}",
            None,
        )
    db_name = _container_name("db")
    return _print_check(
        "Postgres (db)",
        _container_health(db_name) == "healthy",
        db_name,
        f"the CanyonOS API's Postgres container isn't healthy -- `canyonos serve` again, or check `docker logs {db_name}`",
    )


def _api_checks():
    """Postgres and the CanyonOS API, which runs every deploy here, on its own port."""
    db_ok = _postgres_check()
    port = running_api_port()
    api_ok = _print_check(
        "CanyonOS API",
        port is not None and _endpoint_healthy(f"http://127.0.0.1:{port}/v1/healthz"),
        f"127.0.0.1:{port}/v1/healthz",
        "the CanyonOS API isn't answering -- `canyonos serve` again",
    )
    return db_ok and api_ok


def _web_check():
    """The dashboard's web app, or one hint when it isn't running -- `canyonos deploy
    --serve false` leaves it out."""
    port = running_web_port()
    if port is None:
        ui.hint("Dashboard not running -- start it with `canyonos serve`")
        return True
    return _print_check(
        "Dashboard web",
        _endpoint_healthy(f"http://127.0.0.1:{port}/healthz"),
        f"127.0.0.1:{port}/healthz",
        "the dashboard web isn't answering -- `canyonos serve` again",
    )


def _guard(label, check):
    """Run one post-deploy check so a raised exception becomes a failed line with
    the error shown -- `canyonos doctor` must surface problems, never crash on
    them (a malformed config, an unreachable GC, a missing docker binary, ...).
    """
    try:
        return bool(check())
    except Exception as e:
        ui.json_result.setdefault("checks", []).append(
            {"name": label, "ok": False, "detail": str(e), "fix": None}
        )
        ui.fail(label)
        ui.hint(f"  -> {label} check could not run: {e}")
        return False


def _print_health(state):
    """Print each check the Global Controller's health route ran on the running
    deploy, a ✓ or ✗ line with what it checked and, when it failed, the fix. True if
    all passed."""
    health = deploy_health(state)
    ui.json_result.setdefault("checks", []).extend(health["checks"])
    for check in health["checks"]:
        (ui.ok if check["ok"] else ui.fail)(f"{check['name']:<24}{check['detail']}")
        if check["fix"]:
            ui.hint(f"  -> {check['fix']}")
    return health["ok"]


def _print_post_deploy(state):
    """Health-check the running deploy: the Global Controller, Redis, the workflow
    agents and the endpoint, as the CanyonOS API sees them, then on Docker the API and
    the dashboard.

    Each is guarded, so one erroring probe never hides another or aborts the
    whole report.
    """
    results = [_guard("Global Controller", lambda: _print_health(state))]
    results += target().doctor_after_deploy()
    return all(results)


def _run_checks(checks):
    """Run every check, print a pass/fail checklist, and return True if all passed."""
    all_ok = True
    for label, check, fix in checks:
        try:
            passed = bool(check())
        except Exception as e:
            passed = False
            fix = f"{fix} (error: {e})"
        if not _print_check(label, passed, None, fix):
            all_ok = False

    return all_ok


def run_doctor():
    """Print the pre- or post-deploy checklist, whichever applies, and return True if it
    all passed. A CanyonOS API that doesn't answer is reported, not started."""
    try:
        state = load_state()
    except FileNotFoundError:
        state = None

    status = None
    api_ok = True
    if state:
        try:
            status = workflow_group_status(state)
        except ApiError as e:
            api_ok = _print_check(
                "CanyonOS API",
                False,
                None,
                str(e),
            )

    if is_running(status):
        ui.say("Deploy is up -- post-deploy checks:")
        return _print_post_deploy(state)

    return target().doctor_before_deploy() and api_ok
