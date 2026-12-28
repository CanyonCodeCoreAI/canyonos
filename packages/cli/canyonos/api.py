# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Calls to the CanyonOS API's `/v1/workflow-groups` routes and the request status
route `await_request` polls. On Docker each call sends this machine's deploy key, which
opens every workflow group's routes and alone can create one."""

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from canyonos import env, workflow_group
from canyonos.auth import api_key_path, bearer_header
from canyonos.errors import CommandError
from canyonos.init import load_state

REQUEST_TIMEOUT_SECONDS = 60
STATUS_TIMEOUT_SECONDS = 5
API_STOP_TIMEOUT_SECONDS = 255
CLEAN_REQUEST_TIMEOUT_SECONDS = API_STOP_TIMEOUT_SECONDS + 15
# Longer than the SSH timeout of one log read on a replica's machine.
LOGS_REQUEST_TIMEOUT_SECONDS = 200
# The API stores a registration without reaching the workflow group's Redis.
REGISTRATION_TIMEOUT_SECONDS = 10
# How long a just-started API may take to migrate its database.
READY_TIMEOUT_SECONDS = 60
READY_POLL_SECONDS = 1
REQUEST_STATUS_POLL_SECONDS = 2
REQUEST_STATUS_READ_TIMEOUT_SECONDS = 10
# A restarting proxy's 502 and 504, and the API's 503 while its database is not ready.
REQUEST_STATUS_RETRIED_HTTP_CODES = (502, 503, 504)

PREFIX = "/v1/workflow-groups"
ERROR_PREFIX = "workflow_groups."
UNKNOWN_WORKFLOW_GROUP = "unknown_workflow_group"
# Errors from an older API elsewhere: no /v1 routes, or ones needing Docker or a key.
OLDER_API_ERRORS = {
    404: (None, "not_found"),
    503: ("docker.disabled",),
    401: ("auth.control_key_unset",),
}

API_KEY_REFUSALS = (
    "auth.missing_key",
    "auth.invalid_key",
)
DATABASE_UNAVAILABLE = "database.unavailable"

_docker_url = None


class ApiError(CommandError):
    """A failed CanyonOS API request: a printable message, the HTTP `status` (None when
    unreachable), its error `code` without the `workflow_groups.` prefix and, for a
    rejected workflow, its `findings` and `warnings`."""

    def __init__(self, message, status=None, code=None, findings=(), warnings=()):
        super().__init__(message)
        self.status = status
        self.code = code
        self.findings = findings
        self.warnings = warnings

    @property
    def error_code(self):
        """The code `--json` reports for this failure."""
        return self.code


class NoDeployError(CommandError):
    """No deploy of this workflow group is running; `canyonos` exits with 3."""

    exit_code = 3
    error_code = "no_deploy"


def docker_api_url():
    """Where the CanyonOS API answers on this machine: the port its running container
    publishes, else the one it starts on next."""
    global _docker_url
    if _docker_url is None:
        from canyonos.stack import running_api_port, service_ports

        _docker_url = f"http://127.0.0.1:{running_api_port() or service_ports()['api']}"
    return _docker_url


def forget_api_url():
    """Find the CanyonOS API again on the next call, after it was started or moved."""
    global _docker_url
    _docker_url = None


def _api_elsewhere(state):
    """Whether `state`'s workflow group is reached through a CanyonOS API that is not
    this machine's."""
    return bool(state and "api_url" in state)


def docker_api_headers():
    """The headers every call to this machine's CanyonOS API sends: its deploy key."""
    from canyonos.stack import deploy_key

    return bearer_header(deploy_key())


def _connection(state):
    """The base URL and headers a call about `state`'s workflow group goes to: the
    API elsewhere that `state` names, else this machine's with its deploy key; this
    machine's when `state` is None."""
    if _api_elsewhere(state):
        return state["api_url"], state["api_headers"]
    return docker_api_url(), docker_api_headers()


def error_detail(body, status):
    text = body.decode(errors="replace").strip()
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("checks"), dict):
        failing = [
            f"{name} {state}"
            for name, state in parsed["checks"].items()
            if state not in ("ok", "disabled")
        ]
        text = ", ".join(failing) or "not ready"
        parsed = None
    if not isinstance(parsed, dict) or not parsed.get("error"):
        return {
            "error": text or f"HTTP {status}",
            "code": None,
            "findings": (),
            "warnings": (),
        }
    return {
        "error": parsed.get("message") or str(parsed["error"]),
        "code": str(parsed["error"]).removeprefix(ERROR_PREFIX),
        "findings": parsed.get("findings") or (),
        "warnings": parsed.get("warnings") or (),
    }


