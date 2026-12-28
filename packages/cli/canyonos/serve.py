# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
CLI output for the local stack: the CanyonOS API every command that runs or reads a
deploy here goes through, and the dashboard's web app, which a deploy also starts
unless --serve is set to false.
"""

import json
import sys
import urllib.request
import webbrowser
from urllib.parse import quote

from canyonos import env, ui
from canyonos.api import (
    ApiError,
    forget_api_url,
    is_running,
    probe,
    workflow_group_status,
)
from canyonos.auth import group_api_key, hash_api_key
from canyonos.constants import dashboard_port, workflow_group_config_path
from canyonos.docker_cmd import DOCKER_QUICK_TIMEOUT, run_docker
from canyonos.init import docker_env, load_state
from canyonos.os_support import is_terminal
from canyonos.targets import target
from .registration import RegistrationError, register_workflows
from .stack import (
    API_SERVICES,
    STACK_SERVICES,
    PhaseFailure,
    ServeResult,
    stack_lock,
    api_https,
    api_deploy_key_hash,
    deploy_key,
    groups_on_another_database,
    has_db_password,
    https_on,
    run_stack,
    running_api_image,
    running_api_port,
    running_web_port,
)


def register_with_api(state: dict, *, required: bool = False) -> None:
    """Register the workflow group `state` records with the CanyonOS API, whether or not
    its Global Controller runs yet. A failure raises RuntimeError when `required`, else
    only warns."""
    try:
        registered = register_workflows(state)
    except RegistrationError as e:
        if required:
            raise RuntimeError(
                "Could not register this workflow group with the CanyonOS API, which its "
                "status and `canyonos query` read it through. Fix this, then run "
                f"`canyonos deploy` again: {e}"
            ) from None
        ui.warn(f"The CanyonOS API won't show this workflow group: {e}")
        ui.hint("Run `canyonos serve` to try again.")
        return
    names = ", ".join(workflow["name"] for workflow in registered)
    ui.ok(f"Registered {names} with the CanyonOS API")


def register_running_workflows() -> None:
    """Register this folder's running workflow group with the CanyonOS API again, for
    `canyonos serve`, whose new API container must rejoin its network. Does nothing
    without a readable deploy state or a running deploy."""
    try:
        state = load_state()
    except (FileNotFoundError, RuntimeError):
        return
    try:
        running = is_running(workflow_group_status(state))
    except ApiError as e:
        ui.warn(f"The CanyonOS API won't show this workflow group: {e}")
        return
    if running:
        register_with_api(state)


def _warn_if_dashboard_port_ignored() -> None:
    """Warn when the dashboard already runs on another port than this workflow group's
    `dashboard_port`, which is then ignored."""
    configured_port = dashboard_port(workflow_group_config_path())
    running_port = running_web_port()
    if configured_port and running_port not in (None, configured_port):
        ui.warn(
            f"The dashboard is already running on {running_port}, so "
            f"`dashboard_port: {configured_port}` is ignored."
        )


def serve_stack(
    *,
    https: bool,
    report_failure: bool = True,
    renewed: tuple[str, ...] = (),
    services: tuple[str, ...] = STACK_SERVICES,
) -> ServeResult:
    """Bring `services` of the local stack up, reporting progress, with the `renewed`
    services in new containers and the API serving HTTPS when `https`. Returns the
    stack's result."""
    trace = []
    configured_port = dashboard_port(workflow_group_config_path())
    starting = (
        "Starting the dashboard..."
        if "web" in services
        else "Starting the CanyonOS API..."
    )

    with ui.status(starting) as spinner:

        def report(phase: str, message: str) -> None:
            trace.append((phase, message))
            spinner.update(message)

        result = run_stack(
            report, configured_port, renewed, services=services, https=https
        )
    # It may have moved to another port.
    forget_api_url()

    if result.ok:
        if "web" in services:
            _warn_if_dashboard_port_ignored()
        return result
    if not report_failure:
        return result

    for phase, message in trace:
        ui.hint(f"{phase}: {message}")
    ui.fail(f"serve failed in {result.phase}: {result.message}")
    if result.log_path:
        ui.hint(f"log: {result.log_path}")
    return result


def _image_id(image: str) -> str | None:
    """The ID of `image` on this machine, or None when it is not here."""
    try:
        result = run_docker(
            ["docker", "image", "inspect", "--format", "{{.Id}}", image],
            timeout=DOCKER_QUICK_TIMEOUT,
            action=f"Inspecting image {image}",
        )
    except RuntimeError:
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _api_is_current(https: bool) -> bool:
    """True when the running CanyonOS API takes this machine's deploy key, runs the
    image this CLI uses and serves HTTPS when `https`, and only then, and its database
    has a password of this machine's. A workflow group's own key never makes it stale:
    the API reads those from its database."""
    return (
        api_deploy_key_hash() == hash_api_key(deploy_key())
        and has_db_password()
        and running_api_image() == _image_id(env.api_image)
        and api_https() == https
    )


