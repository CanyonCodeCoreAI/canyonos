# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
Logic for `canyonos test`: send one prompt to each workflow the workflow group running
from this folder serves, through the CanyonOS API with that workflow group's API key
when it has one, and report what each answered. It deploys nothing: run
`canyonos deploy <workflow folder>...` first.
"""

import json
import sys
import time
import urllib.error
import urllib.request

from rich.panel import Panel
from rich.text import Text

from canyonos import ui
from canyonos.auth import auth_header
from canyonos.constants import existing_config_path
from canyonos.deploy import _curl_example
from canyonos.api import (
    NoDeployError,
    answers_url,
    deployed_endpoint,
    existing_deploy,
    request_status_url,
    test_queries,
)
from canyonos.os_support import is_terminal
from canyonos.theme import GREEN, WHITE

DEFAULT_QUERY = "hello"
REQUEST_TIMEOUT = 300
SUBMIT_TIMEOUT = 30
POLL_INTERVAL = 2
# A request waiting on the person: a question, or a budget question to approve.
WAITING_STATUSES = ("input_required", "waiting_for_approval")


def _error_body(e):
    """The CanyonOS API's JSON error object; `{"error": <raw body>}` when it isn't
    one with an `error` field."""
    body = e.read().decode(errors="replace").strip()
    try:
        parsed = json.loads(body)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and parsed.get("error"):
        return parsed
    return {"error": body or f"HTTP {e.code}"}


def _send_query(url, body, headers):
    """POST a query or an answer and return the request ID the API sends back."""
    data = json.dumps(body).encode()
    req = urllib.request.Request(
        url,
        data=data,
        headers={**headers, "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=SUBMIT_TIMEOUT) as resp:
        payload = resp.read()
    try:
        return json.loads(payload)["request_id"]
    except (ValueError, KeyError, TypeError) as e:
        raise RuntimeError(
            f"The workflow accepted the request but returned an unexpected response "
            f"(no request_id): {e}"
        ) from None


def _await_result(route_url, request_id, timeout, sign):
    """Poll the status of request `request_id`, sent to the route at `route_url`, each
    call with the header `sign` returns, until it is done, errors or waits for an
    answer, or return `{"status": "timeout"}`."""
    url = request_status_url(route_url, request_id)
    deadline = time.time() + timeout
    with ui.status("Running query..."):
        while time.time() < deadline:
            request = urllib.request.Request(url, headers=sign())
            try:
                # The URL is the status URL the CanyonOS API reports, never a caller's
                # scheme, which the rule cannot see.
                # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected
                with urllib.request.urlopen(request, timeout=10) as resp:
                    data = json.loads(resp.read())
                if data.get("status") in ("done", "error", *WAITING_STATUSES):
                    return data
            except (OSError, ValueError):
                # A network blip or a malformed body while the workflow is busy; keep polling.
                pass
            time.sleep(POLL_INTERVAL)
    return {"status": "timeout"}


class _Run:
    """One `canyonos test` invocation: the phases it got through, and what they found."""

    def __init__(self, query):
        # The query given on the command line, sent to every route in place of its own.
        self.query = query
        self.started = time.monotonic()
        self.phases = []
        # The URL of each route queried so far, the query it was sent, and the result
        # of each that answered.
        self.endpoints = []
        self.queries = []
        self.results = []
        self.request_id = None
        self.answer_url = None
        self.error = None
        self.error_code = None

    def begin(self, name, title):
        """Open a phase, recorded as failed until `done` says otherwise."""
        self.phases.append({"name": name, "ok": False, "detail": None})
        ui.blank()
        ui.say(title)

    def done(self, detail=None):
        """Mark the current phase passed, with a short detail for the summary."""
        self.phases[-1].update(ok=True, detail=detail)

    def failed(self, detail):
        """Record the error on the current phase."""
        if self.phases:
            self.phases[-1]["detail"] = detail

    def elapsed(self):
        """Return seconds since the test started."""
        return round(time.monotonic() - self.started, 3)


def _parse_answer(text, kind):
    """Read one typed answer: as typed when `kind` is `str`, otherwise as JSON when it
    parses and as typed when it doesn't."""
    if kind == "str":
        return text
    try:
        return json.loads(text)
    except ValueError:
        return text


