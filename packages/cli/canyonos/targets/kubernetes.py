# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The Kubernetes target: the CLI's way into the cluster `kubectl` points at. Commands,
workflow calls included, reach its CanyonOS API through a port-forward signed in with
the user's kubectl login; `serve` and `deploy` forward its dashboard here."""

import json
import os
import subprocess
from urllib.parse import urlsplit, urlunsplit

from canyonos import env, ui
from canyonos.constants import workflow_group_config_path, read_config
from canyonos.workflow_group import workflow_group_name
from canyonos.errors import CommandError
from canyonos.forwards import (
    DASHBOARD,
    close_forward,
    forward_port,
    is_missing,
    open_forward,
)
from canyonos.kubectl import kubectl
from canyonos.kubernetes_local import LOCAL_KUBERNETES
from canyonos.api import delete_workflow_group
from canyonos.routers import tell_routers
from canyonos.targets import delete_each

# Where the chart installs the cluster's CanyonOS API and dashboard: api.namespace.
API_NAMESPACE = "canyonos"
API_FORWARD = "api"
API_SERVICE_NAME = "canyonos-api"
API_PORT = 8080
API_STOP_TIMEOUT_SECONDS = 15 * 60
DASHBOARD_SERVICE_NAME = "canyonos-dashboard"
DASHBOARD_PORT = 8080
# (namespace, Service) pairs tried in turn: the current chart's, then older charts'.
LEGACY_NAMESPACE = "canyonos-dashboard"
LEGACY_API_SERVICE_NAME = "canyonos-dashboard-api"
API_LOCATIONS = (
    (API_NAMESPACE, API_SERVICE_NAME),
    (LEGACY_NAMESPACE, API_SERVICE_NAME),
    (LEGACY_NAMESPACE, LEGACY_API_SERVICE_NAME),
)
DASHBOARD_LOCATIONS = (
    (API_NAMESPACE, DASHBOARD_SERVICE_NAME),
    (LEGACY_NAMESPACE, DASHBOARD_SERVICE_NAME),
    (LEGACY_NAMESPACE, "canyonos-dashboard-web"),
)
# Forwards here try these ports first: the ones Docker's API and dashboard take.
LOCAL_API_PORT = 8080
LOCAL_DASHBOARD_PORT = 8081
# The fix when the cluster has no CanyonOS API there, or an older chart's.
UPGRADE_CHART = (
    "Upgrade the CanyonOS operator chart: this CLI needs the CanyonOS API it installs"
)


class CanyonOSMissingError(CommandError):
    """The cluster has no CanyonOS API: CanyonOS isn't installed there, or an older chart
    without it is. `--json` names it `canyonos_missing`."""

    error_code = "canyonos_missing"


def current_context():
    """The kubectl context commands use, or None when there is none."""
    found = kubectl(["config", "current-context"], check=False)
    if found.returncode:
        return None
    return found.stdout.strip() or None


def _locate(locations):
    """The first (namespace, Service name) of `locations` the cluster has and the user
    may read, and None; else the first, with kubectl's error reading it."""
    first_error = None
    for namespace, name in locations:
        found = kubectl(["get", f"svc/{name}", "-n", namespace], check=False)
        if not found.returncode:
            return namespace, name, None
        first_error = first_error or found.stderr.strip()
    return *locations[0], first_error


