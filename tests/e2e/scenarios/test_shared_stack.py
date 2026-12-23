# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Two workflow groups side by side on one machine with the shared CanyonOS API, its
database and the dashboard: helloworld and
portfolio deploy at the same time, each with its own Redis port and API key, and the
CanyonOS API lists each one's workflow to its key alone. helloworld's Redis container
publishes the port it pins, neither runtime publishes a port for HTTP, since every
workflow is called through the CanyonOS API, and the API reads each one's Redis.
Each Redis takes only its own workflow group's password, and no container's command shows one. helloworld's
workflow_group.yaml has no `otel:` block, so its traces reach the CanyonOS API by the
default destination; portfolio keeps its own. `canyonos query` in another workflow group
folder named helloworld, with nothing deployed from it, refuses rather than test the
running one. With the CanyonOS API's database stopped, its workflow routes and both workflow
groups' status answer 503 and `status` and `sync` name the database and the fix; once
it runs again the same API serves both. A deploy of helloworld with a new
`--api-key` moves helloworld alone to it, while portfolio keeps its key and the API
keeps running.
Then one workflow is stopped and the other keeps running; a deploy of a copy of
helloworld with `endpoint.api_port` is refused, naming it, runs nothing, and `canyonos
clean` removes what it left; the stopped one, redeployed without `redis.port`, moves
past the other's Redis port, keeps its machine metrics in
its own Redis, and is told the running dashboard ignores its `dashboard_port`.
`canyonos serve --restart` re-registers on a new api container, a redeploy keeps the API, the
workflow's id and the workflow group's CA, example
runs go in with the workflow group's own API key, and the
last stop stops the stack while keeping its containers. Last, `canyonos serve`
refuses a taken `dashboard_port`, a dashboard starting with a deploy takes its
`dashboard_port`, even the API's default, with the API moving past it, while an
unreadable workflow group record and a stale port-forward record claim nothing, and its
Global Controller publishes no port, and with 8080 held and no dashboard up, the API
and the dashboard starting with it end up on different ports, the workflow's URLs on
the API's. The cases are steps on one fleet: once one fails, the rest are skipped."""

import json
import os
import re
import secrets
import socket
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml

from ..harness import (
    Api,
    api_url,
    bearer,
    canyonos,
    cli_value,
    stack_containers,
    session_api_key,
    dashboard_port,
    deployed_endpoint,
    deployed_workflow_id,
    deployment_group,
    docker,
    docker_name,
    greets,
    http,
    manifest,
    poll,
    workflow_group_containers,
    workflow_dir,
    workflow_root,
    qualified,
    record,
    redis_password,
    redis_port,
    redis_tls_context,
    result_of,
    stage,
    stop_workflow_group,
    traces,
    workflow_group_id,
    workflow_name,
)
from ..fleet import redis_reply
from ..workflows import load_workflow

pytestmark = pytest.mark.steps

WORKFLOWS = ("helloworld", "portfolio")
STACK_GROUP = "canyonos-stack"
# The stack's containers, sorted: the CanyonOS API, the dashboard, the database.
STACK_CONTAINERS = ["canyonos-api", "canyonos-dashboard", "canyonos-db"]
API_CONTAINER = "canyonos-api"
DB_CONTAINER = "canyonos-db"
DEPLOY_TIMEOUT = 1800
HELLOWORLD_REDIS_PORT = 6380
# What a deploy with `endpoint.api_port` sets it to, before it is refused.
REFUSED_API_PORT = 8082
DASHBOARD_PORT = 8090
# The API's default port, set as the dashboard's in one case, so the API moves past it.
DEFAULT_API_PORT = 8080
SYNC_TIMEOUT = 300
# How long the API may take to answer again once its database runs again.
DATABASE_BACK_TIMEOUT = 60
TRACE_TIMEOUT = 60
# Where a Redis container keeps the certificate it was given (redis_container.SERVER_TLS_DIR).
REDIS_CLI_TLS = [
    "--tls",
    "--cacert",
    "/tmp/canyonos-tls/ca.crt",
    "--cert",
    "/tmp/canyonos-tls/tls.crt",
    "--key",
    "/tmp/canyonos-tls/tls.key",
]


@dataclass
class Fleet:
    """The workflow group folders of the staged workflows by name, their Docker groups,
    CanyonOS API ids and API keys (helloworld's the session's, portfolio's its own), the
    CanyonOS API with each one's key (`api` with helloworld's), and the API's
    container as it was after the first deploy finished: its id and start time,
    which no deploy changes while a workflow group is left running, and as `canyonos serve`
    left it."""

    dirs: dict[str, Path]
    parent: Path
    groups: dict[str, str]
    keys: dict[str, str]
    apis: dict[str, Api]
    ids: dict[str, str]
    api_after_first_deploy: str
    api_after_both_deploys: str
    api_after_serve: str = ""

    @property
    def api(self) -> Api:
        """The CanyonOS API with helloworld's key, the session's."""
        return self.apis["helloworld"]