def _database_hint(state):
    """What to do about the API's database being down: on this machine, `canyonos
    serve` starts it again; "" for an API elsewhere, whose database is not here."""
    if _api_elsewhere(state):
        return ""
    return " If it stays down, run `canyonos serve`, which starts it again."


def _next_step(state, code):
    """What to do about the API refusing a call with `code`, as a sentence to add to
    its message; "" when there is nothing to add."""
    if _api_elsewhere(state):
        return ""
    if code in API_KEY_REFUSALS:
        return (
            f" This workflow group's API key is in {api_key_path()}; "
            "`canyonos deploy --api-key <key>` sets it. `canyonos serve --restart` "
            "restarts the CanyonOS API with this machine's deploy key."
        )
    if code == DATABASE_UNAVAILABLE:
        return _database_hint(state)
    return ""


def _open(state, method, path, action, data=None, headers=None, timeout=None):
    """Send `method` to `path` of the API `state`'s workflow group is reached at and
    return the open response; any failure is raised as `ApiError`, with what to do
    next when the API names a fix this machine has."""
    base_url, auth = _connection(state)
    request = urllib.request.Request(
        f"{base_url}{path}",
        data=data,
        headers={**auth, **(headers or {})},
        method=method,
    )
    try:
        return urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as e:
        detail = error_detail(e.read(), e.code)
        message = detail["error"]
        if _api_elsewhere(state) and detail["code"] in OLDER_API_ERRORS.get(e.code, ()):
            message = (
                f"{state['older_api_fix']} ({state['api_name']} answered: {message})"
            )
        next_step = _next_step(state, detail["code"])
        if next_step:
            message = f"{message.rstrip('.')}.{next_step}"
        raise ApiError(
            f"{action} failed: {message}",
            status=e.code,
            code=detail["code"],
            findings=detail["findings"],
            warnings=detail["warnings"],
        ) from None
    except TimeoutError:
        raise ApiError(
            f"{action} failed: the CanyonOS API at {base_url} did not answer within "
            f"{timeout}s. Check it with `canyonos status`, then try again.",
            code="unreachable",
        ) from None
    except OSError as e:
        reason = getattr(e, "reason", e)
        hint = (
            "Check it with `canyonos status`, then try again."
            if _api_elsewhere(state)
            else "Run `canyonos deploy` or `canyonos serve` to start it."
        )
        raise ApiError(
            f"Could not reach the CanyonOS API at {base_url}: {reason}. {hint}",
            code="unreachable",
        ) from None


def _request(
    state,
    method,
    path,
    action,
    body=None,
    timeout=REQUEST_TIMEOUT_SECONDS,
    archive=None,
):
    """Call the API with `body` as JSON, or the open file `archive` as a gzip upload,
    and return its JSON answer as a dict; any failure is raised as `ApiError`."""
    data, headers = None, {}
    if body is not None:
        data, headers = json.dumps(body).encode(), {"Content-Type": "application/json"}
    elif archive is not None:
        # Without a length, urllib sends a file chunked.
        data = archive
        headers = {
            "Content-Type": "application/gzip",
            "Content-Length": str(os.fstat(archive.fileno()).st_size),
        }
    with _open(state, method, path, action, data, headers, timeout) as response:
        try:
            answer = json.loads(response.read())
        except (OSError, ValueError):
            answer = None
    if not isinstance(answer, dict):
        raise ApiError(
            f"{action} failed: the CanyonOS API returned an invalid response"
        )
    return answer


def _quoted(name):
    return urllib.parse.quote(name, safe="")


def _group_path(state, route=""):
    """The path of `state`'s workflow group, with `route` under it."""
    return f"{PREFIX}/{_quoted(state['workflow_group_id'])}{route}"


def require_state():
    """Recorded container state; raise NoDeployError when there is none. On Docker the
    CanyonOS API is started when it is down, so the command can ask it."""
    try:
        state = load_state()
    except FileNotFoundError:
        raise NoDeployError(
            "No workflow group is running. Run `canyonos deploy <workflow folder>...` "
            "first."
        ) from None
    start_api_for(state)
    return state


