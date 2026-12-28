# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The Docker target: the workflow group, the CanyonOS API that runs it, its database
and the dashboard run in Docker on this machine, so the CLI reaches them directly and starts
what is not running. See `canyonos.targets` for what each name answers."""

import sys
import threading
from urllib.parse import urlsplit

import yaml

from canyonos import env, internal_ca, stack, ui, workflow_group
from canyonos.constants import dashboard_port, workflow_group_config_path, https_setting
from canyonos.errors import CommandError
from canyonos_shared.ec2 import ASSIGN_PROVIDER, POOL_PROVIDER

# Providers whose agents run on machines other than this one.
_REMOTE_PROVIDERS = (POOL_PROVIDER, ASSIGN_PROVIDER)


def state():
    from canyonos.init import load_state

    return load_state(workflow_group.state_path())


def deployed(name):
    """The `state.json` of the recorded workflow group `name`, which its deploy writes
    and a stop removes, or None."""
    from canyonos.init import load_state

    try:
        return load_state(workflow_group.state_path(name))
    except FileNotFoundError:
        return None


def add_default_settings(config):
    pass


class DockerUnavailableError(CommandError):
    """Docker isn't installed, running or usable here; `canyonos` exits with 4."""

    exit_code = 4
    error_code = "docker_unavailable"


def ensure_ready():
    from canyonos.init import _ensure_docker_running

    try:
        _ensure_docker_running()
    except RuntimeError as e:
        raise DockerUnavailableError(str(e)) from None
    internal_ca.refuse_redis_that_outlived_its_ca()


def asks_for_resources():
    return True


def bring_up(key, banner):
    """Start the CanyonOS API here, create the Global Controller, and register the
    workflow group with the API, before the upload starts it."""
    from canyonos.auth import gc_env
    from canyonos.init import load_state, run_init
    from canyonos.serve import (
        ensure_api,
        register_with_api,
        warn_of_lost_telemetry,
    )

    # First: replacing an old Global Controller and running the new one go through it.
    https = stack.https_on(https_setting(workflow_group_config_path()))
    started_api = ensure_api(https)
    try:
        run_init(banner=banner, auth_env=gc_env(key), auth_disabled=key is None)
    except (Exception, KeyboardInterrupt):
        _stop_the_stack_it_started(started_api)
        raise
    # Before the upload, so the API knows the Global Controller's Redis in time.
    register_with_api(load_state(), required=True)
    warn_of_lost_telemetry()


def router_api_url():
    """The CanyonOS API's address here, which a router reads the workflow group through."""
    from canyonos.api import docker_api_url

    return docker_api_url()


def _stop_the_stack_it_started(started_api):
    """Stop the local stack after a deploy that never created its Global Controller,
    when `started_api`, this deploy started it, and no other workflow group needs it."""
    if started_api and not workflow_group.other_global_controllers_running(None):
        stack.stop_stack()


def reachable_url(url, state):
    """`url` as it is: the CanyonOS API here reports addresses this machine reaches."""
    return url


def has_dashboard():
    return True


def dashboard_running():
    return stack.running_web_port() is not None


def start_dashboard_in_background():
    """Start the dashboard in the background while `deploy` waits."""
    # A daemon, so a failed deploy exits without waiting.
    threading.Thread(
        target=stack.run_stack,
        args=(None, dashboard_port(workflow_group_config_path())),
        kwargs={"https": stack.api_https()},
        daemon=True,
    ).start()


def stop(refs, from_folder, dry_run):
    from canyonos.stop import run_stop

    return run_stop(refs=refs, from_folder=from_folder, dry_run=dry_run)


def stop_all(dry_run):
    from canyonos.stop import run_stop

    return run_stop(all_workflow_groups=True, dry_run=dry_run)


def clean(refs, dry_run):
    from canyonos.clean import run_clean

    return run_clean(refs=refs, dry_run=dry_run)


def clean_all(dry_run):
    from canyonos.clean import run_clean

    return run_clean(all_workflow_groups=True, dry_run=dry_run)


def workflow_images(name, workflow):
    from canyonos.stop import agent_images

    return [agent_images(f"{name}-{workflow}")]


def serve(restart):
    from canyonos.serve import (
        register_running_workflows,
        serve_stack,
        warn_of_lost_telemetry,
    )

    result = serve_stack(renewed=("api",) if restart else (), https=stack.api_https())
    if not result.ok:
        sys.exit(1)
    register_running_workflows()
    warn_of_lost_telemetry()
    return result.url, f"http://127.0.0.1:{stack.running_api_port()}"


def start_dashboard():
    """Its web app starts unless it runs already, in front of the API the deploy brought
    up and registered the workflow group with."""
    from canyonos.serve import _warn_if_dashboard_port_ignored, serve_stack

    # Waits out a background start, so a half-started dashboard is not taken as up.
    with ui.status("Starting the dashboard..."), stack.stack_lock():
        port = stack.running_web_port()
    if port is not None:
        _warn_if_dashboard_port_ignored()
        return stack.dashboard_url(port)
    return serve_stack(https=stack.api_https()).url


def dashboard_url():
    port = stack.running_web_port()
    return stack.dashboard_url(port) if port else None


def upload_warnings(config_text):
    """Warn when this deploy's Global Controller runs a core image other than the
    release's and `config_text` puts agents on other machines, which run their metrics
    collector from the release image."""
    if env.core_image == env.PROD_CORE_IMAGE:
        return []
    try:
        config = yaml.safe_load(config_text)
    except yaml.YAMLError:
        config = None
    provider = config.get("provider") if isinstance(config, dict) else None
    if str(provider or "").casefold() not in _REMOTE_PROVIDERS:
        return []
    return [
        f"Agent machines run the machine metrics collector from {env.PROD_CORE_IMAGE}, "
        f"not {env.core_image}: changes to it here don't reach them, and if "
        f"{env.VERSION} isn't published they report no machine metrics."
    ]


def _check(name, ok, detail, fix):
    return {"name": name, "ok": ok, "detail": detail, "fix": None if ok else fix}


def health_checks():
    checks = [_postgres_check()]
    port = stack.running_web_port()
    if port is not None:
        checks.append(
            _check(
                "Dashboard web",
                stack._endpoint_healthy(f"http://127.0.0.1:{port}/healthz"),
                f"127.0.0.1:{port}/healthz",
                "the dashboard isn't answering -- run `canyonos serve` again",
            )
        )
    return checks


def _postgres_check():
    """The CanyonOS API's database: the stack's own Postgres container, healthy, or a
    Postgres of yours, named without its password."""
    database_url = stack.running_api_database_url()
    if database_url is not None and not stack.is_own_database(database_url):
        where = urlsplit(database_url)
        return _check(
            "Postgres",
            True,
            f"a Postgres of yours, {where.hostname}:{where.port or 5432}{where.path}",
            None,
        )
    name = stack._container_name("db")
    return _check(
        "Postgres",
        stack._container_health(name) == "healthy",
        f"container {name}",
        f"run `canyonos serve` again, or check `docker logs {name}`",
    )


def place():
    return None