def _deploy(recorder, directory: Path, name: str, *args: str, keyed: bool = True):
    """`canyonos deploy` of the workflow in `directory` with `args`, with the session's
    API key unless `keyed` is False, when the workflow group's record keeps its key;
    fail unless it registered with the CanyonOS API, and return the call."""
    call = canyonos(
        recorder,
        ["deploy", str(workflow_dir(directory)), *args],
        cwd=directory,
        timeout=DEPLOY_TIMEOUT,
        keyed=keyed,
    )
    registered = (
        f"Registered {workflow_name(workflow_dir(directory))} with the CanyonOS API"
    )
    assert registered in call.output, call.output[-3000:]
    return call


def _stop(recorder, directory: Path) -> None:
    call = stop_workflow_group(recorder, directory)
    assert call is not None, f"nothing is deployed from {directory}"
    assert call.code == 0, call.output


def _api_container(recorder) -> str:
    """The CanyonOS API container's id and start time: a recreated or restarted
    api changes it."""
    return docker(
        recorder, ["inspect", "-f", "{{.Id}} {{.State.StartedAt}}", API_CONTAINER]
    ).output.strip()


def _port_of(url: str) -> int:
    port = urlsplit(url).port
    assert port is not None, url
    return port


def _settings_path(directory: Path) -> Path:
    """The `workflow_group.yaml` that sets the workflow group of the folder
    `directory`: its record's once it is deployed, else the folder's own, which the
    first deploy copies into the record."""
    return (record(directory, missing_ok=True) or directory) / "workflow_group.yaml"


def _settings(directory: Path) -> dict:
    """The workflow group's parsed `workflow_group.yaml`."""
    return yaml.safe_load(_settings_path(directory).read_text())


def _edit_settings(directory: Path, edit) -> None:
    path = _settings_path(directory)
    path.write_text(edit(path.read_text()))


def _without_otel(text: str) -> str:
    edited = re.sub(r"^otel:\n(?:[ \t].*\n|\n)*", "", text, flags=re.M)
    assert "otel:" not in edited, edited
    return edited


def _pinned(text: str) -> str:
    """`text` with helloworld's Redis port fixed. Its workflow_group.yaml sets none, so
    the block is added."""
    assert not re.search(r"^(endpoint|redis):", text, flags=re.M), text
    return (
        text.rstrip("\n")
        + f"\n\nredis:\n  host: localhost\n  port: {HELLOWORLD_REDIS_PORT}\n"
    )


def _agent_names(directory: Path) -> set[str]:
    folder = workflow_dir(directory)
    return {qualified(folder, agent["name"]) for agent in manifest(folder)["agents"]}


def _prompt_names(directory: Path) -> set[str]:
    folder = workflow_dir(directory)
    path = workflow_root(folder) / "config" / "prompts.yaml"
    if not path.is_file():
        return set()
    return {
        qualified(folder, name) for name in yaml.safe_load(path.read_text())["prompts"]
    }


def _all_running(recorder, fleet: Fleet, name: str) -> None:
    """The workflow group's Global Controller, Redis and one replica of each agent in its
    manifest run in its own Docker group."""
    group = fleet.groups[name]
    containers = workflow_group_containers(recorder, group)
    stopped = {c: state for c, state in containers.items() if state != "running"}
    assert not stopped, stopped
    for part in ("global-controller", "redis-localhost"):
        assert f"{group}-{part}" in containers, containers
    folder = workflow_dir(fleet.dirs[name])
    for agent in manifest(folder)["agents"]:
        agent_name = docker_name(qualified(folder, agent["name"]))
        replica = re.compile(rf"{re.escape(group)}-{agent_name}-[0-9a-f]{{8}}")
        replicas = [c for c in containers if replica.fullmatch(c)]
        assert len(replicas) == 1, (agent["name"], containers)


def _reads_own_redis(recorder, fleet: Fleet, name: str) -> None:
    """The Redis routes show this workflow's own agents, endpoint and prompts, which
    differ between the two workflows, so a Redis read from the other one fails."""
    directory = fleet.dirs[name]
    group_id = workflow_group_id(directory)
    base = f"/v1/workflow-groups/{group_id}/workflows/{fleet.ids[name]}"
    agents = fleet.apis[name].get(f"{base}/scaling/agents").json()["agents"]
    namespace = uuid.UUID(fleet.ids[name])
    assert {(agent["name"], agent["agent_id"]) for agent in agents} == {
        (agent, str(uuid.uuid5(namespace, agent))) for agent in _agent_names(directory)
    }, agents
    endpoint = fleet.apis[name].get(f"{base}/monitoring/endpoint").json()["endpoint"]
    assert endpoint is not None, f"{name} records no endpoint"
    served = [(route["agent"], route["method"]) for route in endpoint["routes"]]
    routes = manifest(workflow_dir(directory))["endpoint"]["routes"]
    assert served == [(route["agent"], route["method"]) for route in routes], endpoint
    running = deployed_endpoint(recorder, directory)
    assert _port_of(endpoint["routes"][0]["url"]) == _port_of(running.url), endpoint
    prompts = fleet.apis[name].get(f"{base}/prompts").json()
    assert {prompt["name"] for prompt in prompts} == _prompt_names(directory), prompts