def start_api_for(state):
    """Start this machine's CanyonOS API when it is down; a start that fails is left for
    the next request to report."""
    if _api_elsewhere(state):
        return
    # Imported here: serve imports this module.
    from canyonos.serve import start_api_if_down

    start_api_if_down(state)


def existing_deploy():
    """The running deploy's state if one is already up, else None."""
    try:
        state = load_state()
    except FileNotFoundError:
        return None
    start_api_for(state)
    if is_running(workflow_group_status(state)):
        return state
    return None


def is_running(status):
    """Whether the deploy a status answer describes runs; False for None."""
    return bool(status and status.get("running"))


def list_workflow_groups(state=None):
    """Return the workflow groups the API holds or finds a Global Controller of, each
    with its `workflow_group_id` and `name`; this machine's API without `state`.
    Raises ApiError on failure."""
    return _request(state, "GET", PREFIX, "List workflow groups")["workflow_groups"]


def _wait_until_ready(state=None):
    """Wait up to READY_TIMEOUT_SECONDS for the API's `/v1/readyz`, which waits on its
    database. Raises ApiError when it is still not ready."""
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    while True:
        try:
            _open(
                state,
                "GET",
                "/v1/readyz",
                "Readiness check",
                timeout=STATUS_TIMEOUT_SECONDS,
            ).close()
            return
        except ApiError as e:
            if e.status == 404:
                return
            if time.monotonic() >= deadline:
                # A 503 is `/v1/readyz` waiting on the database.
                answer = str(e)
                if e.status == 503:
                    answer = f"{answer.rstrip('.')}.{_database_hint(state)}"
                raise ApiError(
                    f"The CanyonOS API at {_connection(state)[0]} was not ready within "
                    f"{READY_TIMEOUT_SECONDS}s. {answer}",
                    status=e.status,
                    code=e.code,
                ) from None
        time.sleep(READY_POLL_SECONDS)


def probe(state=None):
    """Wait until the API is ready, then check that it answers `/v1`, so a command
    fails at once, naming the fix, when it runs an older image without these routes.
    Raises ApiError."""
    _wait_until_ready(state)
    try:
        list_workflow_groups(state)
    except ApiError as e:
        if e.status != 404:
            raise
        raise ApiError(
            f"The CanyonOS API at {_connection(state)[0]} has no {PREFIX} routes: it "
            f"runs an older image than this CLI ({env.api_image}). In a checkout, build "
            "it with `bun run canyonos:dev` and retry with `cli-dev` in that shell, "
            "or point CANYONOS_API_IMAGE at an image built from this checkout.",
            status=404,
            code=e.code,
        ) from None


def wait_for_router_listing(state, key):
    """Give the cluster's API ten minutes to list the group for the router's key."""
    if not _api_elsewhere(state):
        return True
    # Replace the kubectl token even when the workflow group has no key.
    headers = {"Authorization": f"Bearer {key}" if key else ""}
    workflow_group_id = state["workflow_group_id"]
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        try:
            with _open(
                state,
                "GET",
                "/v1/workflows",
                "List workflows",
                headers=headers,
                timeout=STATUS_TIMEOUT_SECONDS,
            ) as response:
                workflows = json.load(response)
            if any(
                workflow["workflow_group_id"] == workflow_group_id
                for workflow in workflows
            ):
                return True
        except (ApiError, OSError, ValueError):
            pass
        time.sleep(5)
    return False


def put_workflow_group(state, config, env_text, workflows=None, api_key_hash=None):
    """Upload the group's name, `workflow_group.yaml` and `.env` text; the API drops
    uploaded workflows not in `workflows` and keeps `api_key_hash` (SHA-256, "" for
    none) as its key. Returns the new generation and the upload's warnings."""
    body = {
        "name": workflow_group.folder_name(),
        "config": config,
        "env": env_text,
        "workflows": workflows,
        "api_key_hash": api_key_hash,
    }
    return _request(state, "PUT", _group_path(state), "Sync", body)


def put_workflow(state, workflow_id, archive):
    """Upload `archive`, an open gzip tar of the workflow's folder, as that workflow's
    files in the Global Controller's workspace; return the new generation and warnings.
    Raises ApiError, with `canyonos validate`'s `findings` for a broken contract."""
    return _request(
        state,
        "PUT",
        _group_path(state, f"/workflows/{_quoted(workflow_id)}"),
        "Sync",
        archive=archive,
    )


