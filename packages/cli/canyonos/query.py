# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
Logic for `canyonos query`: send one prompt to each workflow of the running workflow
group, or a JSON body to one route, through the CanyonOS API with its API key if any,
and report the answers. It deploys nothing: run `canyonos deploy` first.
"""

import json
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from rich.console import Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from canyonos import ui
from canyonos.auth import auth_header
from canyonos.constants import existing_config_path
from canyonos.deploy import _curl_example
from canyonos.errors import CommandError
from canyonos.api import (
    NoDeployError,
    answers_url,
    await_request,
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
        raise CommandError(
            f"The workflow accepted the request but returned an unexpected response "
            f"(no request_id): {e}"
        ) from None


def _await_result(route_url, request_id, timeout, sign):
    """Wait, reading its status with `sign()`'s header, until request `request_id` to
    `route_url` is done, errors or waits for an answer; `{"status": "timeout"}` after
    `timeout` seconds. Raises ApiError on an HTTP error `await_request` won't retry."""
    with ui.status("Running query..."):
        return await_request(
            request_status_url(route_url, request_id),
            sign,
            ("done", "error", *WAITING_STATUSES),
            timeout,
        )


class _Run:
    """One `canyonos query` invocation: the phases it got through, and what they found."""

    def __init__(self, query, route=None):
        # The query given on the command line, sent to every route in place of its own.
        self.query = query
        # The JSON body given on the command line, sent whole, and the route to query.
        self.body = None
        self.route = route
        self.started = time.monotonic()
        self.phases = []
        # Per route queried: its URL, the query sent, and the result once it answered.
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
        """Return seconds since the query started."""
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


def _named(routes, wanted):
    """The routes `wanted` names: its URL, `<workflow>/<agent>/<method>`,
    `<agent>/<method>` or `<method>`."""
    if wanted.startswith(("http://", "https://")):
        place = urlsplit(wanted)[2:4]
        return [r for r in routes if urlsplit(r["url"])[2:4] == place]
    parts = wanted.strip("/").split("/")
    return [r for r in routes if _route_path(r).split("/")[-len(parts) :] == parts]


def _route_path(route):
    return f"{route['workflow']}/{route['agent']}/{route['method']}"


def _routes_to_query(run, routes):
    """Every one of `routes`, or the one `run.route` names. Raises when that names none
    or several, and when a JSON body, which fits one route, could go to several."""
    if run.route is None and (run.body is None or len(routes) == 1):
        return routes
    named = routes if run.route is None else _named(routes, run.route)
    if len(named) == 1:
        return named
    listed = ", ".join(_route_path(route) for route in named or routes)
    if not named:
        raise CommandError(
            f"--route {run.route} names no route; there are: {listed}", "not_found"
        )
    raise CommandError(
        f"Several routes could take this; pick one with --route: {listed}", "ambiguous"
    )


def _query(run, endpoint, workflow_group_id, timeout, queries, sign):
    """Send the routes `_routes_to_query` gives the JSON body, else a query: the command
    line's, else the workflow's in `queries`, else DEFAULT_QUERY, each with `sign()`'s
    header. Stores each result on the run; raises if one errors or times out."""
    run.begin("query", "Query the workflows")
    for route in _routes_to_query(run, endpoint["routes"]):
        if run.body is None:
            query = run.query or queries.get(route.get("workflow")) or DEFAULT_QUERY
            body = {name: query for name in route["arguments"]}
        else:
            query, body = json.dumps(run.body), run.body
        run.endpoints.append(route["url"])
        run.queries.append(query)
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
    """POST `body` to the route at `url` with `sign()`'s header, answer each question
    the workflow asks with `answer(question, schema)`, and return its result. Raises on
    error or timeout, or on a question when `workflow_group_id` is None."""
    ui.say(f"POST {url}  {json.dumps(body)}")

    try:
        request_id = _send_query(url, body, sign())
    except urllib.error.HTTPError as e:
        detail = _error_body(e)["error"]
        if e.code == 403:
            raise CommandError(
                f"Workflow query was refused: {detail}. "
                "Run `canyonos status` to check the deploy."
            ) from None
        raise CommandError(f"Workflow query failed: {detail}") from None
    except OSError as e:
        raise CommandError(
            f"Could not reach the workflow at {url}: {e}. Run `canyonos status` to "
            "check the deploy.",
            "unreachable",
        ) from None

    run.request_id = request_id
    data = _await_result(url, request_id, timeout, sign)
    while data.get("status") in WAITING_STATUSES:
        if workflow_group_id is None:
            raise CommandError(
                f"The workflow at {url} asks a question, but its workflow group is not "
                "recorded here, so there is nowhere known to send the answer."
            )
        answer_url = answers_url(url, workflow_group_id, request_id)
        asked = data["question"]
        schema = asked["input_schema"]
        if ui.console.quiet or not is_terminal(sys.stdin):
            run.answer_url = answer_url
            example = {key: f"<{kind}>" for key, kind in schema.items()}
            raise CommandError(
                f"The workflow asks {json.dumps(asked['question'])}, but `canyonos query` can "
                "only take an answer typed in a terminal, without --json. The deploy stays "
                f"up, so answer request {request_id} with: "
                f"{_curl_example(answer_url, example, bool(sign()))}",
                "needs_terminal",
            )
        body = answer(asked["question"], schema)
        try:
            _send_query(answer_url, body, sign())
        except urllib.error.HTTPError as e:
            raise CommandError(
                f"Could not send the answer to {answer_url}: {_error_body(e)['error']}"
            ) from None
        except OSError as e:
            raise CommandError(
                f"Could not send the answer to {answer_url}: {e}. Run `canyonos "
                "status` to check the deploy.",
                "unreachable",
            ) from None
        data = _await_result(url, request_id, timeout, sign)
    status = data.get("status")
    if status == "error":
        raise CommandError(data.get("error") or "the workflow returned an error.")
    if status != "done":
        raise CommandError(f"The workflow did not finish within {timeout}s.")
    return data.get("result")


