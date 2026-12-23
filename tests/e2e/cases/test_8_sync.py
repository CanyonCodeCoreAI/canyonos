# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A config change reaches the running deploy through `canyonos sync`, which reports
the reload applied, with no redeploy: a scaling policy it adds starts one more replica
of every agent while the Global Controller and every other replica keep running. An
agent whose new replica cannot start is named in `canyonos status` with the reason,
its last launch error. A changed `.env` replaces every running replica. `sync --json`
names every problem with a config the deploy rejects, and ends when the new code's build fails. `canyonos query` queries the deploy a sync changed. The config a sync uploads
is the one the workflow group's record keeps for the workflow since its first deploy,
which is the one the cases edit: a change made only in the workflow folder's `config/`
is not uploaded, and the sync says so. Each case puts the config back as it was,
comments and all, and syncs it."""

import contextlib
import re

import psutil
import pytest
import yaml
from canyonos_core.reconciler.replicas import process_pid

from ..fleet import agent_status, replica_containers, store
from ..harness import (
    as_argument,
    canyonos,
    docker,
    docker_name,
    http,
    manifest,
    poll,
    workflow_config_dir,
    workflow_group_containers,
    workflow_root,
    qualified,
    submit,
)

pytestmark = pytest.mark.trait("lifecycle")

SYNC_TIMEOUT = 120
# Longer: each agent's replicas are replaced one at a time, each drained first.
ENV_ROLLOUT_TIMEOUT = 300
# More CPUs than any machine has, so Docker refuses to start the container.
UNSCHEDULABLE_CPUS = 999
UNKNOWN_REQUIREMENT = "requests==0.0.0"


def _config(deployed):
    """The deployed workflow's config, the one its workflow group's record keeps."""
    return workflow_config_dir(deployed.workflow_dir) / "workflow_config.yaml"


def _scaling(deployed):
    """The deployed workflow's scaling.yaml in its record; the cases add it and remove it."""
    return workflow_config_dir(deployed.workflow_dir) / "scaling.yaml"


def _pinned(count):
    """A scaling.yaml that holds every agent of the workflow at `count` replicas."""
    return yaml.safe_dump(
        {
            "scaling": {
                "min_replicas": count,
                "max_replicas": count,
                "metric": "queue_length_total",
                "scale_up_above": 10,
                "scale_down_below": 1,
            }
        }
    )


def _scaled_agent(deployed):
    """The agent the cases change, `<workflow>.<agent>`: one no route of the endpoint
    serves, so queries keep flowing while it changes."""
    routes = manifest(deployed.workflow_dir)["endpoint"]["routes"]
    served = {qualified(deployed.workflow_dir, route["agent"]) for route in routes}
    return next(name for name in deployed.agents if name not in served)


def _edit_agent(deployed, text, agent, *, cpu):
    """`text` with `agent`'s `resources.cpu` set. Comments are lost; `_synced` writes
    the original text back."""
    config = yaml.safe_load(text)
    spec = next(
        spec
        for spec in config["agents"]
        if qualified(deployed.workflow_dir, spec["name"]) == agent
    )
    spec.setdefault("resources", {})["cpu"] = cpu
    return yaml.safe_dump(config, sort_keys=False)


def _sync(recorder, deployed, action="reload"):
    call = canyonos(
        recorder,
        ["sync", str(deployed.workflow_dir), "--json"],
        cwd=deployed.dir,
        timeout=300,
    )
    expected = {"ok": True, "code": None, "errors": [], "action": action}
    assert call.json() == expected, call.stdout


@contextlib.contextmanager
def _synced(recorder, deployed, edited):
    """Sync the config with `edited`, each file's new text by its path; afterwards put
    every file back, removing the ones it added, sync, and wait until every agent runs
    its starting replicas again with no extra container left."""
    originals = {path: path.read_text() if path.exists() else None for path in edited}
    starting = {a: agent_status(recorder, deployed, a)[0] for a in deployed.agents}
    for path, text in edited.items():
        path.write_text(text)
    try:
        _sync(recorder, deployed)
        yield
    finally:
        for path, text in originals.items():
            if text is None:
                path.unlink()
            else:
                path.write_text(text)
        _sync(recorder, deployed)
        for agent, count in starting.items():
            poll(
                lambda: (
                    agent_status(recorder, deployed, agent)[:2] == (count, count)
                    and (
                        recorder.target == "venv"
                        or len(replica_containers(recorder, deployed, agent)) == count
                    )
                ),
                timeout=SYNC_TIMEOUT,
                what=f"{agent} back at {count} replicas",
            )


