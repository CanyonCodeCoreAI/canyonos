# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The Kubernetes target: the CLI's way into the cluster `kubectl` points at. Every
command reaches the cluster's CanyonOS API through a port-forward, signed in with the
user's kubectl login, workflow calls included, and `serve` and `deploy` forward the
dashboard to this machine. See `canyonos.targets` for what each interface name answers;
the kubectl helpers here also serve `canyonos cluster` and `canyonos provision`.
"""

import contextlib
import json
import os
import subprocess
import threading
from urllib.parse import urlsplit, urlunsplit

import yaml

from canyonos import env, records, ui
from canyonos.constants import deployment_config_path, read_config
from canyonos.deployment import deployment_name
from canyonos.forwards import DASHBOARD, close_forward, forward_port, open_forward
from canyonos.api import delete_workflow_group
from canyonos.routers import tell_routers

# Where the chart installs the cluster's CanyonOS API (the dashboard's, with the web app
# beside it): its dashboard.namespace default.
DASHBOARD_NAMESPACE = "canyonos-dashboard"
API_FORWARD = "api"
API_SERVICE_NAME = "canyonos-dashboard-api"
API_SERVICE = f"svc/{API_SERVICE_NAME}"
API_PORT = 8080
DASHBOARD_SERVICE = "svc/canyonos-dashboard-web"
DASHBOARD_PORT = 8080
# Where this machine's forwards look for a free port first: the ports Docker's API and
# dashboard take here.
LOCAL_API_PORT = 8080
LOCAL_DASHBOARD_PORT = 8081
# The `kubernetes:` block `deploy --target kubernetes` gives a workflow group without
# one: the local cluster `canyonos cluster up` makes, and its registry. Its own namespace,
# apart from those the platform's local stack deploys orgs' workflows to on the same k3d
# cluster (`<org>-<6 hex>`).
LOCAL_KUBERNETES = {"namespace": "canyonos-local-dev", "registry": "localhost:5001"}
# The cluster-admin ServiceAccount the CLI signs in as on a cluster it made.
ADMIN_ACCOUNT = "canyonos-admin"
# The fix when the cluster has no CanyonOS API there, or an older chart's.
UPGRADE_CHART = (
    "Upgrade the CanyonOS operator chart: this CLI needs the CanyonOS API it installs"
)
# kubectl's options that take the next argument as their value, left out of the step a
# failure names.
_VALUED_OPTIONS = {
    "--context", "-n", "--namespace", "-o", "--output", "-p", "--patch", "-f",
    "--filename", "--type", "-l", "--selector", "-c", "--container", "--kubeconfig",
}  # fmt: skip


class CanyonOSMissingError(RuntimeError):
    """The cluster has no CanyonOS API: CanyonOS isn't installed there, or an older chart
    without it is. `--json` names it `canyonos_missing`."""

    error_code = "canyonos_missing"


def describe_kubectl(args):
    """The kubectl step `args` take, as a failure names it: its words without the options,
    such as `rollout status deployment/metrics-server`."""
    words, value_next = [], False
    for arg in args:
        if value_next:
            value_next = False
        elif arg in _VALUED_OPTIONS:
            value_next = True
        elif not arg.startswith("-"):
            words.append(arg)
    return " ".join(words[:3]) or " ".join(args[:3])


# The cluster's dashboard is every workflow group's, and each one's routes take its key.
KUBERNETES_DASHBOARD_KEY = (
    "The cluster's dashboard is shared by every workflow group: each one's workflows "
    "open with that workflow group's own API key (`canyonos deploy --api-key` sets it)."
)


def kubectl(args, *, input_text=None, check=True, timeout=120):
    """Run kubectl with the current context and return the finished process. It gets
    `input_text` as its input, else none: never this process's own stdin, which may be
    a channel such as the MCP server's (on Windows a child given a pipe another thread
    is reading from can hang)."""
    try:
        result = subprocess.run(
            ["kubectl", *args],
            **(
                {"input": input_text}
                if input_text is not None
                else {"stdin": subprocess.DEVNULL}
            ),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError:
        raise RuntimeError(
            "kubectl is not installed or not on PATH: https://kubernetes.io/docs/tasks/tools/"
        ) from None
    if check and result.returncode:
        raise RuntimeError(
            f"kubectl {describe_kubectl(args)} failed: "
            f"{(result.stderr or result.stdout).strip()}"
        )
    return result


def sign_in_as_admin_account(user):
    """Give the cluster of the current context an admin ServiceAccount, and have the
    kubeconfig user `user` sign in with its token, which canyonos can send and which
    lasts ten years, in place of the credentials the cluster was made with."""
    account = {
        "apiVersion": "v1",
        "kind": "ServiceAccount",
        "metadata": {"name": ADMIN_ACCOUNT, "namespace": "kube-system"},
    }
    binding = {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "ClusterRoleBinding",
        "metadata": {"name": ADMIN_ACCOUNT},
        "roleRef": {
            "apiGroup": "rbac.authorization.k8s.io",
            "kind": "ClusterRole",
            "name": "cluster-admin",
        },
        "subjects": [{"kind": "ServiceAccount", **account["metadata"]}],
    }
    kubectl(["apply", "-f", "-"], input_text=yaml.safe_dump_all([account, binding]))
    token = kubectl(
        ["-n", "kube-system", "create", "token", ADMIN_ACCOUNT, "--duration=87600h"]
    ).stdout.strip()
    kubectl(["config", "delete-user", user])
    kubectl(["config", "set-credentials", user, f"--token={token}"])


def current_context():
    """The kubectl context commands use, or None when there is none."""
    found = kubectl(["config", "current-context"], check=False)
    if found.returncode:
        return None
    return found.stdout.strip() or None


def _exec_plugin_token(plugin):
    """Run the kubeconfig's login plugin `plugin` as kubectl does and return the token
    it prints, or None when it gives a client certificate instead."""
    info = {
        "apiVersion": plugin["apiVersion"],
        "kind": "ExecCredential",
        "spec": {"interactive": False},
    }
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
    if result.returncode:
        raise RuntimeError(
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
        raise RuntimeError(
            f"Could not read the token file the current kubectl context names, {path}: "
            f"{error.strerror}"
        ) from None


def state():
    """This folder's workflow group as `canyonos.api` takes it on Kubernetes: the local
    URL of a forward to the cluster's CanyonOS API (the chart's
    `canyonos-dashboard-api`), its workflow_group_id, and the user's kubectl login, a
    token, a token file (a pod's ServiceAccount) or a token from its login plugin, in
    the headers every request sends, and what `canyonos.api` says of this API and how
    long it waits for it to stop a deploy."""
    user = json.loads(
        kubectl(["config", "view", "--raw", "--minify", "-o", "json"]).stdout
    )["users"][0]["user"]
    token = user.get("token")
    if not token and user.get("tokenFile"):
        token = _token_file_token(user["tokenFile"])
    if not token and "exec" in user:
        token = _exec_plugin_token(user["exec"])
    if not token:
        raise RuntimeError(
            "The current kubectl context signs in without a token (with a client "
            "certificate, say), and canyonos can only send the cluster a token. Switch "
            "to a context that signs in with a token, a token file or a login plugin: "
            "kubectl config use-context <name>"
        )
    try:
        port = open_forward(
            API_FORWARD,
            DASHBOARD_NAMESPACE,
            API_SERVICE,
            API_PORT,
            LOCAL_API_PORT,
            context=current_context(),
            shared=True,
        )
    except RuntimeError as error:
        # An older chart has no CanyonOS API there, unless its dashboard was installed.
        if "(NotFound)" not in str(error):
            raise
        raise CanyonOSMissingError(
            f"CanyonOS isn't installed on the cluster {current_context() or ''}: it has "
            f"no {API_SERVICE} in {DASHBOARD_NAMESPACE}. {UPGRADE_CHART} (canyonos "
            f"cluster up, on a local cluster). ({error})"
        ) from None
    return {
        "api_url": f"http://127.0.0.1:{port}",
        "workflow_group_id": read_config(deployment_config_path()).get(
            "workflow_group_id"
        ),
        "api_headers": {"Authorization": f"Bearer {token}"},
        "api_name": "the cluster's API",
        "older_api_fix": UPGRADE_CHART,
        "other_release": (
            "The cluster's CanyonOS API runs",
            f"Upgrade the CanyonOS operator chart to {env.VERSION}.",
        ),
        # Longer than the API's wait of up to 15 minutes for the operator to stop it.
        "clean_timeout": 905,
    }


def add_default_settings(config):
    if not config.get("kubernetes"):
        config["kubernetes"] = dict(LOCAL_KUBERNETES)


def ensure_ready():
    pass


def bring_up(key, banner):
    """Register the workflow group with each router its workflows name, at the cluster
    API's in-cluster address, which a router in the cluster reads it through."""
    tell_routers(
        "/register",
        api_url=f"http://{API_SERVICE_NAME}.{DASHBOARD_NAMESPACE}.svc:{API_PORT}",
    )


def dashboard_running():
    """True: the cluster's dashboard runs there, whether or not it is forwarded here."""
    return True


def start_dashboard_in_background():
    pass


def stop(refs, from_folder):
    """`from_folder`, which spares Docker's stop the failure of a workflow group that
    isn't deployed, changes nothing here: the cluster's API's answer stands."""
    return _delete_each(refs)


def clean(refs):
    return _delete_each(refs)


def _delete_each(refs):
    """Run `canyonos stop` or `canyonos clean` on Kubernetes: delete this folder's
    workflow group, or each one `refs` names, from its record. A failure raises, or
    with several names is reported and the next goes on. True once each is deleted."""
    names = [records.resolve(ref) for ref in refs]
    ui.json_result["workflow_groups"] = names or [deployment_name()]
    here, ok = os.getcwd(), True
    for name in names or [None]:
        if name:
            records.enter(name)
        try:
            _delete()
        except RuntimeError as error:
            if len(names) < 2:
                raise
            ui.fail(error)
            ok = False
        finally:
            os.chdir(here)
    return ok


def _delete():
    """Unregister this folder's workflow group from each router its workflows name,
    delete it through the cluster's CanyonOS API, then close the forwards into the
    cluster, also when that fails."""
    name = deployment_name()
    try:
        tell_routers("/unregister")
        with ui.status(f"Stopping {name} (agents drain first)..."):
            delete_workflow_group(state())
        ui.ok(f"Stopped {name}")
    finally:
        # Also when the cluster can't be reached: the forwards would retry until then.
        close_forward(API_FORWARD)
        close_forward(DASHBOARD)


def serve(port=None):
    """Run `canyonos serve` on Kubernetes: keep the cluster's dashboard on
    127.0.0.1 here through a port-forward in the background, on `port`, else the
    project's `dashboard_port`, else 8081 or the next free one, until `canyonos stop`.
    Only who may port-forward into its namespace can open it, and each workflow group's
    workflows there open with that workflow group's API key. Returns the exit code."""
    ui.hint(KUBERNETES_DASHBOARD_KEY)
    port = _forward_dashboard(port)
    ui.ok(f"Dashboard: http://127.0.0.1:{port} (until canyonos stop)")
    return 0


def open_dashboard():
    return f"http://127.0.0.1:{_forward_dashboard()}", None


def start_dashboard():
    return open_dashboard()[0]


def dashboard_url():
    """The cluster's dashboard, once `canyonos serve` or `dashboard` forwarded it here."""
    port = forward_port(DASHBOARD)
    return f"http://127.0.0.1:{port}" if port else None


def _forward_dashboard(port=None):
    """Forward the cluster's dashboard as `canyonos serve` does; returns the local port."""
    found = kubectl(["get", DASHBOARD_SERVICE, "-n", DASHBOARD_NAMESPACE], check=False)
    if found.returncode:
        raise RuntimeError(
            f"No CanyonOS dashboard you can reach in namespace {DASHBOARD_NAMESPACE}: "
            "it is not installed (the operator's chart installs it unless "
            "dashboard.enabled=false; see docs/guides/KUBERNETES.md) or you may not "
            "open it there "
            f"({found.stderr.strip()})"
        )
    if port is None:
        port = read_config(deployment_config_path()).get("dashboard_port")
    return open_forward(
        DASHBOARD,
        DASHBOARD_NAMESPACE,
        DASHBOARD_SERVICE,
        DASHBOARD_PORT,
        port or LOCAL_DASHBOARD_PORT,
        context=current_context(),
        fixed=bool(port),
        shared=True,
    )


def local_api_url(url, api_url):
    """`url`, one the cluster's CanyonOS API reports, as reached from here: on `api_url`,
    this machine's forward to the API, when it names the API's in-cluster Service,
    which only the cluster resolves; as it is otherwise, such as at an Ingress."""
    parts = urlsplit(url)
    labels = (parts.hostname or "").split(".")
    if labels[0] != API_SERVICE_NAME or not (len(labels) == 1 or "svc" in labels[1:]):
        return url
    local = urlsplit(api_url)
    return urlunsplit((local.scheme, local.netloc, parts.path, parts.query, ""))


class PortForward:
    """A port-forward to a Service on one local port, started again when kubectl ends it
    (it does when its connection to the pod drops, as on a busy laptop, or the pod is
    replaced), so a long request can be polled to the end; until close(). `context`
    pins the kubectl context."""

    def __init__(self, namespace, port, service, remote_port, context=None):
        self.namespace, self.port = namespace, port
        self.service, self.remote_port, self.context = service, remote_port, context
        self._closed = threading.Event()
        # Every kubectl started and not seen to end, under the lock: close() ends them
        # all, also one a restart is still starting, so none outlives the forward.
        self._lock, self._started = threading.Lock(), []
        self._process = self._start()
        threading.Thread(target=self._keep_up, daemon=True).start()

    def _start(self):
        context = ["--context", self.context] if self.context else []
        with self._lock:
            if self._closed.is_set():
                raise RuntimeError("the forward is closed")
            process = subprocess.Popen(
                ["kubectl", *context, "port-forward", "-n", self.namespace,
                 self.service, f"{self.port}:{self.remote_port}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                # Started from a forward's detached process on Windows, kubectl would
                # otherwise open a console window of its own.
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )  # fmt: skip
            self._started = [p for p in self._started if p.poll() is None]
            self._started.append(process)
        line = process.stdout.readline()
        # Not just the address: "Unable to listen on port N" names it too.
        if not line.startswith(f"Forwarding from 127.0.0.1:{self.port} "):
            process.terminate()
            raise RuntimeError(
                f"Could not reach {self.service} in {self.namespace}: "
                f"{line.strip() or 'kubectl port-forward stopped'}"
            )
        # kubectl writes a line per connection: read them, or a long poll fills the pipe.
        threading.Thread(target=process.stdout.read, daemon=True).start()
        return process

    def _keep_up(self):
        while not self._closed.wait(1):
            if self._process.poll() is not None and not self._closed.is_set():
                with contextlib.suppress(RuntimeError, OSError):
                    self._process = self._start()

    @property
    def pid(self):
        """The pid of the kubectl forwarding now."""
        return self._process.pid

    def close(self):
        with self._lock:
            self._closed.set()
            for process in self._started:
                process.terminate()
        # So the port is free once close() returns.
        for process in self._started:
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=5)


def upload_warnings(config_text):
    return []


def doctor_before_deploy():
    ui.say("No workflow group running -- run `canyonos deploy <workflow folder>...`")
    return True


def doctor_after_deploy():
    return []


def place():
    """The kubectl context and the namespace the workflow group runs in."""
    block = read_config(deployment_config_path()).get("kubernetes") or {}
    return {"context": current_context(), "namespace": block.get("namespace")}