def put_registration(state, registration):
    """Register the workflow group with the CanyonOS API: `registration` names each
    workflow by workflow_id and the Global Controller's Redis, which the API reads them
    from. Returns each `{workflow_id, name}` under `workflows`; raises ApiError."""
    return _request(
        state,
        "PUT",
        _group_path(state, "/registration"),
        "Registration",
        registration,
        timeout=REGISTRATION_TIMEOUT_SECONDS,
    )


def delete_workflow_group(state):
    """Stop the workflow group's deploy and remove every upload, waiting until the deploy
    has stopped: what removes the replicas and Redis it started. Raises ApiError on
    failure."""
    return _request(
        state,
        "DELETE",
        _group_path(state),
        "Stop",
        timeout=state["clean_timeout"]
        if _api_elsewhere(state)
        else CLEAN_REQUEST_TIMEOUT_SECONDS,
    )


def workflow_group_status(state):
    """The workflow group's status (deploy running, phase, progress, verdict, endpoint,
    agents, last apply); None for a group the API doesn't know. Raises ApiError when the
    API can't say, or outside development for another release's Global Controller."""
    try:
        status = _request(
            state,
            "GET",
            _group_path(state),
            "Read deploy status",
            timeout=STATUS_TIMEOUT_SECONDS,
        )
    except ApiError as e:
        if e.code == UNKNOWN_WORKFLOW_GROUP:
            return None
        raise
    version = status.get("version")
    # A checkout's CLI runs whatever core image it is pointed at.
    # A Global Controller that has not reported yet has no version to compare.
    if not env.is_development and version is not None and version != env.VERSION:
        if _api_elsewhere(state):
            runs, fix = state["other_release"]
        else:
            runs = "This workflow group's Global Controller runs"
            fix = (
                f"Run `canyonos deploy <workflow folder>...` to restart it on "
                f"{env.VERSION}."
            )
        raise ApiError(
            f"{runs} CanyonOS {version or 'an older release'} and this CLI is "
            f"{env.VERSION}. {fix}",
            code="version_mismatch",
        )
    return status


def deploy_status(state):
    """`workflow_group_status` for a caller that polls: None also when the API can't be
    reached or read, which the poll counts as a miss. Still raises ApiError for a
    Global Controller of another release."""
    try:
        return workflow_group_status(state)
    except ApiError as e:
        if e.code == "version_mismatch":
            raise
        return None


def deployed_endpoint(state):
    """Return the running deploy's endpoint as the CanyonOS API reports it, reachable
    from here (`reachable_endpoint`); raise ApiError when the deploy has none yet."""
    status = workflow_group_status(state) or {}
    endpoint = status.get("endpoint")
    if endpoint is None:
        # The API names why it could not read the endpoint, e.g. its Redis refused it.
        reasons = "".join(f" {error}." for error in status.get("errors") or [])
        raise ApiError(
            f"The running deploy has no endpoint yet.{reasons} Run `canyonos status` "
            "to see when it is up."
        )
    return reachable_endpoint(state, endpoint)


def reachable_endpoint(state, endpoint):
    """`endpoint` with every URL reachable from here: on Kubernetes, URLs naming the
    cluster's in-cluster API Service point at this machine's forward to it."""
    # Imported here: the targets import this module.
    from canyonos.targets import target

    where = target()

    def reachable(url):
        return where.reachable_url(url, state)

    return {
        **endpoint,
        "routes": [
            {**route, "url": reachable(route["url"])} for route in endpoint["routes"]
        ],
        "webhooks": [
            {**webhook, "url": reachable(webhook["url"])}
            for webhook in endpoint["webhooks"]
        ],
        "status_url": reachable(endpoint["status_url"]),
    }


def api_base(url):
    """The base URL of the CanyonOS API in `url`, a route's URL or the `status_url` it
    reports: `url` without its last path segment and its query."""
    parts = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path.rsplit("/", 1)[0], "", "")
    )


def request_status_url(route_url, request_id):
    """Where the status of request `request_id`, sent to the route at `route_url`, is
    read."""
    return f"{api_base(route_url)}/status/{request_id}"