def _query(run, endpoint, workflow_group_id, timeout, queries, sign):
    """Send every route of workflow group `workflow_group_id`'s deployed endpoint a test
    query: the one given on the command line, else its workflow's in `queries`, else
    DEFAULT_QUERY, each call with the header `sign` returns. Stores each result on the
    run; raises if one errors or times out."""
    run.begin("query", "Query the workflows")
    for route in endpoint["routes"]:
        query = run.query or queries.get(route.get("workflow")) or DEFAULT_QUERY
        run.endpoints.append(route["url"])
        run.queries.append(query)
        body = {name: query for name in route["arguments"]}
        run.results.append(
            _query_route(run, route["url"], workflow_group_id, body, timeout, sign)
        )
    run.done(f"{len(run.results)} workflow(s) answered in {run.elapsed()}s")


def _type_answer(question, schema):
    """Show the workflow's `question`, ask for each key of its `schema`, which maps it
    to its Python type name, on its own line, and return the answers by key."""
    ui.say(f"The workflow asks: {json.dumps(question)}")
    body = {}
    for key, kind in schema.items():
        prompt = f"{key} ({kind}): "
        if list(schema) == ["input"]:
            prompt = "Your answer: " if kind == "str" else f"Your answer ({kind}): "
        body[key] = _parse_answer(input(prompt), kind)
    return body


def _query_route(run, url, workflow_group_id, body, timeout, sign, answer=_type_answer):
    """POST `body` to the route at `url` of workflow group `workflow_group_id`, each
    call with the header `sign` returns, answer each question the workflow asks with
    `answer(question, schema)`, and return its result; raises if it errors or times
    out, or asks a question when `workflow_group_id`, where answers go, is None."""
    ui.say(f"POST {url}  {json.dumps(body)}")

    try:
        request_id = _send_query(url, body, sign())
    except urllib.error.HTTPError as e:
        detail = _error_body(e)["error"]
        if e.code == 403:
            raise RuntimeError(
                f"Workflow query was refused: {detail}. "
                "Run `canyonos status` to check the deploy."
            ) from None
        raise RuntimeError(f"Workflow query failed: {detail}") from None
    except OSError as e:
        raise RuntimeError(f"Could not reach the workflow at {url}: {e}") from None

    run.request_id = request_id
    data = _await_result(url, request_id, timeout, sign)
    while data.get("status") in WAITING_STATUSES:
        if workflow_group_id is None:
            raise RuntimeError(
                f"The workflow at {url} asks a question, but its workflow group is not "
                "recorded here, so there is nowhere known to send the answer."
            )
        answer_url = answers_url(url, workflow_group_id, request_id)
        asked = data["question"]
        schema = asked["input_schema"]
        # Quiet means --json, which can't show the question; with no terminal, no one can type.
        if ui.console.quiet or not is_terminal(sys.stdin):
            run.answer_url = answer_url
            example = {key: f"<{kind}>" for key, kind in schema.items()}
            raise RuntimeError(
                f"The workflow asks {json.dumps(asked['question'])}, but `canyonos test` can "
                "only take an answer typed in a terminal, without --json. The deploy stays "
                f"up, so answer request {request_id} with: "
                f"{_curl_example(answer_url, example, bool(sign()))}"
            )
        body = answer(asked["question"], schema)
        try:
            _send_query(answer_url, body, sign())
        except urllib.error.HTTPError as e:
            raise RuntimeError(
                f"Could not send the answer to {answer_url}: {_error_body(e)['error']}"
            ) from None
        except OSError as e:
            raise RuntimeError(
                f"Could not send the answer to {answer_url}: {e}"
            ) from None
        data = _await_result(url, request_id, timeout, sign)
    status = data.get("status")
    if status == "error":
        raise RuntimeError(data.get("error") or "the workflow returned an error.")
    if status != "done":
        raise RuntimeError(f"The workflow did not finish within {timeout}s.")
    return data.get("result")


