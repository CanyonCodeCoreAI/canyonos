# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
Logic for `canyonos deploy`: bring up the CanyonOS API, create the Global Controller
container, register the workflow group with the dashboard, and upload the workflow
group to its /workspace volume through the API (via `canyonos sync`), which then
starts the container to build and deploy it. The
container's `canyonos deploy` handles both the build (stubs, protos, Docker images)
and the launch -- the CLI just ships files and shows what the API's status says it is
doing.

By default only the deploy's finished steps and current step are shown; `-v`
streams its whole log, and a failure prints the last of it and the root cause.

Once the workflow is up, `canyonos serve` is kicked off automatically so the
local dashboard is ready without an extra manual step -- `canyonos logs`
follows the deploy's log on demand.
"""

import json
import os
import shlex
import sys
import threading
import time
import uuid
from urllib.parse import urlsplit

from rich.panel import Panel
from rich.text import Text

from canyonos import deployment, records, ui
from canyonos.auth import (
    check_api_key_options,
    curl_auth,
    hash_api_key,
    resolve_api_key,
)
from canyonos.constants import (
    deployment_config_path,
    https_setting,
    load_yaml,
    read_config,
    round_trip_yaml,
    workflow_config_path,
    write_config,
)
from canyonos.api import (
    ApiError,
    answers_url,
    controller_log,
    deploy_status,
    reachable_endpoint,
)
from canyonos.targets import target
from canyonos.theme import GREEN, WHITE
from canyonos.init import load_state
from canyonos.new_app import deployment_template
from canyonos.os_support import is_terminal
from canyonos.resources import configure_resources
from canyonos.routers import tell_routers
from canyonos.sync import run_sync

_STATUS_POLL_SECONDS = 1.0
# How long a deploy that is up waits for the CanyonOS API to read its endpoint. The API
# reads the workflow group's Redis only once the deploy is up, and its first read can
# fail for a few seconds after the Redis container starts; the status it answers then
# has no endpoint, which a deploy that just came up does not take for its verdict.
_ENDPOINT_WAIT_SECONDS = 30.0
_IDLE_WARN_SECONDS = 180.0


def _save_id(config_path, key):
    """Add `key`, a new id, to the config when it has none, before the sync, so the
    container's copy carries it and every later deploy keeps the same id. A config that
    is not a mapping is left for the schema check to report."""
    yaml_rt = round_trip_yaml()
    data = load_yaml(config_path, yaml_rt.load)
    if not isinstance(data, dict) or data.get(key):
        return
    data[key] = str(uuid.uuid4())
    write_config(config_path, data, yaml_rt)


def save_deployment_config(config_path):
    """Give the workflow group a `workflow_group.yaml` when it has none, the starter's, which
    sends telemetry to the local dashboard, and give it its `workflow_group_id`, the
    dashboard's id for the workflow group."""
    if not os.path.isfile(config_path):
        with open(config_path, "w", encoding="utf-8") as f:
            f.write(deployment_template())
    _save_id(config_path, "workflow_group_id")


def is_workflow_id(value) -> bool:
    """True when `value` is a UUID in the form `canyonos deploy` writes a `workflow_id`
    or `workflow_group_id`: lowercase and hyphenated."""
    try:
        return isinstance(value, str) and value == str(uuid.UUID(value))
    except ValueError:
        return False


def require_deployment_id(config_path):
    """Raise when the workflow group's `workflow_group_id` is set but is not a lowercase,
    hyphenated UUID, the form `save_deployment_config` writes, since the dashboard and
    the Kubernetes resource names take it as written."""
    config = read_config(config_path)
    if isinstance(config, dict) and "deployment_id" in config:
        raise RuntimeError(
            f"deployment_id in {config_path} is now called workflow_group_id: rename it."
        )
    value = config.get("workflow_group_id") if isinstance(config, dict) else None
    if not value or is_workflow_id(value):
        return
    raise RuntimeError(
        f"workflow_group_id {value!r} in {config_path} is not a valid ID: it must be a "
        "lowercase, hyphenated UUID (xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx), the form "
        "`canyonos deploy` writes. Write it in that form, or delete the line and the "
        "deploy makes a new one."
    )