def _ca_certificate(recorder, directory: Path) -> str:
    """The certificate of the workflow group's CA, from the CLI's folder."""
    path = cli_value(
        recorder,
        directory,
        "ca_paths()[0]",
        "from canyonos.internal_ca import ca_paths",
    )
    return Path(path).read_text()


@contextmanager
def _held(port: int):
    """Keep `port` taken on every interface, as another program on the machine would."""
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # Binds past a TIME_WAIT a just-stopped Global Controller left on the port.
    holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    holder.bind(("", port))
    holder.listen()
    try:
        yield
    finally:
        holder.close()


def _said(call) -> str:
    return " ".join(call.output.split())


def _refused_with(call, code: str, status: int = 401) -> bool:
    """Whether `call` was refused with `status` and the error `code`, in the /v1
    routes' `error` or the workflow call routes' `error_name`."""
    if call.code != status:
        return False
    body = call.json()
    return code in (body.get("error"), body.get("error_name"))


def _status(recorder, directory: Path):
    """`canyonos status --json` from `directory`, whatever it exits with."""
    return canyonos(recorder, ["status", "--json"], cwd=directory, check=False)


@contextmanager
def _unreadable_records(recorder, directory: Path, port: int):
    """Leave, while the block runs, what an earlier CanyonOS left behind and must
    claim no port: a workflow group record whose `state.json` is not JSON, and the
    record of a port-forward on `port` that no process has touched since 1970."""
    workflows, forwards = cli_value(
        recorder,
        directory,
        "[deployments_dir(), forwards_dir()]",
        "from canyonos.deployment import deployments_dir; "
        "from canyonos.forwards import forwards_dir",
    )
    name = f"e2e-left-{secrets.token_hex(4)}"
    left = Path(workflows) / name
    left.mkdir(parents=True)
    (left / "state.json").write_text("{not json")
    forward = Path(forwards) / f"{name}.json"
    forward.parent.mkdir(parents=True, exist_ok=True)
    forward.write_text(json.dumps({"port": port}))
    os.utime(forward, (0, 0))
    try:
        yield
    finally:
        forward.unlink(missing_ok=True)
        (left / "state.json").unlink(missing_ok=True)
        left.rmdir()


def _tear_down(recorder, dirs: dict[str, Path], groups: dict[str, str]) -> None:
    """Stop every folder the fleet deployed from and remove the stack, then
    fail naming each stop that failed and each group left with containers."""
    problems = []
    for directory in dirs.values():
        call = stop_workflow_group(recorder, directory, clean=True)
        if call is not None and call.code != 0:
            problems.append(f"canyonos clean in {directory}: {call.output[-2000:]}")
    for group in groups.values():
        left = workflow_group_containers(recorder, group, every=True)
        if left:
            problems.append(f"{group} left {left}")
    docker(
        recorder,
        ["compose", "-p", STACK_GROUP, "down", "--remove-orphans"],
        check=False,
    )
    assert not problems, "\n".join(problems)


@pytest.fixture(scope="module")
def fleet(request, recorder, images, tmp_path_factory) -> Fleet:
    """Both workflows staged, helloworld's Redis on a fixed port so it can't race
    portfolio's Redis 6379 and with its `otel:` block removed, then deployed
    at the same time, helloworld with the session's API key and portfolio with its
    own, which its record keeps. `canyonos serve` runs first, as for the `deployed`
    fixture, and a deploy leaves a running stack as it is. Every folder a case
    deploys from is stopped afterwards and the stack removed, whether the cases
    passed or not."""
    parent = tmp_path_factory.mktemp("fleet")
    dirs, groups = {}, {}
    request.addfinalizer(lambda: _tear_down(recorder, dirs, groups))
    for name in WORKFLOWS:
        workflow = load_workflow(name)
        workflow_secrets = {
            secret: f"not-a-real-{secret.lower()}" for secret in workflow.secrets
        }
        dirs[name] = stage(recorder, workflow, parent, workflow_secrets)
    _edit_settings(dirs["helloworld"], lambda text: _without_otel(_pinned(text)))
    pinned = _settings(dirs["helloworld"])
    assert pinned["redis"]["port"] == HELLOWORLD_REDIS_PORT, pinned
    keys = {
        "helloworld": recorder.api_key,
        "portfolio": f"e2e-portfolio-{secrets.token_urlsafe(16)}",
    }
    deploy_args = {
        "helloworld": ((), True),
        "portfolio": (("--api-key", keys["portfolio"]), False),
    }
    canyonos(recorder, ["serve"], cwd=parent, timeout=600)
    api_after_first = ""
    with ThreadPoolExecutor(max_workers=len(WORKFLOWS)) as pool:
        running = [
            pool.submit(
                _deploy,
                recorder,
                dirs[name],
                name,
                *deploy_args[name][0],
                keyed=deploy_args[name][1],
            )
            for name in WORKFLOWS
        ]
        for done in as_completed(running):
            done.result()
            api_after_first = api_after_first or _api_container(recorder)
    for name in WORKFLOWS:
        groups[name] = deployment_group(recorder, dirs[name])
    assert session_api_key(recorder) == recorder.api_key
    apis = {name: Api(recorder, api_url(recorder), keys[name]) for name in WORKFLOWS}
    return Fleet(
        dirs=dirs,
        parent=parent,
        groups=groups,
        keys=keys,
        apis=apis,
        ids={name: deployed_workflow_id(apis[name], dirs[name]) for name in WORKFLOWS},
        api_after_first_deploy=api_after_first,
        api_after_both_deploys=_api_container(recorder),
    )