def _exec_plugin_token(plugin):
    """Run the kubeconfig's login plugin `plugin` as kubectl does and return the token
    it prints, or None when it gives a client certificate instead."""
    info = {
        "apiVersion": plugin["apiVersion"],
        "kind": "ExecCredential",
        "spec": {"interactive": False},
    }
    try:
        result = subprocess.run(
            [plugin["command"], *(plugin["args"] or [])],
            env={
                **os.environ,
                **{var["name"]: var["value"] for var in plugin["env"] or []},
                "KUBERNETES_EXEC_INFO": json.dumps(info),
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            text=True,
        )
    except OSError as error:
        raise CommandError(
            f"kubectl's login plugin {plugin['command']} is not installed, not on PATH "
            f"or can't run on this machine ({error.strerror}). The current kubectl "
            "context signs in with it: install it, then run this again.",
            "tool_missing",
        ) from None
    if result.returncode:
        raise CommandError(
            f"kubectl's login plugin {plugin['command']} failed with exit code "
            f"{result.returncode}"
        )
    return json.loads(result.stdout)["status"].get("token")


def _token_file_token(path):
    """The token in the kubeconfig's `tokenFile` at `path`, as kubectl reads it: read on
    each use, since a pod's ServiceAccount token there is rotated in place. kubectl
    prints the path absolute, resolved against the kubeconfig that names it."""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError as error:
        raise CommandError(
            f"Could not read the token file the current kubectl context names, {path}: "
            f"{error.strerror}"
        ) from None


def state():
    """This folder's workflow group as `canyonos.api` takes it on Kubernetes: a local
    forward to the cluster's CanyonOS API, its workflow_group_id, and the user's kubectl
    token in every request's headers."""
    user = json.loads(
        kubectl(["config", "view", "--raw", "--minify", "-o", "json"]).stdout
    )["users"][0]["user"]
    token = user.get("token")
    if not token and user.get("tokenFile"):
        token = _token_file_token(user["tokenFile"])
    if not token and "exec" in user:
        token = _exec_plugin_token(user["exec"])
    if not token:
        raise CommandError(
            "The current kubectl context signs in without a token (with a client "
            "certificate, say), and canyonos can only send the cluster a token. Switch "
            "to a context that signs in with a token, a token file or a login plugin: "
            "kubectl config use-context <name>"
        )
    namespace, service_name, _ = _locate(API_LOCATIONS)
    try:
        port = open_forward(
            API_FORWARD,
            namespace,
            f"svc/{service_name}",
            API_PORT,
            LOCAL_API_PORT,
            context=current_context(),
            shared=True,
        )
    except RuntimeError as error:
        if not is_missing(str(error)):
            raise
        raise CanyonOSMissingError(
            f"CanyonOS isn't installed on the cluster {current_context() or ''}: it has "
            f"no svc/{service_name} in {namespace}. {UPGRADE_CHART} (canyonos "
            f"provision local, on a local cluster). ({error})"
        ) from None
    return {
        "api_url": f"http://127.0.0.1:{port}",
        "workflow_group_id": read_config(workflow_group_config_path()).get(
            "workflow_group_id"
        ),
        "api_headers": {"Authorization": f"Bearer {token}"},
        "api_name": "the cluster's API",
        "older_api_fix": UPGRADE_CHART,
        "other_release": (
            "The cluster's CanyonOS API runs",
            f"Upgrade the CanyonOS operator chart to {env.VERSION}.",
        ),
        "clean_timeout": API_STOP_TIMEOUT_SECONDS + 5,
    }


def deployed(name):
    """None: nothing on this machine records a deploy in the cluster."""
    return None


def add_default_settings(config):
    if not config.get("kubernetes"):
        config["kubernetes"] = dict(LOCAL_KUBERNETES)


def ensure_ready():
    pass


def asks_for_resources():
    return True


def bring_up(key, banner):
    pass


def router_api_url():
    """The cluster API's in-cluster address, which a router in the cluster reads the
    workflow group through."""
    namespace, service_name, _ = _locate(API_LOCATIONS)
    return f"http://{service_name}.{namespace}.svc:{API_PORT}"


def has_dashboard():
    return True


def dashboard_running():
    """True: the cluster's dashboard runs there, whether or not it is forwarded here."""
    return True


def start_dashboard_in_background():
    pass


def stop(refs, from_folder, dry_run):
    return delete_each(refs, _delete, dry_run)


def clean(refs, dry_run):
    return delete_each(refs, _delete, dry_run)


def _delete():
    """Unregister this folder's workflow group from each router its workflows name,
    delete it through the cluster's CanyonOS API, then close the forwards into the
    cluster, also when that fails."""
    name = workflow_group_name()
    try:
        tell_routers("/unregister")
        with ui.status(f"Stopping {name} (agents drain first)..."):
            delete_workflow_group(state())
        ui.ok(f"Stopped {name}")
    finally:
        close_forward(API_FORWARD)
        close_forward(DASHBOARD)


def workflow_images(name, workflow):
    return []


def serve(restart):
    """Keep the cluster's dashboard on 127.0.0.1 here through a port-forward in the
    background, until `canyonos stop`. Only who may port-forward into its namespace can
    open it."""
    return f"http://127.0.0.1:{_forward_dashboard()}", None


def start_dashboard():
    return f"http://127.0.0.1:{_forward_dashboard()}"


def dashboard_url():
    """The cluster's dashboard, once `canyonos serve` forwarded it here."""
    port = forward_port(DASHBOARD)
    return f"http://127.0.0.1:{port}" if port else None


def _forward_dashboard():
    """Forward the cluster's dashboard here, on the project's `dashboard_port`, else 8081
    or the next free one; returns the local port."""
    namespace, service_name, error = _locate(DASHBOARD_LOCATIONS)
    if error:
        raise RuntimeError(
            f"No CanyonOS dashboard you can reach in namespace {namespace}: "
            "it is not installed (the operator's chart installs it unless "
            "dashboard.enabled=false; see docs/guides/KUBERNETES.md) or you may not "
            "open it there "
            f"({error})"
        )
    port = read_config(workflow_group_config_path()).get("dashboard_port")
    return open_forward(
        DASHBOARD,
        namespace,
        f"svc/{service_name}",
        DASHBOARD_PORT,
        port or LOCAL_DASHBOARD_PORT,
        context=current_context(),
        fixed=bool(port),
        shared=True,
    )


def reachable_url(url, state):
    """`url`, one the cluster's CanyonOS API reports, as reached from here: on `state`'s
    `api_url`, this machine's forward to the API, when it names the API's in-cluster
    Service, which only the cluster resolves; as it is otherwise, such as at an Ingress."""
    parts = urlsplit(url)
    labels = (parts.hostname or "").split(".")
    if labels[0] not in (API_SERVICE_NAME, LEGACY_API_SERVICE_NAME) or not (
        len(labels) == 1 or "svc" in labels[1:]
    ):
        return url
    local = urlsplit(state["api_url"])
    return urlunsplit((local.scheme, local.netloc, parts.path, parts.query, ""))


def upload_warnings(config_text):
    return []


def health_checks():
    return []


def place():
    """The kubectl context and the namespace the workflow group runs in."""
    block = read_config(workflow_group_config_path()).get("kubernetes") or {}
    return {"context": current_context(), "namespace": block.get("namespace")}