def run_deploy(
    folders,
    serve=True,
    verbose=False,
    banner=True,
    yes=False,
    detach=False,
    api_key=None,
    no_api_key=False,
    add=(),
    replaced=None,
):
    """Deploy the workflows in `folders` as one workflow group, named after the folder this
    runs from and configured by its `workflow_group.yaml`. `yes` skips the resource picker;
    `detach` returns once the deploy started, without the dashboard. The deploy hands
    the Global Controller the hash of this workflow group's API key, which `api_key`
    sets or replaces and `no_api_key` removes; with no key, the endpoint checks
    nothing. Other workflow groups and the CanyonOS API keep running as they are.
    Each folder in `add` gets a new workflow; with `replaced`, the workflow_ids of the
    workflows to replace, only those and the new ones are uploaded, and the workflow
    group's other workflows run on as they are."""
    ids = deployment.workflow_ids(folders, add=add)
    workflows = deployment.workflow_folders(ids)
    new = ids.keys() - deployment.workflow_names_by_id().keys()
    config_path = deployment_config_path()
    require_deployment_id(config_path)
    check_api_key_options(api_key, no_api_key)
    # Before the key: outside a record, the workflow_group_id names the one it goes in.
    save_deployment_config(config_path)
    key = resolve_api_key(api_key, no_api_key, https=https_setting(config_path))
    deploy_target = target()
    deploy_target.ensure_ready()

    deployment.save_workflows(config_path, ids)
    names = deployment.workflow_names_by_id()
    records.import_workflow_configs(
        workflows, replaced={names[i] for i in replaced or ()}
    )
    # The workflows this deploy uploads; None: all of them.
    only = None if replaced is None else {names[i] for i in new | replaced}
    workflow_configs = {
        name: workflow_config_path(os.path.dirname(records.workflow_config_dir(name)))
        for name in workflows
        if only is None or name in only
    }
    # A venv deploy is a quick local run: it keeps the default limits without asking.
    ask = not yes and deployment.configured_target(config_path) != "venv"
    if not configure_resources(workflow_configs, config_path, ask=ask):
        ui.say("Deploy cancelled.")
        return None

    deploy_target.bring_up(key, banner)

    # Upload the workflow group into the container before building/deploying.
    synced = run_sync(workflows, api_key_hash=hash_api_key(key), only=only)
    if not synced:
        raise RuntimeError("Could not sync the workflow group into the container.")
    records.mark_deployed(workflows)

    state = load_state()
    tell_routers(
        "/register", registration_state=state, api_url=deploy_target.router_api_url()
    )

    if detach:
        ui.ok("Deploy started.")
        ui.hint(
            "Run `canyonos status` to see when it is up, or `canyonos logs` to follow it."
        )
        return state

    if serve and not deploy_target.dashboard_running():
        # A toy deploy doesn't wait for a dashboard that isn't up; `canyonos serve` starts it.
        if str(read_config(config_path).get("deploy_mode")).casefold() == "toy":
            ui.say(
                "Toy mode is on, so this deploy doesn't start the dashboard. "
                "Run `canyonos serve` to launch it."
            )
            serve = False
        else:
            deploy_target.start_dashboard_in_background()
    # A deploy that reloaded a running one keeps the steps its start printed.
    _watch_deploy(state, serve, verbose, key, printed=len(synced["steps"]))
    return state


def _curl_example(url, body, keyed):
    """A single-line, directly copy-pasteable `curl -X POST ...` command.

    Deliberately not split across `\\`-continued lines or pretty-printed JSON --
    a multi-line block is easy to mangle depending on what actually receives the
    paste (some terminals/chat boxes drop the backslashes or the newlines), and
    a single line always works no matter where it lands.
    """
    compact_body = shlex.quote(json.dumps(body))
    return (
        f"curl -X POST {shlex.quote(url)}{curl_auth(keyed)} "
        f'-H "Content-Type: application/json" -d {compact_body}'
    )