def test_both_deploy_at_once_and_register(fleet):
    assert fleet.api_after_both_deploys == fleet.api_after_first_deploy, (
        "the later deploy recreated or restarted the CanyonOS API"
    )
    assert len(set(fleet.ids.values())) == len(WORKFLOWS), fleet.ids


def test_each_workflow_group_s_key_lists_only_its_own_workflow(recorder, fleet):
    """The CanyonOS API needs a key, and each workflow group's opens its own workflow
    alone: listed, and its routes, never the other's. With no key neither is listed;
    a key neither has is refused."""
    base_url = fleet.api.base_url
    status = http(recorder, "GET", f"{base_url}/v1/auth/status").json()
    assert status == {"api_key_required": True}, status
    workflows = f"{base_url}/v1/workflows"
    anonymous = http(recorder, "GET", workflows, check=False)
    assert anonymous.code == 200, anonymous.output
    assert not set(fleet.ids.values()) & {w["id"] for w in anonymous.json()}
    stranger = http(
        recorder, "GET", workflows, headers=bearer("e2e-no-group-key"), check=False
    )
    assert _refused_with(stranger, "auth.invalid_key"), stranger.output
    assert fleet.keys["helloworld"] != fleet.keys["portfolio"]
    for name, other in zip(WORKFLOWS, reversed(WORKFLOWS)):
        listed = {w["id"] for w in fleet.apis[name].get("/v1/workflows").json()}
        assert fleet.ids[name] in listed and fleet.ids[other] not in listed, listed
        group_id = workflow_group_id(fleet.dirs[other])
        crossed = fleet.apis[name].get(
            f"/v1/workflow-groups/{group_id}/workflows/{fleet.ids[other]}/prompts",
            check=False,
        )
        # A good key on another workflow group's workflow: not found, and still signed in.
        assert _refused_with(crossed, "workflows.not_found", 404), crossed.output
        # Nor does registering the other's workflow as one's own take it: the API
        # moves a workflow only for a caller who opens the workflow group it is in.
        own_id = workflow_group_id(fleet.dirs[name])
        taking = fleet.apis[name].put(
            f"/v1/workflow-groups/{own_id}/registration",
            json={
                "workflows": {fleet.ids[other]: "taken"},
                "redis_host": f"{fleet.groups[name]}-redis-localhost",
                "redis_port": redis_port(recorder, fleet.dirs[name]),
                "redis_password": "",
                "redis_tls": None,
            },
            check=False,
        )
        assert _refused_with(taking, "registry.workflow_taken", 409), taking.output
        listed = {w["id"] for w in fleet.apis[name].get("/v1/workflows").json()}
        assert fleet.ids[other] not in listed, listed
        theirs = fleet.apis[other].get(f"/v1/workflows/{fleet.ids[other]}").json()
        assert theirs["workflow_group_id"] == group_id, theirs
    kept = record(fleet.dirs["portfolio"]) / "api_key"
    assert kept.read_text().strip() == fleet.keys["portfolio"]


def test_each_workflow_group_has_its_own_docker_group_and_one_stack(recorder, fleet):
    for name in WORKFLOWS:
        group = fleet.groups[name]
        workflow_group = workflow_group_id(fleet.dirs[name])
        expected = rf"canyonos-{name}-{re.escape(workflow_group[:8])}"
        assert re.fullmatch(expected, group), group
        _all_running(recorder, fleet, name)
    assert fleet.groups["helloworld"] != fleet.groups["portfolio"]
    assert stack_containers(recorder) == STACK_CONTAINERS


