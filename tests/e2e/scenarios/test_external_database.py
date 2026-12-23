# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""CanyonOS on a Postgres of the user's own. With `DATABASE_URL` naming it in the shell
that runs `canyonos deploy`, helloworld deploys and answers with no
`canyonos-db` container, `canyonos status` and the
CanyonOS API read it, and the CanyonOS API's tables and the Global Controller's spans and
metrics are in that Postgres; neither the agent nor the endpoint gets a
`DATABASE_URL`. The URL is kept: an API that starts again from a shell without the
variable, or with another one, still runs on it. Once it is removed from the stack's
`.env` and the stack is down, a deploy without the variable runs
`canyonos-db` again and the request's spans land there, as before. The
cases are steps on one fleet: once one fails, the rest are skipped."""

import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from ..harness import (
    API_CONTAINER,
    canyonos,
    dashboard_port,
    deployed_endpoint,
    deployment_group,
    docker,
    http,
    poll,
    result_of,
    spans_of,
    stack_containers,
    stage,
    stop_workflow_group,
    workflow_dir,
    workflow_group_containers,
    workflow_group_id,
)
from ..workflows import load_workflow

pytestmark = pytest.mark.steps

STACK_GROUP = "canyonos-stack"
CANYONOS_DATABASE = "canyonos-db"
EXTERNAL_DATABASE = "canyonos-e2e-external-db"
DEPLOY_TIMEOUT = 1800
TELEMETRY_TIMEOUT = 90
# Where the CLI keeps the CanyonOS API's database once it is set: HOME is the caller's.
STACK_ENV = Path.home() / ".canyonos" / "stack" / ".env"
# Docker Desktop sends host.docker.internal to the host's loopback; a Linux engine
# sends it to the bridge gateway, which a port published on 127.0.0.1 never answers.
PUBLISH_HOST = "0.0.0.0" if sys.platform == "linux" else "127.0.0.1"


@dataclass
class Fleet:
    """helloworld's workflow group folder, the URL of the Postgres it runs CanyonOS
    on, and the last request's id."""

    directory: Path
    database_url: str
    request_ids: list[str] = field(default_factory=list)


def _down(recorder):
    docker(
        recorder,
        ["compose", "-p", STACK_GROUP, "down", "--volumes", "--remove-orphans"],
        check=False,
    )


def _forget_database_url():
    """Remove the CanyonOS API's database from the stack's `.env`, as a user does to
    change it, so later deploys on this HOME run on CanyonOS's own Postgres again."""
    if not STACK_ENV.exists():
        return
    lines = STACK_ENV.read_text(encoding="utf-8").splitlines(keepends=True)
    STACK_ENV.write_text(
        "".join(line for line in lines if not line.startswith("DATABASE_URL=")),
        encoding="utf-8",
    )


def _api_database_url(recorder):
    inspected = docker(
        recorder, ["inspect", "-f", "{{json .Config.Env}}", API_CONTAINER]
    ).stdout
    urls = [
        line.removeprefix("DATABASE_URL=")
        for line in json.loads(inspected)
        if line.startswith("DATABASE_URL=")
    ]
    assert len(urls) == 1, inspected
    return urls[0]


def _external_psql(recorder, sql):
    """`sql`'s rows in the external Postgres, unaligned and without headers."""
    return docker(
        recorder,
        ["exec", EXTERNAL_DATABASE, "psql", "-U", "postgres", "-tA", "-c", sql],
    ).stdout.strip()


def _external_database(recorder, request) -> str:
    """Start a Postgres of the test's own, as a user's database, on a free host port,
    and return the URL CanyonOS's containers reach it at."""
    remove = ["rm", "-f", "-v", EXTERNAL_DATABASE]
    docker(recorder, remove, check=False)
    request.addfinalizer(lambda: docker(recorder, remove, check=False))
    docker(
        recorder,
        [
            "run",
            "-d",
            "--name",
            EXTERNAL_DATABASE,
            "-e",
            "POSTGRES_PASSWORD=e2e-secret",
            "-p",
            f"{PUBLISH_HOST}::5432",
            "postgres:16-alpine",
        ],
    )
    port = docker(recorder, ["port", EXTERNAL_DATABASE, "5432/tcp"]).stdout
    port = port.split()[0].rsplit(":", 1)[1]
    poll(
        lambda: (
            docker(
                recorder,
                ["exec", EXTERNAL_DATABASE, "pg_isready", "-U", "postgres"],
                check=False,
            ).code
            == 0
        ),
        timeout=60,
        interval=1,
        what="the external Postgres to take connections",
    )
    return f"postgresql://postgres:e2e-secret@host.docker.internal:{port}/postgres"


@pytest.fixture(scope="module")
def fleet(request, recorder, images, tmp_path_factory) -> Fleet:
    """helloworld staged on a stack that is down, beside a Postgres of the test's own.
    The workflow group is stopped and the stack removed afterwards."""
    parent = tmp_path_factory.mktemp("external-database")
    _down(recorder)
    _forget_database_url()
    request.addfinalizer(lambda: _down(recorder))
    request.addfinalizer(_forget_database_url)
    database_url = _external_database(recorder, request)
    directory = stage(recorder, load_workflow("helloworld"), parent, {})
    request.addfinalizer(lambda: stop_workflow_group(recorder, directory, clean=True))
    return Fleet(directory=directory, database_url=database_url)