def summary_body(dashboard_url, endpoint, keyed, workflow_group_id):
    """Build the deploy panel's text: the dashboard URL, a warning when the dashboard
    is down, and how to call workflow group `workflow_group_id`'s workflows through the
    CanyonOS API, poll a request and answer its questions, from the `endpoint` the API
    reports, when there is one, each `curl` sending the API key when the deploy is
    `keyed`."""
    body = Text()
    body.append("Dashboard  ", "dim")
    if dashboard_url:
        body.append(dashboard_url, f"bold {GREEN}")
    else:
        body.append(
            "Not running -- run `canyonos serve` to bring it up for telemetry",
            "yellow",
        )

    if endpoint:
        body.append("\n\nmessage           ", "dim")
        for index, route in enumerate(endpoint["routes"]):
            if index:
                body.append("\n                  ")
            example = {name: "your query" for name in route["arguments"]}
            body.append(_curl_example(route["url"], example, keyed), WHITE)
        # An API from before webhooks, as an older chart's or dashboard's, gives none.
        for webhook in endpoint.get("webhooks", []):
            body.append(f"\n{webhook['provider'] + ' webhook':<18}", "dim")
            body.append(webhook["url"], WHITE)
        body.append("\nrespond to agent  ", "dim")
        answer_urls = dict.fromkeys(
            answers_url(route["url"], workflow_group_id, "<request_id>")
            for route in endpoint["routes"]
        )
        for index, url in enumerate(answer_urls):
            if index:
                body.append("\n                  ")
            body.append(_curl_example(url, {"input": "your answer"}, keyed), WHITE)
        body.append("\ncheck result      ", "dim")
        body.append(
            f"curl{curl_auth(keyed)} {endpoint['status_url']}/<request_id>", WHITE
        )
        if not keyed:
            body.append("\napi key           ", "dim")
            body.append("None: anyone who reaches the API can call them", "yellow")
        api = urlsplit(endpoint["status_url"])
        if api.port and api.hostname not in ("127.0.0.1", "localhost"):
            body.append(
                f"\n                  needs inbound TCP {api.port} open on "
                f"{api.hostname}",
                "dim",
            )
    return body


def _print_deploy_summary(dashboard_url, endpoint, keyed, workflow_group_id):
    """The one screen printed once everything is up: the dashboard and the endpoint."""
    ui.blank()
    ui.panel(
        Panel(
            summary_body(dashboard_url, endpoint, keyed, workflow_group_id),
            title=f"[bold {GREEN}]Deploy is live[/]",
            title_align="left",
            border_style=GREEN,
            padding=(1, 4),
        )
    )
    ui.blank()


def _start_dashboard():
    """The dashboard's URL, or None -- a dashboard that won't start doesn't fail the deploy.
    Its web app starts unless it runs already, in front of the API the deploy brought
    up and registered the workflow group with."""
    try:
        return target().start_dashboard()
    except Exception as e:
        ui.fail(f"Could not start the dashboard automatically: {e}")
        ui.hint("Run `canyonos serve` manually to view it.")
        return None


def _deploy_summary(state, endpoint, serve, key):
    dashboard = _start_dashboard() if serve else target().dashboard_url()
    if endpoint is None:
        ui.warn(
            "Could not read the running workflow group's endpoint. Run `canyonos logs` to see why."
        )
    else:
        endpoint = reachable_endpoint(state, endpoint)
    summary = (dashboard, endpoint)
    _print_deploy_summary(
        dashboard, endpoint, key is not None, state["workflow_group_id"]
    )
    ui.hint(
        "Run `canyonos logs` to view logs, or `canyonos stop` to stop the workflow."
    )
    return summary


def _interrupted():
    ui.blank()
    ui.say(
        "Stopped monitoring log stream. Run `canyonos stop` to stop the workflow group."
    )
    ui.hint("To resubscribe to log stream run `canyonos logs`.")


def wait_for_verdict(state, show=lambda status: None):
    """Poll the CanyonOS API's status of the deploy about once a second, handing each
    answer to `show`, until the deploy is up with its endpoint read, or up for
    _ENDPOINT_WAIT_SECONDS without it, or its process has exited, so a failed deploy's
    log and root cause are complete, and return that answer. None when the API stops
    answering."""
    misses = 0
    up_since = None
    while misses < 2:
        status = deploy_status(state)
        misses = 0 if status else misses + 1
        if status:
            show(status)
            if not status["running"]:
                return status
            if status["phase"] == "up":
                up_since = up_since or time.monotonic()
                waited = time.monotonic() - up_since
                if (
                    status.get("endpoint") is not None
                    or waited >= _ENDPOINT_WAIT_SECONDS
                ):
                    return status
        time.sleep(_STATUS_POLL_SECONDS)
    return None