def _published(recorder, fleet: Fleet, name: str, suffix: str) -> list[str]:
    """What the one container of `name`'s Docker group whose name ends in `suffix`
    publishes on the host, as `docker port` lists it."""
    containers = workflow_group_containers(recorder, fleet.groups[name])
    named = [
        container for container in containers if re.search(f"{suffix}$", container)
    ]
    assert len(named) == 1, (suffix, containers)
    return docker(recorder, ["port", named[0]]).output.splitlines()


def test_the_pinned_redis_port_is_published(recorder, fleet):
    published = _published(recorder, fleet, "helloworld", "-redis-localhost")
    ports = {int(line.rsplit(":", 1)[1]) for line in published}
    assert ports == {HELLOWORLD_REDIS_PORT}, published


def test_the_api_reads_each_workflow_groups_own_redis(recorder, fleet):
    for name in WORKFLOWS:
        _reads_own_redis(recorder, fleet, name)
        group_id = workflow_group_id(fleet.dirs[name])
        base = f"/v1/workflow-groups/{group_id}/workflows/{fleet.ids[name]}"

        def all_replicas_up(base=base, api=fleet.apis[name]):
            agents = api.get(f"{base}/scaling/agents").json()["agents"]
            return all(
                agent["replicas_running"] == agent["replicas_expected"] >= 1
                for agent in agents
            )

        poll(all_replicas_up, timeout=120, what=f"every agent of {name} running")


def test_each_workflow_groups_redis_takes_only_its_own_password(recorder, fleet):
    passwords = {}
    every = []
    for name in WORKFLOWS:
        for user in ("controller", "agent", "dashboard", "metrics"):
            password = redis_password(recorder, fleet.dirs[name], user)
            assert re.fullmatch(r"[0-9a-f]{64}", password), f"{name}'s {user} password"
            every.append(password)
        passwords[name] = redis_password(recorder, fleet.dirs[name])
    assert len(set(every)) == len(every), "a Redis password is used twice"
    assert passwords["helloworld"] != passwords["portfolio"]
    for name, other in zip(WORKFLOWS, reversed(WORKFLOWS)):
        port = redis_port(recorder, fleet.dirs[name])
        tls = redis_tls_context(recorder, fleet.dirs[name])
        unsigned = redis_reply(port, "PING", tls=tls)
        assert unsigned.startswith("-NOAUTH "), (name, unsigned)
        crossed = redis_reply(port, "AUTH", "controller", passwords[other], tls=tls)
        assert crossed.startswith("-WRONGPASS "), (name, other, crossed)
        own = redis_reply(port, "AUTH", "controller", passwords[name], tls=tls)
        assert own == "+OK", name
    containers = [
        container
        for name in WORKFLOWS
        for container in workflow_group_containers(
            recorder, fleet.groups[name], every=True
        )
    ]
    commands = docker(
        recorder,
        ["inspect", "-f", "{{.Name}} {{json .Path}} {{json .Args}}", *containers],
    ).output.splitlines()
    leaked = [
        command.split()[0]
        for command in commands
        if any(password in command for password in every)
    ]
    assert not leaked, f"a Redis password is in the command of {leaked}"


def test_helloworld_without_an_otel_block_sends_traces_to_the_api(recorder, fleet):
    directory = fleet.dirs["helloworld"]
    assert "otel" not in _settings(directory), _settings(directory)
    endpoint = deployed_endpoint(recorder, directory)
    request_id, result = result_of(recorder, endpoint, "no-otel", timeout=60)
    assert result == {"greeting": "Hello, no-otel! I'm the HelloAgent!"}, result

    hello_call = qualified(workflow_dir(directory), "HelloAgent.hello")

    def helloworld_trace():
        return [
            trace
            for trace in traces(fleet.api, directory, fleet.ids["helloworld"])
            if trace["trace_id"] == request_id
            and any(span["name"] == hello_call for span in trace["spans"])
        ]

    poll(
        helloworld_trace,
        timeout=TRACE_TIMEOUT,
        interval=2,
        what=f"the no-otel request's {hello_call} span on the CanyonOS API",
    )


def test_test_in_another_folder_of_the_same_name_refuses(recorder, fleet):
    twin = stage(recorder, load_workflow("helloworld"), fleet.parent / "twin", {})
    assert twin.name == fleet.dirs["helloworld"].name, twin
    call = canyonos(recorder, ["query", "twin", "--json"], cwd=twin, check=False)
    assert call.code != 0, call.output
    assert call.json()["error"].startswith(
        "No workflow group of this folder is running."
    ), call.stdout
    greets(recorder, fleet.dirs["helloworld"], "still-here")