def _deploy(recorder, fleet, database_url=None):
    return canyonos(
        recorder,
        ["deploy", str(workflow_dir(fleet.directory))],
        cwd=fleet.directory,
        timeout=DEPLOY_TIMEOUT,
        database_url=database_url,
    )


def _greet(recorder, fleet, name):
    endpoint = deployed_endpoint(recorder, fleet.directory)
    request_id, result = result_of(recorder, endpoint, name, timeout=60)
    assert result == {"greeting": f"Hello, {name}! I'm the HelloAgent!"}, result
    fleet.request_ids.append(request_id)


def _replica_database_urls(recorder, fleet):
    """Each replica's `DATABASE_URL` lines, by container."""
    group = deployment_group(recorder, fleet.directory)
    replica = re.compile(rf"{re.escape(group)}-.+-[0-9a-f]{{8}}")
    containers = [
        name
        for name in workflow_group_containers(recorder, group)
        if replica.fullmatch(name)
    ]
    assert containers, f"no replicas in {group}"
    return {
        name: [
            line
            for line in docker(recorder, ["exec", name, "env"]).stdout.splitlines()
            if line.startswith("DATABASE_URL=")
        ]
        for name in containers
    }


def test_a_deploy_with_database_url_runs_on_that_postgres(recorder, fleet):
    _deploy(recorder, fleet, fleet.database_url)

    assert CANYONOS_DATABASE not in stack_containers(recorder, every=True)
    inspected = docker(
        recorder, ["inspect", "-f", "{{json .Config.Env}}", API_CONTAINER]
    ).stdout
    assert f"DATABASE_URL={fleet.database_url}" in inspected, inspected
    controller = f"{deployment_group(recorder, fleet.directory)}-global-controller"
    inspected = docker(
        recorder, ["inspect", "-f", "{{json .Config.Env}}", controller]
    ).stdout
    assert f"DATABASE_URL={fleet.database_url}" in inspected, inspected
    _greet(recorder, fleet, "External")
    status = canyonos(recorder, ["status", "--json"], cwd=fleet.directory)
    assert "a Postgres of yours" in status.output, status.output
    assert "e2e-secret" not in status.output, status.output
    dashboard = http(
        recorder,
        "GET",
        f"http://127.0.0.1:{dashboard_port(recorder)}/api/v1/healthz",
    )
    assert dashboard.code == 200, dashboard.output
    replicas = _replica_database_urls(recorder, fleet)
    assert not any(replicas.values()), f"replicas with a DATABASE_URL: {replicas}"


def test_the_api_and_the_global_controller_write_to_that_postgres(recorder, fleet):
    group_id = workflow_group_id(fleet.directory)
    request_id = fleet.request_ids[-1]
    assert (
        _external_psql(
            recorder, f"select count(*) from workflow_groups where id = '{group_id}'"
        )
        == "1"
    )

    def counts():
        of_group = f"resource_attributes->>'canyonos.workflow_group.id' = '{group_id}'"
        return {
            "spans": _external_psql(
                recorder,
                f"select count(*) from otel_spans where trace_id = '{request_id}'",
            ),
            "metrics": _external_psql(
                recorder, f"select count(*) from otel_metrics where {of_group}"
            ),
            "dropped model responses": _external_psql(
                recorder,
                f"select count(*) from otel_metrics where {of_group} "
                "and metric_name = 'canyonos.redis.dropped.model_responses'",
            ),
        }

    poll(
        lambda: all(count != "0" for count in counts().values()),
        timeout=TELEMETRY_TIMEOUT,
        interval=3,
        what="the Global Controller's spans and metrics in the external Postgres",
    )


def test_an_api_started_without_database_url_keeps_that_postgres(recorder, fleet):
    docker(recorder, ["stop", API_CONTAINER])

    canyonos(recorder, ["status"], cwd=fleet.directory)

    assert _api_database_url(recorder) == fleet.database_url
    assert CANYONOS_DATABASE not in stack_containers(recorder, every=True)
    _greet(recorder, fleet, "Kept")


def test_another_database_url_in_the_shell_only_warns(recorder, fleet):
    docker(recorder, ["stop", API_CONTAINER])

    status = canyonos(
        recorder,
        ["status"],
        cwd=fleet.directory,
        database_url="postgresql://someone:else@elsewhere:5432/other",
    )

    assert str(STACK_ENV) in status.output, status.output
    assert _api_database_url(recorder) == fleet.database_url
    assert CANYONOS_DATABASE not in stack_containers(recorder, every=True)


def test_without_database_url_canyonos_runs_its_own_postgres(recorder, fleet):
    canyonos(recorder, ["stop"], cwd=fleet.directory)
    _down(recorder)
    _forget_database_url()

    _deploy(recorder, fleet)

    assert CANYONOS_DATABASE in stack_containers(recorder)
    inspected = docker(
        recorder, ["inspect", "-f", "{{json .Config.Env}}", API_CONTAINER]
    ).stdout
    assert fleet.database_url not in inspected, inspected
    _greet(recorder, fleet, "Builtin")
    request_id = fleet.request_ids[-1]
    poll(
        lambda: spans_of(recorder, request_id),
        timeout=TELEMETRY_TIMEOUT,
        interval=3,
        what=f"the spans of {request_id} in {CANYONOS_DATABASE}",
    )
    assert (
        _external_psql(
            recorder, f"select count(*) from otel_spans where trace_id = '{request_id}'"
        )
        == "0"
    )