def _run_test(run, timeout=REQUEST_TIMEOUT):
    """Query each workflow of the workflow group this command acts on through the
    CanyonOS API, with its API key when it has one."""
    existing_config_path()
    existing = existing_deploy()
    if existing is None:
        raise NoDeployError(
            "No workflow group of this folder is running. Run it from one of the "
            "workflow group's folders, or pick it with `canyonos context --set-group`."
        )
    _query(
        run,
        deployed_endpoint(existing),
        existing["workflow_group_id"],
        timeout,
        test_queries(existing),
        auth_header,
    )


# ------------------------------------------------------------------ #
#  Output                                                             #
# ------------------------------------------------------------------ #


def _summary_body(run):
    """Build the text of the `canyonos test` results panel: what ran, and the result."""
    body = Text()
    for index, (url, query) in enumerate(zip(run.endpoints, run.queries)):
        if index:
            body.append("\n")
        body.append("Endpoint   ", "dim")
        body.append(url, WHITE)
        body.append("\nInput      ", "dim")
        body.append(query, WHITE)
    body.append("\nElapsed    ", "dim")
    body.append(f"{run.elapsed()}s", WHITE)

    body.append("\n")
    for phase in run.phases:
        body.append("\n")
        body.append("✓ " if phase["ok"] else "✗ ", GREEN if phase["ok"] else "bold red")
        body.append(f"{phase['name']:<16}", WHITE)
        # The failing phase's detail is the error, spelled out below in full.
        body.append(phase["detail"] if phase["ok"] else "", "dim")

    body.append("\n\n")
    if run.error is None:
        for index, (url, result) in enumerate(zip(run.endpoints, run.results)):
            if index:
                body.append("\n\n")
            body.append("Output     ", "dim")
            if len(run.results) > 1:
                body.append(f"{url}\n", "dim")
            body.append(json.dumps(result, indent=2), WHITE)
    else:
        body.append(run.error, "bold red")
    return body


def _print_summary(run):
    """Show the pass/fail results panel in the terminal when `canyonos test` ends."""
    passed = run.error is None
    ui.blank()
    ui.panel(
        Panel(
            _summary_body(run),
            title=f"[bold {GREEN}]Test passed[/]"
            if passed
            else "[bold red]Test failed[/]",
            title_align="left",
            border_style=GREEN if passed else "red",
            padding=(1, 4),
        )
    )
    ui.blank()


def _payload(run):
    return {
        "ok": run.error is None,
        "code": None if run.error is None else (run.error_code or "failed"),
        "query": run.query,
        "elapsed_s": run.elapsed(),
        "phases": run.phases,
        "results": [
            {"url": url, "query": query, "result": result}
            for url, query, result in zip(run.endpoints, run.queries, run.results)
        ],
        "request_id": run.request_id,
        "answer_url": run.answer_url,
        "error": run.error,
    }


def run_test(prompt=None, as_json=False, timeout=REQUEST_TIMEOUT):
    """Run `canyonos test`: query each workflow of the running workflow group with its
    API key, report the results, and return the exit code."""
    run = _Run(prompt)
    ui.set_quiet(as_json)

    try:
        failure_code = 1
        try:
            _run_test(run, timeout=timeout)
        except KeyboardInterrupt:
            run.error = "cancelled by user"
        except EOFError:
            run.error = (
                "The workflow asked a question, but there is no terminal to answer it."
            )
        except RuntimeError as e:
            # Every phase raises RuntimeError with a message fit for the terminal and `--json`.
            run.error = str(e)
            run.error_code = getattr(e, "error_code", None)
            failure_code = getattr(e, "exit_code", 1)

        if run.error is not None:
            run.failed(run.error)

        if as_json:
            print(json.dumps(_payload(run), indent=2))
        else:
            _print_summary(run)

        return 0 if run.error is None else failure_code
    finally:
        ui.set_quiet(False)