def test_a_stopped_database_is_named_until_it_runs_again(recorder, fleet):
    """With the CanyonOS API's database stopped, the API stays up but is not ready: the
    API's workflow routes and the workflow groups' status answer 503
    `database.unavailable`, and `canyonos status` and `sync` fail naming the database
    and `canyonos serve`. Once the database runs again, the same API serves both
    workflow groups without a restart."""
    api_before = _api_container(recorder)
    base_url = fleet.api.base_url
    docker(recorder, ["stop", DB_CONTAINER])
    try:
        assert http(recorder, "GET", f"{base_url}/v1/healthz").code == 200
        ready = http(recorder, "GET", f"{base_url}/v1/readyz", check=False)
        assert ready.code == 503, ready.output
        assert ready.json()["checks"]["database"] != "ok", ready.output
        listed = fleet.api.get("/v1/workflows", check=False)
        assert listed.code == 503, listed.output
        assert listed.json()["error"] == "database.unavailable", listed.output
        for name in WORKFLOWS:
            status = _status(recorder, fleet.dirs[name])
            assert status.code == 1, status.output
            [error] = status.json()["errors"]
            assert "database" in error and "`canyonos serve`" in error, error
        directory = fleet.dirs["helloworld"]
        sync = canyonos(
            recorder,
            ["sync", str(workflow_dir(directory))],
            cwd=directory,
            timeout=SYNC_TIMEOUT,
            check=False,
        )
        assert sync.code == 1, sync.output
        said = _said(sync)
        assert "database" in said and "`canyonos serve`" in said, said
        assert "Traceback" not in said, said
    finally:
        docker(recorder, ["start", DB_CONTAINER])

    def both_running():
        return all(_status(recorder, fleet.dirs[name]).code == 0 for name in WORKFLOWS)

    poll(
        both_running,
        timeout=DATABASE_BACK_TIMEOUT,
        interval=2,
        what="canyonos status to read both workflow groups again",
    )
    assert _api_container(recorder) == api_before, "the API was restarted"
    for name in WORKFLOWS:
        _reads_own_redis(recorder, fleet, name)


def test_a_new_api_key_moves_one_workflow_group_and_leaves_the_other(recorder, fleet):
    """`canyonos deploy --api-key` with a new key, run as a rotation is, without
    CANYONOS_API_KEY, which would hold the old key: helloworld's endpoint and its
    workflow routes take only the new key, while portfolio keeps its own key, in its
    record and on its endpoint and routes, and the CanyonOS API keeps running in the
    same container. A deploy with the session's key then puts helloworld back on it."""
    new_key = f"e2e-rotated-{secrets.token_urlsafe(16)}"
    old_key = recorder.api_key
    rotated, kept = fleet.dirs["helloworld"], fleet.dirs["portfolio"]
    api_before = _api_container(recorder)
    deployed = _deploy(
        recorder, rotated, "helloworld", "--api-key", new_key, keyed=False
    )

    assert "Only this workflow group changes" in _said(deployed), deployed.output
    assert _api_container(recorder) == api_before, "the new key restarted the API"
    assert (record(rotated) / "api_key").read_text().strip() == new_key
    assert (record(kept) / "api_key").read_text().strip() == fleet.keys["portfolio"]
    endpoint = replace(deployed_endpoint(recorder, rotated), api_key=new_key)
    _, result = result_of(recorder, endpoint, "rotated", timeout=60)
    assert result == {"greeting": "Hello, rotated! I'm the HelloAgent!"}, result
    query = {endpoint.argument: "old key"}
    url = f"{endpoint.url}/{endpoint.route}"
    old = http(recorder, "POST", url, json=query, headers=bearer(old_key), check=False)
    assert _refused_with(old, "auth.invalid_key"), old.output
    # A call without the method's arguments: past the key check it is only refused as
    # incomplete, so the other workflow's agents are never called.
    kept_endpoint = deployed_endpoint(recorder, kept)
    other = f"{kept_endpoint.url}/{kept_endpoint.route}"
    still = http(
        recorder,
        "POST",
        other,
        json={},
        headers=bearer(fleet.keys["portfolio"]),
        check=False,
    )
    assert _refused_with(still, "requests.missing_arguments", 400), still.output
    refused = http(
        recorder, "POST", other, json={}, headers=bearer(new_key), check=False
    )
    assert _refused_with(refused, "auth.invalid_key"), refused.output

    workflows = f"{fleet.api.base_url}/v1/workflows"
    listed = http(recorder, "GET", workflows, headers=bearer(new_key)).json()
    assert fleet.ids["helloworld"] in {workflow["id"] for workflow in listed}, listed
    assert fleet.ids["portfolio"] not in {workflow["id"] for workflow in listed}
    stale = http(recorder, "GET", workflows, headers=bearer(old_key), check=False)
    assert _refused_with(stale, "auth.invalid_key"), stale.output
    _reads_own_redis(recorder, fleet, "portfolio")
    status = _status(recorder, kept)
    assert status.code == 0 and status.json()["running"] is True, status.output

    _deploy(recorder, rotated, "helloworld", "--api-key", old_key)
    assert _api_container(recorder) == api_before, "a redeploy restarted the API"
    assert fleet.api.get("/v1/workflows").code == 200
    _reads_own_redis(recorder, fleet, "helloworld")