def _start_api(renewed: tuple[str, ...], https: bool) -> None:
    """Bring up the database and the CanyonOS API, `renewed` in new containers and
    serving HTTPS when `https`; raise RuntimeError when they can't start."""
    result = serve_stack(
        report_failure=False, renewed=renewed, services=API_SERVICES, https=https
    )
    if not result.ok:
        logs = f" Its logs are in {result.log_path}." if result.log_path else ""
        message = result.message.rstrip(".")
        raise RuntimeError(f"Could not start the CanyonOS API: {message}.{logs}")


def ensure_api(https: bool) -> bool:
    """Start the database and CanyonOS API for a Docker deploy command, unless one that
    `_api_is_current` accepts runs. Returns whether it was down; raises RuntimeError when
    it can't start or answer `/v1`."""
    try:
        with stack_lock():
            api_up = running_api_port() is not None
            current = api_up and _api_is_current(https)
    except PhaseFailure as failure:
        raise RuntimeError(failure.message) from None
    if not current:
        _start_api(renewed=("api",), https=https)
    probe()
    return not api_up


def warn_of_lost_telemetry() -> None:
    """Name the workflow groups that can't write to the CanyonOS API's database, such as
    those deployed before it got a password of this machine's. For a command that
    started the API, once it has replaced or stopped the workflow groups it acts on."""
    groups = groups_on_another_database()
    if not groups:
        return
    ui.warn(
        "Deployed before the CanyonOS API's database changed, so their new spans, logs "
        "and metrics don't reach it, and they refuse new calls once their Redis fills "
        f"up: {', '.join(groups)}"
    )
    ui.hint("Run `canyonos deploy --workflow-group <workflow group>` for each.")


def _controller_exists(state: dict) -> bool:
    """True when the Global Controller container `state` records is on the Docker
    engine it was created on."""
    try:
        result = run_docker(
            [
                "docker",
                "container",
                "inspect",
                "--format",
                "{{.Id}}",
                state["container_id"],
            ],
            timeout=DOCKER_QUICK_TIMEOUT,
            action="Inspecting the Global Controller container",
            env=docker_env(state),
        )
    except RuntimeError:
        return False
    return result.returncode == 0


def start_api_if_down(state: dict) -> None:
    """For a command that only reads a deploy: start the CanyonOS API, as it was last
    started, when it is down and the Global Controller container `state` records is
    on this machine."""
    try:
        with stack_lock():
            if running_api_port() is not None or not _controller_exists(state):
                return
    except PhaseFailure:
        return
    try:
        _start_api(renewed=(), https=api_https())
    except RuntimeError as e:
        ui.warn(str(e))
        return
    warn_of_lost_telemetry()


def _requires_key(api_url: str | None) -> bool:
    """False when the dashboard's API at `api_url` answers that it checks no API key;
    True otherwise, also when it can't say or there is none."""
    if api_url is None:
        return True
    try:
        with urllib.request.urlopen(f"{api_url}/v1/auth/status", timeout=5) as response:
            return (
                json.loads(response.read()).get("api_key_required", True) is not False
            )
    except (OSError, ValueError, AttributeError):
        return True


def _open(url: str, shown: str) -> bool:
    """Open `url` in the browser from a terminal, saying `shown` instead of it; print
    `url` alone on stdout when there is no terminal or no browser. Returns whether it
    opened. `--json` gives the `dashboard_url` instead."""
    ui.json_result["dashboard_url"] = url
    if not ui.console.quiet and is_terminal(sys.stdout) and webbrowser.open(url):
        ui.ok(f"Opened the dashboard: {shown}")
        return True
    ui.result(url)
    return False


def run_serve(restart: bool) -> None:
    """Run `canyonos serve`: start the dashboard, then open it signed in with the API key
    of the workflow group this command acts on, or show its URL and how to sign in when
    it has no key. The key is in the URL's fragment, which the browser never sends to a
    server."""
    with ui.to_stderr():
        served = target().serve(restart)
        if served is None:
            return
        url, api_url = served
        key = group_api_key()
        requires_key = _requires_key(api_url)
        if not requires_key or key is None:
            _open(url, url)
            if requires_key:
                ui.say(
                    "This workflow group has no API key, so sign in with the key of the "
                    "workflow group to see: `canyonos deploy --api-key <key>` sets one"
                )
            return
        opened = _open(f"{url}/login#key={quote(key, safe='')}", url)
        ui.hint("Signed in with this workflow group's API key.")
        if not opened:
            ui.hint(
                "The link above holds the API key and signs in whoever opens it: keep "
                "it like a password."
            )


def run_serve_at_boot() -> int:
    """Run `canyonos serve --at-boot`, which a provisioned machine runs at each boot:
    when the CanyonOS API last served HTTPS, start it again at this boot's public IP,
    which Caddy gets a certificate for; otherwise do nothing. Returns 0 or 1."""
    if not api_https():
        return 0
    try:
        _start_api(renewed=(), https=https_on(True))
    except RuntimeError as e:
        ui.fail(str(e))
        return 1
    return 0