def _run_query(run, timeout=REQUEST_TIMEOUT):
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


def _fields(rows):
    """Return `rows`, each a label and its value as Text, as a grid that starts every
    line of a value, wrapped ones too, in the same column."""
    grid = Table.grid(padding=(0, 3, 0, 0))
    grid.add_column(style="dim", min_width=len("Endpoint"), no_wrap=True)
    grid.add_column(overflow="fold")
    for row in rows:
        grid.add_row(*row)
    return grid


def _summary_body(run):
    """Build the content of the `canyonos query` results panel: what ran, and the
    result."""
    sent = []
    for url, query in zip(run.endpoints, run.queries):
        sent += [("Endpoint", Text(url, WHITE)), ("Input", Text(query, WHITE))]
    sent.append(("Elapsed", Text(f"{run.elapsed()}s", WHITE)))

    phases = Text()
    for phase in run.phases:
        phases.append("\n")
        phases.append(
            "✓ " if phase["ok"] else "✗ ", GREEN if phase["ok"] else "bold red"
        )
        phases.append(f"{phase['name']:<16}", WHITE)
        # The failing phase's detail is the error, spelled out below in full.
        phases.append(phase["detail"] if phase["ok"] else "", "dim")
    phases.append("\n")

    if run.error is not None:
        return Group(_fields(sent), phases, Text(run.error, "bold red"))
    answered = []
    for url, result in zip(run.endpoints, run.results):
        output = Text(json.dumps(result, indent=2), WHITE)
        if len(run.results) > 1:
            output = Text(f"{url}\n", "dim").append_text(output)
        if answered:
            answered.append(("", Text()))
        answered.append(("Output", output))
    return Group(_fields(sent), phases, _fields(answered))


def _print_summary(run):
    """Show the pass/fail results panel in the terminal when `canyonos query` ends."""
    passed = run.error is None
    ui.blank()
    ui.panel(
        Panel(
            _summary_body(run),
            title=f"[bold {GREEN}]Query answered[/]"
            if passed
            else "[bold red]Query failed[/]",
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


def _parse_body(text):
    try:
        body = json.loads(text)
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise CommandError(
            "--body takes a JSON object. Quote it whole, for example: "
            """canyonos query --body '{"query": "hello"}'""",
            "invalid_input",
        )
    return body


def run_query(
    prompt=None, body=None, route=None, as_json=False, timeout=REQUEST_TIMEOUT
):
    """Run `canyonos query`: send the workflows of the running workflow group `prompt`,
    or the JSON object `body` to one route, with the group's API key, report the
    results, and return the exit code."""
    run = _Run(prompt, route=route)
    ui.set_quiet(as_json)

    try:
        failure_code = 1
        try:
            if body is not None:
                run.body = _parse_body(body)
            _run_query(run, timeout=timeout)
        except KeyboardInterrupt:
            run.error = "cancelled by user"
        except EOFError:
            run.error = (
                "The workflow asked a question, but there is no terminal to answer it."
            )
        except CommandError as e:
            run.error = str(e)
            run.error_code = e.error_code
            failure_code = e.exit_code

        if run.error is not None:
            run.failed(run.error)

        if as_json:
            ui.write(json.dumps(_payload(run), indent=2) + "\n")
        else:
            _print_summary(run)

        return 0 if run.error is None else failure_code
    finally:
        ui.set_quiet(False)