def test_stopping_one_leaves_the_other_and_the_stack(recorder, fleet):
    state_of = {
        name: Path(
            cli_value(
                recorder,
                fleet.dirs[name],
                "state_path()",
                "from canyonos.deployment import state_path",
            )
        )
        for name in WORKFLOWS
    }
    _stop(recorder, fleet.dirs["helloworld"])
    left = workflow_group_containers(recorder, fleet.groups["helloworld"], every=True)
    assert not left, left
    assert not state_of["helloworld"].exists(), state_of["helloworld"]
    assert state_of["portfolio"].is_file(), state_of["portfolio"]
    _all_running(recorder, fleet, "portfolio")
    assert stack_containers(recorder) == STACK_CONTAINERS
    _reads_own_redis(recorder, fleet, "portfolio")
    group_id = workflow_group_id(fleet.dirs["helloworld"])
    stopped = fleet.api.get(
        f"/v1/workflow-groups/{group_id}/workflows/{fleet.ids['helloworld']}/prompts",
        check=False,
    )
    assert stopped.code == 502, stopped.output


def test_a_deploy_with_an_api_port_is_refused(recorder, fleet):
    """On a copy of helloworld of its own, so what the refused deploy leaves never
    touches the fleet's: the refusal names `endpoint.api_port`, nothing of the copy
    runs, and `canyonos clean` removes what it left, record included."""
    directory = stage(
        recorder, load_workflow("helloworld"), fleet.parent / "refused", {}
    )
    settings = directory / "workflow_group.yaml"
    settings.write_text(
        f"{settings.read_text()}\nendpoint:\n  api_port: {REFUSED_API_PORT}\n"
    )
    try:
        call = canyonos(
            recorder,
            ["deploy", str(workflow_dir(directory))],
            cwd=directory,
            timeout=DEPLOY_TIMEOUT,
            check=False,
        )
        group = deployment_group(recorder, directory)
        running = workflow_group_containers(recorder, group)
    finally:
        cleaned = stop_workflow_group(recorder, directory, clean=True)
    assert call.code != 0, call.output
    assert "endpoint.api_port" in _said(call), call.output
    assert not running, running
    assert cleaned is not None and cleaned.code == 0, cleaned
    left = workflow_group_containers(recorder, group, every=True)
    assert not left, left
    assert record(directory, missing_ok=True) is None
    _all_running(recorder, fleet, "portfolio")


def test_redeploy_without_fixed_ports_moves_past_the_other_workflow_group(
    recorder, fleet
):
    directory = fleet.dirs["helloworld"]
    portfolio = fleet.dirs["portfolio"]
    _edit_settings(
        directory,
        lambda text: (
            re.sub(rf"^  port: {HELLOWORLD_REDIS_PORT}\n", "", text, flags=re.M)
            + f"dashboard_port: {DASHBOARD_PORT}\n"
        ),
    )
    try:
        _deploy(recorder, directory, "helloworld")
        own_redis = redis_port(recorder, directory)
        assert own_redis != redis_port(recorder, portfolio), own_redis
        assert dashboard_port(recorder) != DASHBOARD_PORT
        _reads_own_redis(recorder, fleet, "helloworld")
        greets(recorder, directory, "moved")
        container = f"{fleet.groups['helloworld']}-redis-localhost"
        password = redis_password(recorder, directory)

        def metrics_stored():
            call = docker(
                recorder,
                [
                    "exec",
                    "-e",
                    f"REDISCLI_AUTH={password}",
                    container,
                    "redis-cli",
                    "--user",
                    "controller",
                    # Redis's own certificate is signed by the workflow group's CA too.
                    *REDIS_CLI_TLS,
                    "-p",
                    str(own_redis),
                    "exists",
                    "machine:localhost:metrics",
                ],
                check=False,
            )
            return call.output.strip() == "1"

        poll(
            metrics_stored,
            timeout=30,
            interval=2,
            what=f"machine metrics in {container}",
        )
    finally:
        # A stop, not a clean: later steps read this record; the teardown cleans it.
        stop = stop_workflow_group(recorder, directory)
    assert stop is None or stop.code == 0, stop.output


def test_serve_registers_again_on_a_new_api(recorder, fleet):
    call = canyonos(
        recorder,
        ["serve", "--restart"],
        cwd=fleet.dirs["portfolio"],
        timeout=600,
        keyed=False,
    )
    registered = (
        f"Registered {workflow_name(workflow_dir(fleet.dirs['portfolio']))} with"
    )
    assert registered in call.output, call.output
    key = fleet.keys["portfolio"]
    assert call.stdout.strip().endswith(f"/login#key={key}"), call.stdout
    fleet.api_after_serve = _api_container(recorder)
    assert fleet.api_after_serve != fleet.api_after_both_deploys, (
        "canyonos serve --restart kept the api container"
    )
    _reads_own_redis(recorder, fleet, "portfolio")