def await_request(status_url, sign, until, timeout):
    """Poll the request status at `status_url`, signed by `sign()`, until its status is
    in `until` and return that answer, or `{"status": "timeout"}` after `timeout`
    seconds. An HTTP error not in REQUEST_STATUS_RETRIED_HTTP_CODES raises ApiError."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        request = urllib.request.Request(status_url, headers=sign())
        try:
            # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected  # noqa: ERA001
            with urllib.request.urlopen(
                request, timeout=REQUEST_STATUS_READ_TIMEOUT_SECONDS
            ) as answer:
                data = json.loads(answer.read())
            if data.get("status") in until:
                return data
        except urllib.error.HTTPError as e:
            if e.code not in REQUEST_STATUS_RETRIED_HTTP_CODES:
                detail = error_detail(e.read(), e.code)["error"]
                raise ApiError(
                    f"Could not read the request's status at {status_url}: {detail}",
                    status=e.code,
                ) from None
        except (OSError, ValueError):
            # A network blip or half-written body; only the deadline stops the polling.
            pass
        time.sleep(REQUEST_STATUS_POLL_SECONDS)
    return {"status": "timeout"}


def answers_url(route_url, workflow_group_id, request_id):
    """Where an answer to a question of request `request_id`, sent to the route at
    `route_url` of workflow group `workflow_group_id`, is posted; `?question=<id>`
    names the question, else the oldest one waiting is answered."""
    workflow_id = urllib.parse.urlsplit(route_url).path.rsplit("/", 1)[1]
    return (
        f"{api_base(route_url)}{PREFIX}/{_quoted(workflow_group_id)}/workflows/"
        f"{workflow_id}/requests/{request_id}/answers"
    )


def uploaded_workflows(state, action="Read workflows"):
    """The workflows uploaded to the workflow group; raise ApiError when the API can't
    say."""
    return _request(state, "GET", _group_path(state, "/workflows"), action, timeout=10)[
        "workflows"
    ]


def test_queries(state):
    """Return the query each uploaded workflow ships in its `config/test_query.txt`, by
    workflow, leaving out a workflow with none; raise ApiError when the API can't
    say."""
    workflows = uploaded_workflows(state, "Read test queries")
    return {
        workflow["name"]: workflow["test_query"]
        for workflow in workflows
        if workflow["test_query"]
    }


def deploy_health(state):
    """Return the health of the running deploy for `canyonos status`: `ok`, and under
    `checks` each part of it with its `name`, `ok`, `detail` and `fix`; raise ApiError
    when the API can't say, including when no deploy runs."""
    return _request(state, "GET", _group_path(state, "/health"), "Health check")


def rotate_redis_password(state):
    """Ask for new Redis passwords for the running deploy; return the rotation it
    started (`requested`, `state`, `message`). Raises ApiError when refused: on an
    external Redis, while a rotation runs, or when the deploy isn't running."""
    return _request(
        state, "POST", _group_path(state, "/redis-password/rotate"), "Rotate"
    )


def controller_log(state, tail="all", follow=False):
    """Yield the deploy's own output from its Global Controller log, line by line: its
    last `tail` lines, then with `follow` each new one until the deploy exits. Raises
    ApiError when the log can't be read."""
    query = urllib.parse.urlencode({"tail": tail, "follow": str(follow).lower()})
    response = _open(
        state,
        "GET",
        _group_path(state, f"/logs/controller?{query}"),
        "Read the Global Controller log",
        # A deploy can print nothing for minutes, so a followed log has no timeout.
        timeout=None if follow else REQUEST_TIMEOUT_SECONDS,
    )
    try:
        with response:
            for line in response:
                yield line.decode(errors="replace")
    except OSError as e:
        raise ApiError(f"Could not read the Global Controller log: {e}") from None


def deployed_logs(state, agent_id, tail):
    """The last `tail` lines of each running replica of agent `agent_id` (or of that
    one replica) and the stored last lines of its stopped replicas, keyed by replica ID.
    Raises ApiError when the API can't say, naming the agents when it is neither."""
    query = urllib.parse.urlencode({"tail": tail})
    answer = _request(
        state,
        "GET",
        _group_path(state, f"/logs/agents/{_quoted(agent_id)}?{query}"),
        "Read logs",
        timeout=LOGS_REQUEST_TIMEOUT_SECONDS,
    )
    return answer["logs"], answer.get("stopped") or {}
