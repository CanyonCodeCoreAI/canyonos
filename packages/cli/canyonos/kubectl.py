# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""kubectl on the current context, for the Kubernetes target, `canyonos cluster` and
`canyonos provision`: one command, a port-forward kept up, and the admin sign-in."""

import contextlib
import subprocess
import threading

import yaml

from canyonos.errors import CommandError

# The cluster-admin ServiceAccount the CLI signs in as on a cluster it made.
ADMIN_ACCOUNT = "canyonos-admin"
# kubectl's options that take the next argument as their value, left out of the step a
# failure names.
_VALUED_OPTIONS = {
    "--context", "-n", "--namespace", "-o", "--output", "-p", "--patch", "-f",
    "--filename", "--type", "-l", "--selector", "-c", "--container", "--kubeconfig",
}  # fmt: skip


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
        raise CommandError(
            "kubectl is not installed or not on PATH: https://kubernetes.io/docs/tasks/tools/"
        ) from None
    if check and result.returncode:
        raise CommandError(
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
