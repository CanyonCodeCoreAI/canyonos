# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`run_python` for agent code, imported as `canyonos_sandbox`: create sandboxes, run
Python in them, and destroy them through the sandbox manager `canyonos deploy` starts
when `workflow_group.yaml` has a `sandbox:` section. See SANDBOX_DESIGN.md."""

import json
import urllib.error
import urllib.request

# The sandbox manager's name on the workflow group's Docker network and its port.
# Keep in sync with sandbox_manager.py and the CLI's canyonos/deployment.py.
SANDBOX_MANAGER_URL = "http://canyonos-sandbox-manager:8700"
# How long the manager may take beyond the snippet's own timeout.
CALL_OVERHEAD_SECONDS = 30


class SandboxError(RuntimeError):
    """The sandbox manager could not be reached or refused the request."""


def create_sandbox() -> str:
    """Create a sandbox and return its id. Files a run writes stay for the next run."""
    return _call("POST", "/sandboxes")["sandbox_id"]


def destroy_sandbox(sandbox_id: str) -> None:
    _call("DELETE", f"/sandboxes/{sandbox_id}")


def run_python(
    source: str, sandbox_id: str | None = None, *, timeout_s: float = 5
) -> dict:
    """Run `source` in the sandbox `sandbox_id` and return its `stdout`, `stderr`,
    `exit_code` and `timed_out`. Without `sandbox_id`, run it in a new sandbox that is
    destroyed afterwards."""
    if sandbox_id is None:
        sandbox_id = create_sandbox()
        try:
            return run_python(source, sandbox_id, timeout_s=timeout_s)
        finally:
            destroy_sandbox(sandbox_id)
    return _call(
        "POST",
        f"/sandboxes/{sandbox_id}/run",
        {"source": source, "timeout_s": timeout_s},
        timeout=timeout_s + CALL_OVERHEAD_SECONDS,
    )


def _call(
    method: str, path: str, body: dict | None = None, timeout: float = 360
) -> dict:
    request = urllib.request.Request(
        SANDBOX_MANAGER_URL + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")
        raise SandboxError(
            f"The sandbox manager answered {error.code}: {detail}"
        ) from None
    except OSError as error:
        raise SandboxError(
            f"Could not reach the sandbox manager ({error}); is `sandbox:` set in "
            "workflow_group.yaml?"
        ) from None