def test_redeploy_keeps_the_api_and_the_workflow_id(recorder, fleet):
    directory = fleet.dirs["portfolio"]
    ca_before = _ca_certificate(recorder, directory)
    _deploy(recorder, directory, "portfolio", keyed=False)
    assert _ca_certificate(recorder, directory) == ca_before, (
        "the redeploy made a new CA"
    )
    assert _api_container(recorder) == fleet.api_after_serve
    for name in WORKFLOWS:
        listed = deployed_workflow_id(fleet.apis[name], fleet.dirs[name])
        assert listed == fleet.ids[name], (name, listed)
    _reads_own_redis(recorder, fleet, "portfolio")


def test_the_cli_sends_the_api_key_to_add_sample_data(recorder, fleet):
    """What quickstart's last stage calls: example runs go in with the API key of the
    workflow group they are for, here the one portfolio's record keeps."""
    added = cli_value(
        recorder,
        fleet.dirs["portfolio"],
        f"add_sample_data({workflow_group_id(fleet.dirs['portfolio'])!r}, "
        f"{fleet.ids['portfolio']!r}, 'portfolio')",
        "from canyonos.registration import add_sample_data",
        keyed=False,
    )
    assert added["spans"] > 0, added


def test_last_stop_stops_the_stack_and_keeps_it(recorder, fleet):
    _stop(recorder, fleet.dirs["portfolio"])
    for group in fleet.groups.values():
        left = workflow_group_containers(recorder, group, every=True)
        assert not left, left
    assert not stack_containers(recorder), stack_containers(recorder)
    assert stack_containers(recorder, every=True) == STACK_CONTAINERS


def test_serve_refuses_a_taken_dashboard_port(recorder, fleet):
    directory = fleet.dirs["helloworld"]
    assert _settings(directory)["dashboard_port"] == DASHBOARD_PORT
    with _held(DASHBOARD_PORT):
        call = canyonos(recorder, ["serve"], cwd=directory, timeout=600, check=False)
    assert call.code == 1, call.output
    refused = f"Port {DASHBOARD_PORT} is taken. Change `dashboard_port`, or remove it"
    assert refused in call.output, call.output
    assert not stack_containers(recorder), stack_containers(recorder)


def test_a_starting_dashboard_takes_its_dashboard_port(recorder, fleet):
    """Set to the API's own default, `dashboard_port` is the web app's as it is, and the
    API moves past it and says so. Neither a workflow group record that cannot be read
    nor a port-forward record no process keeps up claims a port: with them left on
    disk, nothing refuses the pinned port."""
    directory = fleet.dirs["helloworld"]
    _edit_settings(
        directory,
        lambda text: re.sub(
            r"^dashboard_port:.*$",
            f"dashboard_port: {DEFAULT_API_PORT}",
            text,
            flags=re.M,
        ),
    )
    try:
        with _unreadable_records(recorder, directory, DEFAULT_API_PORT):
            call = _deploy(recorder, directory, "helloworld")
        assert dashboard_port(recorder) == DEFAULT_API_PORT
        moved = _port_of(api_url(recorder))
        assert moved != DEFAULT_API_PORT, moved
        warned = (
            f"Port {DEFAULT_API_PORT} is the CanyonOS stack's, so the CanyonOS API is "
            f"on {moved}."
        )
        assert warned in _said(call), call.output
        controller = f"{fleet.groups['helloworld']}-global-controller"
        published = docker(recorder, ["port", controller]).output.strip()
        assert not published, published
    finally:
        # A stop, not a clean: later steps read this record; the teardown cleans it.
        stop = stop_workflow_group(recorder, directory)
    assert stop is None or stop.code == 0, stop.output


def test_the_api_and_a_starting_dashboard_get_their_own_ports(recorder, fleet):
    directory = fleet.dirs["helloworld"]
    _edit_settings(
        directory, lambda text: re.sub(r"^dashboard_port:.*\n", "", text, flags=re.M)
    )
    assert stack_containers(recorder) == [], "the dashboard must start with this deploy"
    try:
        with _held(8080):
            _deploy(recorder, directory, "helloworld")
        api_port = _port_of(api_url(recorder))
        web_port = dashboard_port(recorder)
        assert 8080 not in (api_port, web_port), (api_port, web_port)
        assert api_port != web_port, api_port
        assert stack_containers(recorder) == STACK_CONTAINERS
        api = Api(recorder, api_url(recorder), recorder.api_key)
        workflow = f"{workflow_group_id(directory)}/workflows/{fleet.ids['helloworld']}"
        endpoint = api.get(f"/v1/workflow-groups/{workflow}/monitoring/endpoint").json()
        [route] = endpoint["endpoint"]["routes"]
        assert _port_of(route["url"]) == api_port, endpoint
        greets(recorder, directory, "own-port")
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
    assert stop is None or stop.code == 0, stop.output