def _container_identity(recorder, names) -> dict[str, str]:
    """Each named container's Docker id and start time, which change when it is
    recreated or restarted."""
    if not names:
        return {}
    listing = docker(
        recorder,
        ["inspect", "-f", "{{.Name}} {{.Id}} {{.State.StartedAt}}", *sorted(names)],
    ).output
    identity = {}
    for line in listing.splitlines():
        name, _, rest = line.strip().lstrip("/").partition(" ")
        if rest:
            identity[name] = rest
    return identity


def _running(recorder, deployed):
    return sorted(
        name
        for name, state in workflow_group_containers(recorder, deployed.group).items()
        if state == "running"
    )


def test_sync_scales_the_agents_without_redeploying(recorder, deployed):
    desired, _, _ = agent_status(recorder, deployed, _scaled_agent(deployed))
    before = _container_identity(recorder, _running(recorder, deployed))
    assert f"{deployed.group}-global-controller" in before, before
    with _synced(recorder, deployed, {_scaling(deployed): _pinned(desired + 1)}):
        # The policy moves agents that already run on the next poll, not at the reload.
        poll(
            lambda: all(
                agent_status(recorder, deployed, agent)
                == (desired + 1, desired + 1, None)
                for agent in deployed.agents
            ),
            timeout=SYNC_TIMEOUT,
            what=f"every agent at {desired + 1} replicas after sync",
        )
        after = _container_identity(recorder, _running(recorder, deployed))
        kept = {name: after.get(name) for name in before}
        assert kept == before, f"restarted or replaced: {kept} != {before}"
        added = sorted(set(after) - set(before))
        assert all(re.fullmatch(r".+-[0-9a-f]{8}", name) for name in added), added
        expected = sorted(f"{deployed.group}-{docker_name(a)}" for a in deployed.agents)
        assert sorted(name.rsplit("-", 1)[0] for name in added) == expected, added


def test_status_names_an_agent_that_cannot_start(recorder, deployed):
    """The extra replica asks for more CPUs than the machine has, so every launch
    fails; the running replicas stay."""
    agent = _scaled_agent(deployed)
    desired, _, _ = agent_status(recorder, deployed, agent)
    edited = {
        _scaling(deployed): _pinned(desired + 1),
        _config(deployed): _edit_agent(
            deployed, _config(deployed).read_text(), agent, cpu=UNSCHEDULABLE_CPUS
        ),
    }
    container = f"{deployed.group}-{docker_name(agent)}-"
    with _synced(recorder, deployed, edited):
        _, running, error = poll(
            lambda: (
                status
                if (status := agent_status(recorder, deployed, agent))[0] == desired + 1
                and status[2]
                else None
            ),
            timeout=SYNC_TIMEOUT,
            what=f"status --json to name why {agent} could not start a replica",
        )
        assert running == desired, (running, error)
        assert f"Failed to launch {container}" in error, error
        status = canyonos(recorder, ["status"], cwd=deployed.dir, check=False)
        assert status.code == 1, status.output
        expected = f"{agent} could not start a replica: Failed to launch {container}"
        assert expected in status.output, status.output


def _env_value(recorder, container, name):
    """The value of `name` in the env of the replica `container`, None when it has none."""
    if recorder.target == "venv":
        pid = process_pid(container)
        return psutil.Process(pid).environ().get(name) if pid else None
    call = docker(recorder, ["exec", container, "printenv", name], check=False)
    return call.output.strip() if call.code == 0 else None


def test_a_changed_env_replaces_the_running_replicas(recorder, deployed):
    """Uploading a workflow whose `.env` alone changed, as `deploy` and `sync` do, moves
    every running replica onto the new values."""
    redis_client = store(recorder, deployed)
    env_file = deployed.workflow_dir / ".env"

    def every_replica_has(value):
        records = [
            redis_client.hgetall(key)
            for key in redis_client.scan_iter("agent_instance:*")
        ]
        return records and all(
            record.get("container_name")
            and "draining_at" not in record
            and _env_value(recorder, record["container_name"], "E2E_CHANGED") == value
            for record in records
        )

    changed = env_file.read_text() + "\nE2E_CHANGED=yes\n"
    with _synced(recorder, deployed, {env_file: changed}):
        poll(
            lambda: every_replica_has("yes"),
            timeout=ENV_ROLLOUT_TIMEOUT,
            what="every replica on the new .env",
        )
    poll(
        lambda: every_replica_has(None),
        timeout=ENV_ROLLOUT_TIMEOUT,
        what="every replica back on the old .env",
    )


def test_sync_json_names_why_the_config_is_rejected(recorder, deployed):
    path = _config(deployed)
    original = path.read_text()
    path.write_text(original + "\nenv_file: .env\n")
    try:
        call = canyonos(
            recorder,
            ["sync", str(deployed.workflow_dir), "--json"],
            cwd=deployed.dir,
            timeout=300,
            check=False,
        )
    finally:
        path.write_text(original)
        # The rejected upload left the old files, so syncing them back changes nothing.
        _sync(recorder, deployed, action="none")
    assert call.code == 1, call.output
    result = call.json()
    assert result["ok"] is False and result["code"] == "workflow_invalid", call.stdout
    assert "env_file: is no longer used" in " ".join(result["errors"]), call.stdout


