# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
CLI output for the local stack: the CanyonOS API every command that runs or reads a
deploy here goes through, and the dashboard's web app, which a deploy also starts
unless --serve is set to false.
"""

from canyonos import env, ui
from canyonos.api import (
    ApiError,
    forget_api_url,
    is_running,
    probe,
    workflow_group_status,
)
from canyonos.auth import hash_api_key
from canyonos.constants import dashboard_port, deployment_config_path
from canyonos.docker_cmd import DOCKER_QUICK_TIMEOUT, run_docker
from canyonos.init import docker_env, load_state
from .dashboard_registration import RegistrationError, register_workflows
from .dashboard_stack import (
    API_SERVICES,
    STACK_SERVICES,
    PhaseFailure,
    ServeResult,
    _dashboard_lock,
    api_https,
    dashboard_deploy_key_hash,
    deploy_key,
    https_on,
    run_dashboard,
    running_api_image,
    running_api_port,
    running_web_port,
)


def register_with_dashboard(state: dict, *, required: bool = False) -> None:
    """Register the workflow group `state` records with the dashboard, whether or not
    its Global Controller runs yet, and say so in the terminal. `canyonos deploy` needs
    it (`required`): the status, `canyonos curl` and the dashboard read the workflow
    group's Redis through it, so a failure raises RuntimeError. Otherwise, as for
    `canyonos serve`'s registration again, a failure only warns.

    Temporary: revisit with the workflow-key design in CAN-521 (the api should not hold
    per-workflow Redis addresses).
    """
    try:
        registered = register_workflows(state)
    except RegistrationError as e:
        if required:
            raise RuntimeError(
                f"Could not register this workflow group with the dashboard: {e}. "
                "Its status and `canyonos curl` read it through the dashboard; fix "
                "that and run `canyonos deploy` again."
            ) from None
        ui.warn(f"The dashboard won't show this workflow group: {e}")
        ui.hint("Run `canyonos serve` to try again.")
        return
    names = ", ".join(workflow["name"] for workflow in registered)
    ui.ok(f"Registered {names} with the dashboard")


def _register_running_workflows() -> None:
    """Register this folder's workflow group with the dashboard again when its deploy
    runs, for `canyonos serve`, whose new API container must join its network again.
    A folder with no readable deploy state or no running deploy has nothing to
    register, so it is skipped without a word."""
    try:
        state = load_state()
    except (FileNotFoundError, RuntimeError):
        return
    try:
        running = is_running(workflow_group_status(state))
    except ApiError as e:
        ui.warn(f"The dashboard won't show this workflow group: {e}")
        return
    if running:
        register_with_dashboard(state)


def _warn_if_dashboard_port_ignored() -> None:
    """Warn when the dashboard already runs on another port than this workflow group's
    `dashboard_port`, which is then ignored."""
    configured_port = dashboard_port(deployment_config_path())
    running_port = running_web_port()
    if configured_port and running_port not in (None, configured_port):
        ui.warn(
            f"The dashboard is already running on {running_port}, so "
            f"`dashboard_port: {configured_port}` is ignored."
        )


def serve_dashboard(
    *,
    https: bool,
    report_failure: bool = True,
    renewed: tuple[str, ...] = (),
    services: tuple[str, ...] = STACK_SERVICES,
) -> ServeResult:
    """Bring `services` of the local stack up, reporting progress, with the `renewed`
    services in new containers and the API serving HTTPS when `https`. Returns the
    stack's result.

    Phases drive the spinner while the stack comes up; the trace itself is
    only printed when something fails and the user needs to see how far it got.
    """
    trace = []
    configured_port = dashboard_port(deployment_config_path())
    starting = (
        "Starting the dashboard..."
        if "web" in services
        else "Starting the CanyonOS API..."
    )

    with ui.status(starting) as spinner:

        def report(phase: str, message: str) -> None:
            trace.append((phase, message))
            spinner.update(message)

        result = run_dashboard(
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
    image this CLI uses and serves HTTPS when `https`, and only then. A workflow group's
    own key never makes it stale: the API reads those from its database."""
    return (
        dashboard_deploy_key_hash() == hash_api_key(deploy_key())
        and running_api_image() == _image_id(env.api_image)
        and api_https() == https
    )


def _start_api(renewed: tuple[str, ...], https: bool) -> None:
    """Bring up the database and the CanyonOS API, `renewed` in new containers and
    serving HTTPS when `https`; raise RuntimeError when they can't start."""
    result = serve_dashboard(
        report_failure=False, renewed=renewed, services=API_SERVICES, https=https
    )
    if not result.ok:
        logs = f" Its logs are in {result.log_path}." if result.log_path else ""
        message = result.message.rstrip(".")
        raise RuntimeError(f"Could not start the CanyonOS API: {message}.{logs}")


def ensure_api(https: bool) -> bool:
    """Bring up the database and the CanyonOS API for a command that runs or stops a
    deploy on Docker: one running on this machine's deploy key and the image this CLI
    uses, serving HTTPS when `https` and only then, is kept, else it starts in a new
    container, so it restarts only after an upgrade or for a deploy that turns HTTPS on
    or off, never for a workflow group's key. Then check it answers `/v1`. Returns
    whether the API was down; raises RuntimeError when it can't start or answers no
    `/v1`."""
    try:
        with _dashboard_lock():
            api_up = running_api_port() is not None
            current = api_up and _api_is_current(https)
    except PhaseFailure as failure:
        raise RuntimeError(failure.message) from None
    if not current:
        _start_api(renewed=("api",), https=https)
    probe()
    return not api_up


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
    on this machine; a running API is never replaced, since another command may be
    using it. One that won't start only warns: the request that follows says it can't
    reach it."""
    try:
        with _dashboard_lock():
            if running_api_port() is not None or not _controller_exists(state):
                return
    except PhaseFailure:
        return
    try:
        _start_api(renewed=(), https=api_https())
    except RuntimeError as e:
        ui.warn(str(e))


def run_serve() -> int:
    """Run `canyonos serve`: start the dashboard, with the database and the CanyonOS
    API, its API in a new container, register this folder's running deploy, and show
    the dashboard's URL in the terminal. Returns 0 or 1."""
    result = serve_dashboard(renewed=("api",), https=api_https())
    if not result.ok:
        return 1

    _register_running_workflows()
    ui.ok(f"Dashboard: {result.url}")
    return 0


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