def _progress_printer(spinner, printed=0):
    """Return what `wait_for_verdict` calls with each status of a quiet deploy: it
    prints each newly finished step after the first `printed` as a ✓ line and puts
    what the deploy does now on `spinner`, or once it has printed nothing for 3
    minutes, the step holding it up."""
    shown = "Deploying agents..."

    def show(status):
        nonlocal printed, shown
        for step in status["steps"][printed:]:
            ui.ok(step)
        printed = len(status["steps"])
        text = status["message"] or "Deploying agents..."
        if (status["idle_seconds"] or 0) > _IDLE_WARN_SECONDS:
            # Piped, each update prints a line: report a stall once, not every poll.
            if not is_terminal(sys.stdout) and shown.startswith("Still running"):
                return
            text = _still_running(status)
        if text != shown:
            # Text, since build step names such as `[agent 5/7]` are not Rich markup.
            spinner.update(Text(text))
            shown = text

    return show


def _print_controller_log(state, stop):
    """Print the deploy's log as it comes, for `canyonos deploy -v`, until `stop` is
    set or the deploy exits."""
    for line in controller_log(state, follow=True):
        if stop.is_set():
            return
        print(line, end="", flush=True)


def _report_failure(state, status, verbose):
    """Print why the deploy failed: its last 400 log lines unless `verbose` already
    streamed them all, then the root cause when one line marked the failure. Raises."""
    if not verbose:
        ui.fail("Deploy failed.")
        ui.blank()
        print("".join(controller_log(state, tail=400)), end="")
    if status["root_cause"]:
        ui.blank()
        ui.hint("Recent Logging Trace Above, Root Cause Below.")
        ui.root_cause(status["root_cause"])
    ui.blank()
    log = (
        "The full log is above."
        if verbose
        else "Run `canyonos deploy -v` for the full log."
    )
    raise ApiError(f"{status['error']} {log}", code=status["error_code"])


def _watch_deploy(state, serve, verbose, key, printed=0):
    """Show the deploy's progress after its first `printed` steps, or with `verbose`
    stream its whole log, until the CanyonOS API says it is up, then start the
    dashboard (unless `serve=False`) and print where everything lives, each `curl`
    with the API key's placeholder when the workflow group has `key`; raise when it
    fails. Ctrl-C stops only this."""
    stop_log = threading.Event()
    try:
        if verbose:
            threading.Thread(
                target=_print_controller_log, args=(state, stop_log), daemon=True
            ).start()
            status = wait_for_verdict(state)
        else:
            with ui.status("Deploying agents...") as spinner:
                status = wait_for_verdict(state, _progress_printer(spinner, printed))
        stop_log.set()
        if status and status["phase"] == "up":
            return _deploy_summary(state, status["endpoint"], serve, key)
        if status and status["phase"] == "failed":
            _report_failure(state, status, verbose)
        raise RuntimeError(
            "Deploy stopped before the workflow became ready; rerun with "
            "`canyonos deploy -v` for full logs."
        )
    except KeyboardInterrupt:
        _interrupted()


def _duration(seconds):
    """`seconds` as `MmSSs`, the way the stalled spinner counts time."""
    return f"{int(seconds) // 60}m{int(seconds) % 60:02d}s"


def _still_running(status):
    """Build the spinner text for a quiet deploy that has printed nothing for a while:
    for how long, and the build step running longest, else what the deploy does now."""
    slowest = status["slowest_step"]
    if slowest:
        step = f"{slowest['name'][:100]} (running {_duration(slowest['seconds'])})"
    else:
        step = (status["message"] or "Deploying agents...")[:100]
    return (
        f"Still running, no output for {_duration(status['idle_seconds'])} "
        f"(container is up)\n  step: {step}"
    )