@pytest.mark.trait("quick")
def test_sync_ends_when_the_rebuild_fails(recorder, deployed):
    """New code with a requirement no index has: the build fails, the sync says so, and
    the version before it still runs."""
    path = _config(deployed)
    original = path.read_text()
    config = yaml.safe_load(original)
    config["agents"][0]["requirements"] = [UNKNOWN_REQUIREMENT]
    new_code = workflow_root(deployed.workflow_dir) / "e2e_rebuild.txt"
    path.write_text(yaml.safe_dump(config, sort_keys=False))
    new_code.write_text("changed")
    try:
        call = canyonos(
            recorder,
            ["sync", str(deployed.workflow_dir), "--json"],
            cwd=deployed.dir,
            timeout=300,
            check=False,
        )
    finally:
        path.write_text(original)
        new_code.unlink()
        # Nothing of the failed build was applied, so syncing it back changes nothing.
        _sync(recorder, deployed, action="none")
    assert call.code == 1, call.output
    result = call.json()
    assert result["ok"] is False and result["code"] == "rebuild_failed", call.stdout
    if recorder.target == "venv":
        assert UNKNOWN_REQUIREMENT in " ".join(result["errors"]), call.stdout


def test_canyonos_test_runs_on_a_synced_config(recorder, deployed, check):
    """`canyonos query` queries a deploy whose config `canyonos sync` changed."""
    edited = _config(deployed).read_text() + "# synced by the E2E check\n"
    query = deployed.workflow.cli_query or as_argument(
        deployed.endpoint, deployed.query
    )
    timeout = str(deployed.workflow.timeout)
    with _synced(recorder, deployed, {_config(deployed): edited}):
        call = canyonos(
            recorder,
            ["query", query, "--json", "--timeout", timeout],
            cwd=deployed.dir,
            timeout=deployed.workflow.timeout + 120,
        )
        report = call.json()
        assert report["error"] is None, call.stdout
        problems = list(
            check.problems(
                report["results"][0]["result"],
                query=deployed.query,
                request_id=report["request_id"],
            )
        )
        assert not problems, "\n".join(problems)


def test_sync_leaves_out_a_change_made_in_the_workflow_folder(recorder, deployed):
    """The workflow folder's `config/` was copied into the record on the first deploy;
    a scaling policy added there alone is not what a sync uploads, so the sync changes
    nothing and names the config it deployed instead. Without `--json`, which keeps
    warnings off its output."""
    folder_config = workflow_root(deployed.workflow_dir) / "config"
    assert _config(deployed).is_file()
    path = folder_config / "scaling.yaml"
    agent = _scaled_agent(deployed)
    desired, _, _ = agent_status(recorder, deployed, agent)
    path.write_text(_pinned(desired + 1))
    try:
        call = canyonos(
            recorder,
            ["sync", str(deployed.workflow_dir)],
            cwd=deployed.dir,
            timeout=300,
        )
    finally:
        path.unlink()
    shown = " ".join(call.output.split())
    assert "Nothing changed." in shown, call.output
    expected = (
        f"{folder_config} changed since {_config(deployed).parent.parent.name} was "
        f"first deployed, so it is not deployed: {_config(deployed).parent} is"
    )
    assert expected in shown, call.output
    assert agent_status(recorder, deployed, agent)[0] == desired


def _finishing_url(deployed) -> str:
    endpoint = deployed.endpoint
    return f"{endpoint.url}/v1/workflow-groups/{endpoint.workflow_group_id}/finishing"


def _set_finishing(recorder, deployed, finishing: bool):
    call = http(
        recorder,
        "PUT",
        _finishing_url(deployed),
        json={"finishing": finishing},
        headers=deployed.endpoint.headers,
    )
    assert call.json()["finishing"] is finishing, call.output


def test_sync_ends_finishing(recorder, deployed):
    """A workflow group left finishing (RUNTIME_CONTRACT.md) takes new calls again
    once a deploy reaches it: the Global Controller clears the flag at the reload."""
    _set_finishing(recorder, deployed, True)
    try:
        text = _config(deployed).read_text()
        with _synced(recorder, deployed, {_config(deployed): f"{text}\n# Synced.\n"}):
            read = http(
                recorder,
                "GET",
                _finishing_url(deployed),
                headers=deployed.endpoint.headers,
            )
            assert read.json()["finishing"] is False, read.output
            submit(recorder, deployed.endpoint, deployed.query)
    finally:
        _set_finishing(recorder, deployed, False)
