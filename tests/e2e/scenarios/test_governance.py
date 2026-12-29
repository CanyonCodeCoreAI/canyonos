# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The governance rules on examples/pr_review, with real agents and a call to the
fake Bedrock: the deploy seeds `governance.yaml` as written, a required agent going
down refuses its dependents (an inner call, then the endpoint's root call with a 403
that `/status` repeats), a scaling policy leaves a stopped agent stopped, the query
passes again once it is back, spend under the threshold leaves ReviewAgent's model
alone, over it switches the model (recording the request's cost), a call that might
take a request past its `_context.max_cost` asks the person who sent it whether to
go on, or, as its workflow's on_max_cost says, stops or switches the model, over a
deny rule refuses the agent, over a pause rule its LLM call asks the person who sent
the request whether to go on, a config reload seeds the file's new agents without
touching the rules edited in Redis, a reload leaves a stopped agent stopped, and a
crash-looping replica counts as down.

Rules and stops are written straight to the controller's Redis, as the CanyonOS API
does. Spend is the cost of a span the cases store in the API's database, which the API
adds up and publishes to that Redis. BEDROCK_SWITCH_MODEL_ID names the model the spend
rule switches to. The cases are steps on one deploy: once one fails, the
rest are skipped."""

import copy
import json
import os
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pytest
import redis
import yaml
from canyonos_core.llm_gateway.budget import MAX_COST_PER_REQUEST_KEY
from canyonos_core.llm_gateway.routing import REFRESH_SECONDS as GATEWAY_REFRESH
from canyonos_shared.redis_keys import ON_MAX_COST_KEY

from ..conftest import secrets_of
from ..harness import (
    Endpoint,
    answer,
    canyonos,
    deployed_endpoint,
    finished,
    http,
    manifest,
    poll,
    run_sql,
    workflow_dir,
    workflow_group_id,
    workflow_group_redis,
    workflow_config_dir,
    stage,
    submit,
    stop_workflow_group,
)
from ..workflows import load_check, load_workflow

pytestmark = pytest.mark.steps

DEFAULT_SWITCH_MODEL = "meta.llama3-8b-instruct-v1:0"
REQUEST_TIMEOUT = 300
DEPLOY_TIMEOUT = 1800
UP_TIMEOUT = 120
REMOVAL_TIMEOUT = 60
SYNC_TIMEOUT = 300
RELOAD_TIMEOUT = 60
CRASH_TIMEOUT = 180
# The CanyonOS API publishes spend every minute, unless a deploy of this run started it
# (harness.API_TICK_MS).
SPEND_TIMEOUT = 90
# Added to the slowest reader's refresh period: the Redis round trip of its next read.
REFRESH_MARGIN = 2
# How far the controller container's clock may lag the host's when it stamps `since`.
CLOCK_SKEW = 5
# The PR every case sends, held here rather than read from workflow.yaml, whose query
# the cases of other checks may reshape; TEXT_QUERY is the title-then-diff text
# Workflow.review parses when `canyonos query` sends it, as config/test_query.txt has it.
QUERY = {"title": "Add retry", "diff": "+def retry(): ..."}
TEXT_QUERY = f"{QUERY['title']}\n{QUERY['diff']}"
SINCE_FORMAT = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z"
# Staged with a fixed workflow_id, so the workflow's name and its agents' names are known.
FOLDER = "pr_review"
WORKFLOW_ID = "0b5e7d2a-9c41-4f6e-8a3b-1d2c3e4f5a6b"
NAME = f"{FOLDER}-{WORKFLOW_ID[:8]}"
RUNNER = f"{NAME}.TestRunnerAgent"
REVIEWER = f"{NAME}.ReviewAgent"
MERGER = f"{NAME}.MergeAgent"
WORKFLOW = f"{NAME}.Workflow"
CONFIG_KEY = "governance:config"
SPEND_KEY = "governance:spend"
UP_KEY = "routing_table:up"
REPLICAS_KEY = "routing_table:replicas"
DESIRED_KEY = f"agent:{RUNNER}:desired_replicas"
STOPPED_KEY = "agents:stopped"
SCALING_KEY = "scaling:config"
# min_replicas would bring a stopped agent back; the thresholds never change a running one.
SCALING_POLICY = {
    "min_replicas": 1,
    "max_replicas": 2,
    "metric": "queue_length_total",
    "scale_up_above": 100,
    "scale_down_below": 50,
}
# Against governance.yaml's $5 switch rule: under it, over it, then a deny rule above both.
SPEND_UNDER = 4
SPEND_OVER = 6
DENY_RULE = {"above_usd": 7, "action": {"kind": "deny"}}
SPEND_OVER_DENY = 8
PAUSE_RULE = {"above_usd": 7, "action": {"kind": "pause"}}


@dataclass
class Governed:
    """The deployed pr_review workflow, its workflow group and workflow folders, its
    Redis, the rules the deploy seeded, and what the cases learn from each other."""

    dir: Path
    workflow_dir: Path
    endpoint: Endpoint
    store: redis.Redis
    switch_model: str
    poll_interval: float
    deployed_at: float
    seed_raw: str | bytes | None
    seed: dict | None
    baseline_model: str = ""


def _parse_rules(raw: str | bytes | None) -> dict | None:
    """The `agents` of a stored governance document, or None when it has none."""
    try:
        document = json.loads(raw or "{}")
    except ValueError:
        return None
    agents = document.get("agents") if isinstance(document, dict) else None
    return agents if isinstance(agents, dict) and agents else None


def _seeded(governed: Governed) -> dict:
    """A copy of the rules the deploy seeded, to edit and write back."""
    assert governed.seed is not None, (
        f"the deploy left no readable rules in {CONFIG_KEY}: {governed.seed_raw!r}"
    )
    return copy.deepcopy(governed.seed)


def _write_rules(store, agents: dict) -> None:
    store.set(CONFIG_KEY, json.dumps({"agents": agents}))


def _stored_rules(store) -> dict:
    return _parse_rules(store.get(CONFIG_KEY)) or {}


def _rules_naming(store, agent: str) -> dict | None:
    """The stored rules once they have an entry for `agent`, else None."""
    agents = _stored_rules(store)
    return agents if agent in agents else None


def _settle(governed: Governed) -> None:
    """Wait for a Redis edit to reach every reader: each Local Controller re-reads the
    rules once per poll_interval (its metrics loop) and the LLM gateway once per
    REFRESH_SECONDS (llm_gateway/routing.py)."""
    time.sleep(max(governed.poll_interval, GATEWAY_REFRESH) + REFRESH_MARGIN)


def _spend(recorder, governed: Governed, usd: float) -> None:
    """Make `usd` the cost of a stored ReviewAgent span, then wait until the CanyonOS API
    published it, on top of the real calls' tiny costs, and every reader read it."""
    now = time.time_ns()
    attributes = {
        "canyonos.workflow_group.id": workflow_group_id(governed.dir),
        "canyonos.workflow.id": WORKFLOW_ID,
        "gen_ai.usage.cost": usd,
    }
    run_sql(
        recorder,
        "insert into otel_spans (span_id, trace_id, name, start_time_unix_nano,"
        " end_time_unix_nano, attributes) values"
        f" ('e2e-spend', 'e2e-spend', '{REVIEWER}.review', {now}, {now},"
        f" '{json.dumps(attributes)}')"
        " on conflict (span_id) do update set attributes = excluded.attributes"
        " returning span_id",
    )

    def published():
        spend = json.loads(governed.store.get(SPEND_KEY) or "{}")
        return spend.get(REVIEWER) == pytest.approx(usd, abs=0.5)

    poll(published, timeout=SPEND_TIMEOUT, interval=1, what=f"${usd} in {SPEND_KEY}")
    _settle(governed)


def _routes(store) -> str:
    routes = store.hget(REPLICAS_KEY, RUNNER)
    assert routes, f"{REPLICAS_KEY} has no {RUNNER} entry"
    return routes


def _runner_up(store) -> bool:
    """A replica record exists while the container still boots; the reconciler puts
    the agent in routing_table:up, which governance reads, once a replica reports
    healthy with a fresh heartbeat."""
    return bool(store.sismember(UP_KEY, RUNNER))


def _runner_statuses(store) -> list:
    """What each TestRunnerAgent replica last reported about itself, by address."""
    return [
        store.get(f"controller:{address}:status")
        for address in json.loads(_routes(store))
    ]


def _stop_runner(governed: Governed) -> None:
    """Stop TestRunnerAgent, as a stop through the CanyonOS API does, and wait until the
    reconciler removed its replica and counts it down, then until every Local
    Controller has re-read the rules."""
    store = governed.store
    store.sadd(STOPPED_KEY, RUNNER)
    poll(
        lambda: _routes(store) == "[]",
        timeout=REMOVAL_TIMEOUT,
        interval=2,
        what=f"{RUNNER} to leave the routing table",
    )
    poll(
        lambda: not _runner_up(store),
        timeout=REMOVAL_TIMEOUT,
        interval=1,
        what=f"{RUNNER} to leave {UP_KEY}",
    )
    _settle(governed)


@contextmanager
def _keep_futures(store, request_id):
    """Hold off cleanup while a case reads the request's live Redis records."""
    with store.lock(f"request:{request_id}:cleanup_lock", timeout=REQUEST_TIMEOUT + 60):
        yield


def _calls(store, request_id):
    """The hash of each future `request_id` made, by future id, with its log stream's
    entries as `logs`, a JSON array."""
    calls = {}
    for future in store.smembers(f"request:{request_id}:futures"):
        record = store.hgetall(f"future:{future}")
        entries = store.xrange(f"future:{future}:logs")
        record["logs"] = "[" + ",".join(fields["e"] for _, fields in entries) + "]"
        calls[future] = record
    return calls


def _send(recorder, governed: Governed) -> tuple[str, dict, dict]:
    request_id = submit(recorder, governed.endpoint, QUERY)
    with _keep_futures(governed.store, request_id):
        status = finished(
            recorder, governed.endpoint, request_id, timeout=REQUEST_TIMEOUT
        )
        calls = _calls(governed.store, request_id)
    return request_id, status, calls


def _call(calls: dict, request_id: str, agent: str, method: str | None = None) -> dict:
    """The hash of the call `request_id` made to `agent.method`, or of `agent`'s root
    call when `method` is None, from the futures `_send` kept."""
    for record in calls.values():
        if record.get("service") != agent:
            continue
        if method is None and not record.get("parent"):
            return record
        if method is not None and record.get("method") == method:
            return record
    raise AssertionError(
        f"request {request_id} has no future for {agent}{f'.{method}' if method else ''}"
    )


def _question(recorder, governed: Governed, request_id: str) -> dict:
    """The question `request_id` waits on, once it waits on one."""
    url = f"{governed.endpoint.url}/status/{request_id}"

    def asked():
        status = http(recorder, "GET", url, headers=governed.endpoint.headers).json()
        return (
            status.get("question")
            if status["status"] == "waiting_for_approval"
            else None
        )

    return poll(asked, timeout=REQUEST_TIMEOUT, interval=1, what=f"{request_id} to ask")


def _error_name(calls: dict, request_id: str, agent: str, method: str) -> str:
    return _call(calls, request_id, agent, method).get("error_name") or ""


def _review_model(calls: dict, request_id: str) -> str:
    """The model the gateway sent ReviewAgent.review's LLM call to, as its future
    recorded it."""
    return (
        _call(calls, request_id, REVIEWER, "review").get("gen_ai.request.model") or ""
    )


def _expect_refusal(status: dict, name: str) -> None:
    """A refusal keeps its wording up to the root call: the error text starts with
    the refusing rule's name."""
    assert status["status"] == "error", status
    assert (status.get("error") or "").startswith(f"{name}: "), status


def _expect_real_review(check, status: dict) -> None:
    assert status["status"] == "done", status
    problems = list(check.problems(status["result"]))
    assert not problems, problems


def _epoch(since: str) -> float:
    return datetime.fromisoformat(since.replace("Z", "+00:00")).timestamp()


@pytest.fixture(scope="module")
def check():
    return load_check(load_workflow("pr_review"))


@pytest.fixture(scope="module")
def governed(recorder, images, tmp_path_factory):
    """pr_review staged with the AWS keys from the environment and deployed without
    the dashboard; the deploy returns only once the reconciler counts every agent up,
    so the cases start right away, as a user's first query would. Stopped afterwards,
    whatever the cases did to it."""
    workflow = load_workflow("pr_review")
    switch_model = os.environ.get("BEDROCK_SWITCH_MODEL_ID") or DEFAULT_SWITCH_MODEL
    directory = stage(
        recorder,
        workflow,
        tmp_path_factory.mktemp("governance"),
        {**secrets_of(workflow), "BEDROCK_SWITCH_MODEL_ID": switch_model},
    )
    folder = workflow_dir(directory)
    group_config = directory / "workflow_group.yaml"
    settings = yaml.safe_load(group_config.read_text())
    settings["workflows"] = {NAME: {"workflow_id": WORKFLOW_ID, "path": FOLDER}}
    group_config.write_text(yaml.safe_dump(settings))
    # Not deployed yet, so no record: the workflow's name is the one set above.
    agents = {f"{NAME}.{spec['name']}" for spec in manifest(folder)["agents"]}
    deployed_at = time.time()
    try:
        canyonos(
            recorder,
            ["deploy", str(folder), "--serve", "false"],
            cwd=directory,
            timeout=DEPLOY_TIMEOUT,
        )
        store = workflow_group_redis(recorder, directory)
        # Else a call to MergeAgent, which requires TestRunnerAgent, is refused with
        # DependencyDown.
        not_up = agents - store.smembers(UP_KEY)
        assert not not_up, f"the deploy returned with {sorted(not_up)} not in {UP_KEY}"
        seed_raw = store.get(CONFIG_KEY)
        yield Governed(
            dir=directory,
            workflow_dir=folder,
            endpoint=deployed_endpoint(recorder, directory),
            store=store,
            switch_model=switch_model,
            poll_interval=float(settings.get("poll_interval", 5)),
            deployed_at=deployed_at,
            seed_raw=seed_raw,
            seed=_parse_rules(seed_raw),
        )
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
    assert stop is None or stop.code == 0, stop.output[-2000:]


def test_the_query_passes_with_every_requirement_up(recorder, governed, check):
    """The positive control, through `canyonos query` with no query, which sends the
    example's own test query, the PR in the text form Workflow.review parses: with
    TestRunnerAgent up MergeAgent is admitted and the whole pipeline answers, the tests
    having read the title and the diff. It runs as soon as the deploy returns, with no
    wait for the Local Controllers to re-read which agents are up, as a user's first
    query would."""
    call = canyonos(
        recorder,
        ["query", "--json", "--timeout", str(REQUEST_TIMEOUT)],
        cwd=governed.dir,
        timeout=REQUEST_TIMEOUT + 120,
        check=False,
    )
    report = call.json()
    assert not (report["error"] or "").startswith("DependencyDown"), (
        "refused although every agent is in routing_table:up: a Local Controller "
        f"still holds the snapshot from before the deploy finished\n{call.stdout}"
    )
    assert call.code == 0 and report["error"] is None, call.output[-3000:]
    assert report["results"][0]["query"] == TEXT_QUERY, report["results"][0]
    problems = list(check.problems(report["results"][0]["result"]))
    assert not problems, problems
    assert report["results"][0]["result"]["tests"]["passed"] is True, report["results"][
        0
    ]["result"]["tests"]


def test_deploy_seeds_the_rules_from_governance_yaml(governed):
    """Every rule of the staged governance.yaml, as written, with its placeholder
    expanded from the workflow's .env, every agent named as the workflow group names it,
    and ReviewAgent's spend counted since the deploy."""
    agents = _seeded(governed)
    path = workflow_config_dir(governed.workflow_dir) / "governance.yaml"
    from_yaml = yaml.safe_load(path.read_text())["agents"]
    assert set(agents) == {f"{NAME}.{name}" for name in from_yaml}, agents
    requires = [f"{NAME}.{name}" for name in from_yaml["MergeAgent"]["requires"]]
    assert agents[MERGER] == {"requires": requires}, agents[MERGER]
    rule = from_yaml["ReviewAgent"]["spend"]["rules"][0]
    assert rule["action"]["model"] == "${BEDROCK_SWITCH_MODEL_ID}", rule
    expected = {
        "above_usd": rule["above_usd"],
        "action": {"kind": "switch_model", "model": governed.switch_model},
    }
    spend = agents[REVIEWER]["spend"]
    assert spend["rules"] == [expected], spend
    since = spend.get("since")
    assert isinstance(since, str) and re.fullmatch(SINCE_FORMAT, since), spend
    assert governed.deployed_at - CLOCK_SKEW <= _epoch(since) <= time.time(), (
        f"since {since} is not between the deploy and now"
    )


def test_a_stopped_requirement_refuses_its_dependent(recorder, governed):
    """Without the rule the request would fail too, once TestRunnerAgent.run finds
    no replica (NoRunningReplica). The rule changes what fails and how: MergeAgent.merge
    is refused before it is queued, and that refusal is the request's error."""
    _stop_runner(governed)
    request_id, status, calls = _send(recorder, governed)
    _expect_refusal(status, "DependencyDown")
    assert f"{MERGER} requires {RUNNER}" in status["error"], status
    assert _error_name(calls, request_id, MERGER, "merge") == "DependencyDown"


def test_a_root_call_whose_requirement_is_down_gets_a_403(recorder, governed):
    """The endpoint contract (docs/guides/RUNTIME_CONTRACT.md#endpoint): a refused root call is
    never queued, POST answers 403 with the request id and the refusal, and GET
    /status for that id reports the same error."""
    agents = _seeded(governed)
    agents[WORKFLOW] = {"requires": [RUNNER]}
    _write_rules(governed.store, agents)
    _settle(governed)
    url = f"{governed.endpoint.url}/{governed.endpoint.route}"
    call = http(
        recorder,
        "POST",
        url,
        json={governed.endpoint.argument: QUERY},
        headers=governed.endpoint.headers,
        check=False,
    )
    assert call.code == 403, call.output
    refusal = call.json()
    assert refusal.get("error_name") == "DependencyDown", call.output
    assert refusal.get("error", "").startswith(
        f"DependencyDown: {WORKFLOW} requires {RUNNER}"
    ), call.output
    status_url = f"{governed.endpoint.url}/status/{refusal['request_id']}"
    status = http(recorder, "GET", status_url, headers=governed.endpoint.headers).json()
    assert status["status"] == "error", status
    assert status["error"] == refusal["error"], status

    cli = canyonos(
        recorder,
        ["query", TEXT_QUERY, "--json", "--timeout", str(REQUEST_TIMEOUT)],
        cwd=governed.dir,
        timeout=REQUEST_TIMEOUT + 120,
        check=False,
    )
    report = cli.json()
    assert cli.code != 0, cli.output[-3000:]
    assert report["error"] == (
        f"Workflow query was refused: {refusal['error']}. "
        "Run `canyonos status` to check the deploy."
    ), cli.output[-3000:]


def test_a_scaling_policy_leaves_a_stopped_agent_stopped(governed):
    """TestRunnerAgent is still stopped: a policy whose min_replicas is above its 0
    replicas must not bring it back."""
    store = governed.store
    original = store.get(SCALING_KEY)
    store.set(SCALING_KEY, json.dumps({"workflows": {NAME: SCALING_POLICY}}))
    try:
        time.sleep(3 * governed.poll_interval)
        assert store.get(DESIRED_KEY) == "0", store.get(DESIRED_KEY)
        assert _routes(store) == "[]", _routes(store)
    finally:
        if original is None:
            store.delete(SCALING_KEY)
        else:
            store.set(SCALING_KEY, original)


def test_the_query_succeeds_once_the_requirement_is_back(recorder, governed, check):
    """With Workflow still requiring TestRunnerAgent, starting the agent again is
    what admits the root call again; the rule is lifted only after the request.
    The model the review ran on is the baseline the spend cases compare with."""
    store = governed.store
    store.srem(STOPPED_KEY, RUNNER)
    poll(
        lambda: _runner_up(store),
        timeout=UP_TIMEOUT,
        interval=2,
        what=f"{RUNNER} to be up",
    )
    _settle(governed)
    request_id, status, calls = _send(recorder, governed)
    _write_rules(store, _seeded(governed))
    _expect_real_review(check, status)
    governed.baseline_model = _review_model(calls, request_id)
    assert governed.baseline_model, "ReviewAgent.review's future records no model"


def test_spend_over_the_threshold_switches_the_model(recorder, governed, check):
    """Spend under the $5 rule leaves the review on its own model; over it, the
    gateway sends the call to BEDROCK_SWITCH_MODEL_ID."""
    store = governed.store
    assert governed.baseline_model, "the previous case recorded no baseline model"
    assert governed.baseline_model != governed.switch_model, (
        f"BEDROCK_MODEL_ID and BEDROCK_SWITCH_MODEL_ID are both "
        f"{governed.switch_model}: a switch would not show"
    )
    _spend(recorder, governed, SPEND_UNDER)
    request_id, status, calls = _send(recorder, governed)
    _expect_real_review(check, status)
    model = _review_model(calls, request_id)
    assert model == governed.baseline_model, f"{model} under the threshold"

    _spend(recorder, governed, SPEND_OVER)
    request_id = submit(recorder, governed.endpoint, QUERY)
    with _keep_futures(store, request_id):
        status = finished(
            recorder, governed.endpoint, request_id, timeout=REQUEST_TIMEOUT
        )
        model = _review_model(_calls(store, request_id), request_id)
        assert store.get(f"request:{request_id}:cost") is not None, "no request cost"
    _expect_real_review(check, status)
    assert model == governed.switch_model, f"{model} over the threshold"


def test_a_request_at_its_max_cost_asks_to_go_on(recorder, governed, check):
    """A request whose `_context.max_cost` is too small for ReviewAgent.review's LLM
    call asks the person who sent it before that call, instead of sending it cut
    short, and a yes that names who gave it raises the max cost to the cost so far
    plus the call's most plus the workflow's approve_amount and lets the request
    finish, the call freeing what it reserved of the max cost once it ends. The
    request's own max cost overrides the workflow's default, which a request sent
    without one gets."""
    approve_amount = 0.25
    governed.store.hset(MAX_COST_PER_REQUEST_KEY, NAME, 5)
    governed.store.hset(
        ON_MAX_COST_KEY,
        NAME,
        json.dumps({"action": "ask", "approve_amount": approve_amount}),
    )
    url = f"{governed.endpoint.url}/{governed.endpoint.route}"
    call = http(
        recorder,
        "POST",
        url,
        json={governed.endpoint.argument: QUERY, "_context": {"max_cost": 0.000001}},
        headers=governed.endpoint.headers,
    )
    assert call.code == 202, call.output
    request_id = call.json()["request_id"]
    question = _question(recorder, governed, request_id)
    expected = {
        "reason": "max_cost",
        "agent": REVIEWER,
        "max_cost": 0.000001,
        "cost": 0,
        "requested": approve_amount,
    }
    assert question["question"] == expected, question
    store = governed.store
    with _keep_futures(store, request_id):
        answer(recorder, governed.endpoint, request_id, {"approve": True})
        status = finished(
            recorder, governed.endpoint, request_id, timeout=REQUEST_TIMEOUT
        )
        logs = _call(_calls(store, request_id), request_id, REVIEWER, "review")["logs"]
        max_cost = float(store.get(f"request:{request_id}:max_cost"))
        reserved = store.hgetall(f"request:{request_id}:reserved")
        marker = f"telemetry:delivered:{request_id}"
        poll(lambda: store.exists(marker), timeout=REQUEST_TIMEOUT, what=marker)
        assert 0 < store.ttl(marker) <= 24 * 3600
    _expect_real_review(check, status)
    assert (
        f"Budget: the person who sent the request approved $0.2500 more for {REVIEWER}"
        in logs
    ), logs
    assert max_cost > expected["cost"] + approve_amount, max_cost
    assert not reserved, reserved

    request_id = submit(recorder, governed.endpoint, QUERY)
    with _keep_futures(store, request_id):
        context = json.loads(store.get(f"request:{request_id}:context"))
        assert context == {"max_cost": 5.0}, context
        finished(recorder, governed.endpoint, request_id, timeout=REQUEST_TIMEOUT)
    governed.store.hdel(MAX_COST_PER_REQUEST_KEY, NAME)
    governed.store.hdel(ON_MAX_COST_KEY, NAME)


def test_a_request_at_its_max_cost_stops_or_switches_the_model(
    recorder, governed, check
):
    """At a max cost of 0, the workflow's default here, on_max_cost `stop` refuses
    ReviewAgent.review's LLM call, and `switch_model` sends it to that model instead.
    Spend goes back under the $5 rule first, so only the max cost switches the model."""
    store = governed.store
    _spend(recorder, governed, SPEND_UNDER)
    store.hset(MAX_COST_PER_REQUEST_KEY, NAME, 0)
    store.hset(ON_MAX_COST_KEY, NAME, json.dumps({"action": "stop"}))
    request_id, status, calls = _send(recorder, governed)
    assert status["status"] == "error", status
    assert f"{REVIEWER}'s request reached its max cost of $0" in status["error"], status
    logs = _call(calls, request_id, REVIEWER, "review")["logs"]
    assert f"Budget: stopped {REVIEWER}: over its max cost" in logs, logs

    switch = {"action": "switch_model", "model": governed.switch_model}
    store.hset(ON_MAX_COST_KEY, NAME, json.dumps(switch))
    request_id, status, calls = _send(recorder, governed)
    _expect_real_review(check, status)
    record = _call(calls, request_id, REVIEWER, "review")
    assert record["gen_ai.request.model"] == governed.switch_model, record
    switched = f"Budget: switched {REVIEWER} to {governed.switch_model}"
    assert switched in record["logs"], record["logs"]
    store.hdel(MAX_COST_PER_REQUEST_KEY, NAME)
    store.hdel(ON_MAX_COST_KEY, NAME)


def test_spend_over_a_deny_threshold_refuses_the_agent(recorder, governed):
    """With both rules passed, the highest threshold decides: ReviewAgent.review is
    refused instead of switched, and the refusal reaches the root call."""
    store = governed.store
    agents = _seeded(governed)
    agents[REVIEWER]["spend"]["rules"].append(DENY_RULE)
    _write_rules(store, agents)
    _spend(recorder, governed, SPEND_OVER_DENY)
    request_id, status, calls = _send(recorder, governed)
    _expect_refusal(status, "SpendLimit")
    assert f"{REVIEWER} is over its ${DENY_RULE['above_usd']} cap" in status["error"]
    assert _error_name(calls, request_id, REVIEWER, "review") == "SpendLimit"


def test_spend_over_a_pause_threshold_asks_to_go_on(recorder, governed, check):
    """Over a pause rule, ReviewAgent.review asks the person who sent the request
    before its LLM call: a yes lets the same request finish, a no fails it. Ends with
    the deny rule stored, as the reload case expects."""
    store = governed.store
    agents = _seeded(governed)
    agents[REVIEWER]["spend"]["rules"].append(PAUSE_RULE)
    _write_rules(store, agents)
    _settle(governed)

    request_id = submit(recorder, governed.endpoint, QUERY)
    question = _question(recorder, governed, request_id)
    expected = {
        "reason": "spend_cap",
        "agent": REVIEWER,
        "cap_usd": PAUSE_RULE["above_usd"],
        "spent_usd": pytest.approx(SPEND_OVER_DENY, abs=0.5),
    }
    assert question["question"] == expected, question
    answer(recorder, governed.endpoint, request_id, {"approve": True})
    status = finished(recorder, governed.endpoint, request_id, timeout=REQUEST_TIMEOUT)
    _expect_real_review(check, status)

    request_id = submit(recorder, governed.endpoint, QUERY)
    _question(recorder, governed, request_id)
    with _keep_futures(store, request_id):
        answer(recorder, governed.endpoint, request_id, {"approve": False})
        status = finished(
            recorder, governed.endpoint, request_id, timeout=REQUEST_TIMEOUT
        )
        logs = _call(_calls(store, request_id), request_id, REVIEWER, "review")["logs"]
    assert status["status"] == "error", status
    assert f"{REVIEWER} is over its spend cap" in status["error"], status
    assert f"stopped {REVIEWER}: over its spend cap" in logs, logs

    agents[REVIEWER]["spend"]["rules"][-1] = DENY_RULE
    _write_rules(store, agents)


def test_a_reload_keeps_the_rules_edited_in_redis(recorder, governed):
    """The file seeds only the agents the stored rules lack (RUNTIME_CONTRACT.md):
    after `canyonos sync` with an edited governance.yaml, its new agent appears,
    while MergeAgent keeps its stored rule rather than the file's new one and
    ReviewAgent keeps the deny rule written to Redis. The new agent appearing is
    what shows the reload ran at all."""
    store = governed.store
    # The copy the workflow group's record keeps since the deploy, which a sync uploads.
    path = workflow_config_dir(governed.workflow_dir) / "governance.yaml"
    original = path.read_text()
    document = yaml.safe_load(original)
    document["agents"]["MergeAgent"]["requires"] = ["TestRunnerAgent", "ReviewAgent"]
    document["agents"]["Workflow"] = {"requires": ["ReviewAgent"]}
    path.write_text(yaml.safe_dump(document, sort_keys=False))
    try:
        canyonos(
            recorder,
            ["sync", str(governed.workflow_dir)],
            cwd=governed.dir,
            timeout=SYNC_TIMEOUT,
        )
        agents = poll(
            lambda: _rules_naming(store, WORKFLOW),
            timeout=RELOAD_TIMEOUT,
            interval=2,
            what=f"the reload to seed Workflow's rule into {CONFIG_KEY}",
        )
    finally:
        path.write_text(original)
    assert agents[WORKFLOW] == {"requires": [REVIEWER]}, agents
    seeded = _seeded(governed)
    assert agents[MERGER] == seeded[MERGER], agents
    expected_rules = [*seeded[REVIEWER]["spend"]["rules"], DENY_RULE]
    assert agents[REVIEWER]["spend"]["rules"] == expected_rules, agents


def test_a_crash_looping_requirement_counts_as_down(recorder, governed):
    """TestRunnerAgent is stopped first and the reload leaves it stopped, so the
    replica that starting it brings back (at its configured count) reads the new .env
    and crashes at every start, reporting `failed`. It stays routed: the agent is down
    by its health, not for want of a replica as in the stopped case. The example's
    agent crashes on TESTRUNNER_BROKEN=1."""
    store = governed.store
    _write_rules(store, _seeded(governed))
    _spend(recorder, governed, 0)
    _stop_runner(governed)
    env_path = governed.workflow_dir / ".env"
    original = env_path.read_text()
    env_path.write_text(f"{original.rstrip()}\nTESTRUNNER_BROKEN=1\n")
    try:
        canyonos(
            recorder,
            ["sync", str(governed.workflow_dir)],
            cwd=governed.dir,
            timeout=SYNC_TIMEOUT,
        )
        # `canyonos sync` returns once the Global Controller has applied the reload.
        assert store.get(DESIRED_KEY) == "0", store.get(DESIRED_KEY)
        store.srem(STOPPED_KEY, RUNNER)
        poll(
            lambda: store.get(DESIRED_KEY) == "1",
            timeout=RELOAD_TIMEOUT,
            interval=1,
            what=f"starting {RUNNER} to restore its configured replica count",
        )
        poll(
            lambda: "failed" in _runner_statuses(store),
            timeout=CRASH_TIMEOUT,
            interval=1,
            what=f"a {RUNNER} replica to report failed",
        )
        poll(
            lambda: _routes(store) != "[]" and not _runner_up(store),
            timeout=REMOVAL_TIMEOUT,
            interval=1,
            what=f"{RUNNER} routed but out of {UP_KEY}",
        )
        _settle(governed)
        request_id, status, calls = _send(recorder, governed)
    finally:
        env_path.write_text(original)
    _expect_refusal(status, "DependencyDown")
    assert _error_name(calls, request_id, MERGER, "merge") == "DependencyDown"
