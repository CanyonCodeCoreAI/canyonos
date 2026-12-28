# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The starter `canyonos new-app` writes deploys from a workflow group folder of its own
and answers as it is, with no LLM, through `canyonos query`, with the binary files
macOS hides in config/ next to it, and keeps the workflow group's id out of the
workflow's manifest, in the workflow_group.yaml of the workflow group's record, and
writes none in the folder it deploys from. With no `.env`, neither its agent nor
its endpoint gets a `DATABASE_URL`: CanyonOS gives agents no database. Its replicas ship
the Local Controller's generated gRPC modules and no others. `canyonos list` lists it as
running. Deployed with `--no-api-key` and no CANYONOS_API_KEY, it warns that it is open,
publishes an empty key hash, prints its curl without an Authorization header, answers
without a key, and `canyonos list` marks it `(unauthenticated)`. Its agent can import
opencv-python, psycopg2-binary and psycopg, whose wheels load shared libraries the
slim image lacks. Its agents can sit in different folders under one file name, each
call still reaching its own agent. A deploy that cannot come up names the reason: an
agent whose replica cannot launch, a config file that is not valid YAML, with its
line, a `.python-version` outside 3.10 to 3.15 or not saved as UTF-8, a package that
needs a protobuf CanyonOS does not install, or a package the agent image can't build:
one with no wheel for its Python, or one that needs a system library it lacks."""

import re
import shutil
import textwrap
from collections import Counter

import pytest

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    VENV_DIR,
    bearer,
    canyonos,
    cli_value,
    deployed_endpoint,
    docker_group,
    docker,
    http,
    poll,
    record,
    spans_of,
    workflow_dir,
    workflow_group_containers,
    workflow_group_id,
    workflow_group_redis,
    qualified,
    stop_workflow_group,
    workflow_name,
)

TEST_TIMEOUT = 900
SPANS_TIMEOUT = 60
API_KEY_HASH_KEY = "auth:api_key_hash"
BEARER = '-H "Authorization: Bearer <your api key>"'
OPEN_WARNING = (
    "This workflow group has no API key: anyone who reaches the CanyonOS API can call "
    "its workflows and read or change them. Set one with --api-key <key>."
)


def _new_app(recorder, folder):
    """The workflow group folder of a fresh `canyonos new-app` workflow, which is in it."""
    directory = folder / "starter"
    workflow_dir(directory).mkdir(parents=True)
    canyonos(recorder, ["new-app"], cwd=workflow_dir(directory))
    return directory


@pytest.fixture
def starter(recorder, images, tmp_path):
    """A `_new_app` of the test's own; whatever it deploys is stopped afterwards."""
    directory = _new_app(recorder, tmp_path)
    yield directory
    stop_workflow_group(recorder, directory, clean=True)


@pytest.fixture(scope="module")
def deployed_starter(recorder, images, tmp_path_factory):
    """A `_new_app` with the files macOS hides in config/, deployed with the dashboard,
    for the tests that only read it. It runs until the module ends, so the CanyonOS stack
    stays up for the other tests' deploys."""
    directory = _new_app(recorder, tmp_path_factory.mktemp("deployed"))
    config = workflow_dir(directory) / "config"
    (config / "._policy.yaml").write_bytes(b"\0\5\26\7\0\2\0\0")
    (config / ".DS_Store").write_bytes(b"\0\0\0\1Bud1")
    try:
        canyonos(
            recorder,
            ["deploy", "--target", recorder.target, str(workflow_dir(directory))],
            cwd=directory,
            timeout=DEPLOY_TIMEOUT,
        )
        yield directory
    finally:
        stop_workflow_group(recorder, directory, clean=True)


@pytest.fixture
def refused_by_core(recorder):
    """For a config the deploy refuses before it builds anything, in core code every
    target shares: only the venv run checks it, where a deploy starts no containers."""
    if recorder.target != "venv":
        pytest.skip("the same on every target; venv checks it")


def _deploy(recorder, directory, *flags, check=True, keyed=True):
    return canyonos(
        recorder,
        ["deploy", "--target", recorder.target, str(workflow_dir(directory))]
        + ["--serve", "false", *flags],
        cwd=directory,
        timeout=DEPLOY_TIMEOUT,
        check=check,
        keyed=keyed,
    )


def _test(recorder, directory, keyed=True):
    return canyonos(
        recorder,
        ["query", "--json"],
        cwd=directory,
        timeout=TEST_TIMEOUT,
        check=False,
        keyed=keyed,
    )


def _manifest(directory):
    return workflow_dir(directory) / "config" / "workflow_config.yaml"


def _add_to_my_agent(directory, line):
    """Add `line`, a key of MyAgent's entry, to the starter's workflow config."""
    config = _manifest(directory)
    text = config.read_text()
    entrypoint = "    entrypoint: agents/my_agent.py\n"
    assert entrypoint in text, text
    config.write_text(text.replace(entrypoint, f"{entrypoint}    {line}\n"))


def _listed(recorder, directory):
    """The marks after the name and ID of `directory`'s workflow group on its `canyonos
    list` line, and its `canyonos list --json` entry."""
    name = cli_value(
        recorder,
        directory,
        "workflow_group_name()",
        "from canyonos.workflow_group import workflow_group_name",
    )
    listed = canyonos(recorder, ["list"], cwd=directory)
    [line] = [line for line in listed.stdout.splitlines() if f" {name} " in line]
    as_json = canyonos(recorder, ["list", "--json"], cwd=directory).json()
    [entry] = [e for e in as_json["workflow_groups"] if e["name"] == name]
    return line.split(name, 1)[1].split(maxsplit=1)[1], entry


def test_new_app_deploys_and_answers(recorder, deployed_starter):
    starter = deployed_starter
    call = _test(recorder, starter)
    assert call.code == 0, call.output
    result = call.json()["results"][0]["result"]
    assert result == {"answer": "MyAgent got: hello"}, call.stdout
    manifest = _manifest(starter).read_text()
    assert "workflow_group_id" not in manifest and "project_id" not in manifest, (
        manifest
    )
    written = (record(starter) / "workflow_group.yaml").read_text().splitlines()
    minted = [line for line in written if line.startswith("workflow_group_id: ")]
    assert len(minted) == 1, written
    assert not (starter / "workflow_group.yaml").exists()


def test_a_running_deploy_is_listed_as_running(recorder, deployed_starter):
    """On venv too, where no `state.json` is written."""
    marks, entry = _listed(recorder, deployed_starter)
    assert marks.startswith("running"), marks
    assert "(unauthenticated)" not in marks, marks
    assert entry["deployed"] is True and entry["running"] is True, entry
    assert entry["unauthenticated"] is False, entry


def test_a_deploy_without_an_api_key_answers_anyone(recorder, starter):
    """Run without CANYONOS_API_KEY, and `--no-api-key` removes any key the workflow
    group's record keeps, so the deploy has no key at all."""
    call = _deploy(recorder, starter, "--no-api-key", keyed=False)
    assert OPEN_WARNING in " ".join(call.output.split()), call.output
    assert BEARER not in call.output, call.output
    assert not (record(starter) / "api_key").exists()
    assert workflow_group_redis(recorder, starter).get(API_KEY_HASH_KEY) == ""

    endpoint = deployed_endpoint(recorder, starter, keyed=False)
    url = f"{endpoint.url}/{endpoint.route}"
    for headers in ({}, bearer(recorder.api_key)):
        queued = http(
            recorder, "POST", url, json={endpoint.argument: "hello"}, headers=headers
        )
        assert queued.code == 202, queued.output
    tested = _test(recorder, starter, keyed=False)
    assert tested.code == 0, tested.output
    result = tested.json()["results"][0]["result"]
    assert result == {"answer": "MyAgent got: hello"}, tested.stdout

    marks, entry = _listed(recorder, starter)
    assert marks.startswith("running") and "(unauthenticated)" in marks, marks
    assert entry["deployed"] is True and entry["running"] is True, entry
    assert entry["unauthenticated"] is True, entry


def _replica_env(recorder, directory, replica):
    """The environment of the one running replica of `replica`, an agent's name as
    Docker writes it, or `endpoint`."""
    group = docker_group(recorder, directory)
    pattern = re.compile(
        rf"{re.escape(group)}-(.+--)?{re.escape(replica)}-[0-9a-f]{{8}}"
    )
    replicas = [
        name
        for name in workflow_group_containers(recorder, group)
        if pattern.fullmatch(name)
    ]
    assert len(replicas) == 1, f"{replica} replicas: {replicas}"
    return docker(recorder, ["exec", replicas[0], "env"]).stdout.splitlines()


# Three agents in files all named agent.py, one at the workflow root; each answers
# with the agent its replica runs.
SAME_FILE_NAME = {
    "agent.py": """
        from first_step.agent import FirstAgent


        class Workflow:
            def main(self, query: str) -> dict:
                return {"answer": FirstAgent().run(query=query)}
    """,
    "first_step/agent.py": """
        import os

        from second_step.agent import SecondAgent


        class FirstAgent:
            def run(self, query: str) -> str:
                second = SecondAgent().run(query=query)
                return f"{os.environ['CANYONOS_AGENT_NAME']} > {second}"
    """,
    "second_step/agent.py": """
        import os


        class SecondAgent:
            def run(self, query: str) -> str:
                return f"{os.environ['CANYONOS_AGENT_NAME']} got: {query}"
    """,
    "config/workflow_config.yaml": """
        agents:
          - name: Workflow
            entrypoint: agent.py
            functions:
              - name: main
                arguments: [{name: query, type: str}]
                returns: {type: dict}
          - name: FirstAgent
            entrypoint: first_step/agent.py
            functions:
              - name: run
                arguments: [{name: query, type: str}]
                returns: {type: str}
          - name: SecondAgent
            entrypoint: second_step/agent.py
            functions:
              - name: run
                arguments: [{name: query, type: str}]
                returns: {type: str}
        endpoint:
          routes:
            - agent: Workflow
              method: main
    """,
}


def test_agents_in_different_folders_can_share_a_file_name(recorder, starter):
    """Each image holds every agent's stub at its own path, so the root agent.py
    reaches first_step/agent.py and it reaches second_step/agent.py through calls,
    each answered on its own agent's replica and recorded in the request's trace, never
    by a real module left where another agent's stub belongs."""
    folder = workflow_dir(starter)
    shutil.rmtree(folder / "agents")
    for path, text in SAME_FILE_NAME.items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_text(textwrap.dedent(text).lstrip())
    _deploy(recorder, starter)
    call = _test(recorder, starter)
    assert call.code == 0, call.output
    result = call.json()["results"][0]["result"]
    # venv runs a workflow's agents in one `<workflow>.toy` replica.
    replicas = ("FirstAgent", "SecondAgent")
    if recorder.target == "venv":
        replicas = ("toy", "toy")
    first, second = (qualified(folder, name) for name in replicas)
    assert result == {"answer": f"{first} > {second} got: hello"}, call.stdout
    calls = ("Workflow.main", "FirstAgent.run", "SecondAgent.run")
    expected = Counter(qualified(folder, name) for name in calls)

    def recorded():
        spans = spans_of(recorder, call.json()["request_id"])
        return Counter(span["name"] for span in spans) == expected

    poll(recorded, timeout=SPANS_TIMEOUT, what=f"the request's calls {set(expected)}")


def test_new_app_agent_gets_no_database_url(recorder, deployed_starter):
    env_file = workflow_dir(deployed_starter) / ".env"
    assert not env_file.exists(), "the starter ships a .env"
    env = _replica_env(recorder, deployed_starter, "myagent")
    urls = [line for line in env if line.startswith("DATABASE_URL=")]
    assert urls == [], f"myagent's DATABASE_URL: {urls}"


def _grpc_modules(recorder, directory):
    """The generated gRPC modules in the folder each replica runs from, by replica."""
    if recorder.target == "venv":
        contexts = (
            VENV_DIR / "workspace" / workflow_group_id(directory) / "docker_container"
        )
        found = {
            context.name: {path.name for path in context.glob("*_pb2*.py")}
            for context in contexts.iterdir()
            if context.is_dir()
        }
    else:
        group = docker_group(recorder, directory)
        find = ["find", "/app", "-maxdepth", "1", "-name", "*_pb2*.py"]
        found = {
            container: set(
                docker(
                    recorder,
                    ["exec", container, *find, "-printf", "%f\\n"],
                    check=False,
                ).stdout.split()
            )
            for container in workflow_group_containers(recorder, group)
        }
    return {replica: modules for replica, modules in found.items() if modules}


def test_replicas_ship_only_the_local_controller_grpc_modules(
    recorder, deployed_starter
):
    replicas = _grpc_modules(recorder, deployed_starter)
    assert replicas, "no replica has any generated gRPC module"
    expected = {"local_controller_pb2.py", "local_controller_pb2_grpc.py"}
    assert replicas == dict.fromkeys(replicas, expected)


def test_agent_imports_packages_that_load_system_libraries(recorder, starter):
    """opencv-python loads libGL and GLib, and psycopg loads libpq, at import."""
    _add_to_my_agent(starter, "requirements: [opencv-python, psycopg2-binary, psycopg]")
    agent = workflow_dir(starter) / "agents" / "my_agent.py"
    agent.write_text(
        "import cv2\nimport psycopg\nimport psycopg2\n\n" + agent.read_text()
    )
    _deploy(recorder, starter)
    call = _test(recorder, starter)
    assert call.code == 0, call.output
    result = call.json()["results"][0]["result"]
    assert result == {"answer": "MyAgent got: hello"}, call.stdout


@pytest.mark.parametrize(
    ("requirement", "needs"),
    [
        ("grpcio-status==1.71.0", "protobuf>=5.26.1,<6.0.dev0"),
        ("grpcio-health-checking==1.86.1", "protobuf>=7.35.1,<8.0.0"),
    ],
)
def test_a_package_needing_another_protobuf_names_it(
    recorder, starter, requirement, needs
):
    """grpcio-status 1.71 needs a protobuf below the floor CanyonOS forces, and
    grpcio-health-checking 1.86.1 one above the cap it installs below."""
    _add_to_my_agent(starter, f"requirements: [{requirement}]")
    call = _deploy(recorder, starter, check=False)
    assert call.code != 0, call.output
    package = requirement.split("==")[0]
    expected = (
        f"✗ Root Cause: error: {package} needs {needs}, "
        "but CanyonOS installs protobuf>=6.31.1,<7."
    )
    assert expected in call.output.splitlines(), call.output


def test_unlaunchable_replica_names_its_agent(recorder, starter):
    _add_to_my_agent(starter, "resources: {cpu: 999}")
    call = _deploy(recorder, starter, check=False)
    assert call.code != 0, call.output
    agent = qualified(workflow_dir(starter), "MyAgent")
    assert f"{agent} could not start: " in call.output, call.output
    assert "CPUs" in call.output, call.output


@pytest.mark.usefixtures("refused_by_core")
def test_invalid_yaml_names_the_file_and_line(recorder, starter):
    llms = workflow_dir(starter) / "config" / "llms.yaml"
    text = llms.read_text()
    assert text.endswith("\n"), text
    llms.write_text(text + "models:\n  bad: x: y\n")
    broken_line = len(text.splitlines()) + 2
    call = _deploy(recorder, starter, check=False)
    assert call.code != 0, call.output
    expected = f"config/llms.yaml:{broken_line}: is not valid YAML"
    assert expected in call.output, call.output


@pytest.mark.usefixtures("refused_by_core")
def test_a_capped_llm_without_output_tokens_fails_the_deploy(recorder, starter):
    """With max_tokens 0 a cap could not be checked, and the gateway would fail every
    capped call."""
    llms = workflow_dir(starter) / "config" / "llms.yaml"
    llms.write_text(
        llms.read_text()
        + "capped:\n  model_id: gpt-4o-mini\n  max_tokens: 0\n"
        + "  agents:\n    MyAgent: 0.01\n"
    )
    call = _deploy(recorder, starter, check=False)
    assert call.code != 0, call.output
    expected = (
        "llms.yaml entry capped: max_tokens must be a positive number to enforce a cap"
    )
    assert expected in call.output, call.output


@pytest.mark.usefixtures("refused_by_core")
@pytest.mark.parametrize(
    ("version", "encoding"), [("3.9", "utf-8"), ("3.99", "utf-8-sig")]
)
def test_unsupported_python_version_names_the_file_and_value(
    recorder, starter, version, encoding
):
    """The 3.99 file starts with a UTF-8 BOM, which the message leaves out."""
    python_version = workflow_dir(starter) / ".python-version"
    python_version.write_text(f"{version}\n", encoding=encoding)
    call = _deploy(recorder, starter, check=False)
    assert call.code != 0, call.output
    expected = (
        f"✗ Root Cause: {workflow_name(workflow_dir(starter))}/.python-version says "
        f"'{version}', but agents need "
        "Python 3.10 to 3.15, written like 3.12 or 3.12.4."
    )
    assert expected in call.output.splitlines(), call.output


@pytest.mark.usefixtures("refused_by_core")
def test_utf16_python_version_asks_for_utf8(recorder, starter):
    """What Windows PowerShell 5 writes for `echo 3.12 > .python-version`."""
    (workflow_dir(starter) / ".python-version").write_text("3.12\n", encoding="utf-16")
    call = _deploy(recorder, starter, check=False)
    assert call.code != 0, call.output
    expected = (
        f"✗ Root Cause: {workflow_name(workflow_dir(starter))}/.python-version is not "
        "UTF-8 text; save it as UTF-8."
    )
    assert expected in call.output.splitlines(), call.output


@pytest.mark.parametrize(
    ("requirement", "expected"),
    [
        # Wheels for Python 3.8 to 3.11 only; its source needs distutils, gone in 3.12.
        (
            "numpy==1.24.0",
            "✗ Root Cause: `numpy==1.24.0` has no build for Python 3.12 on Linux, and "
            "the image can't compile it. Add `.python-version` or use a package with "
            "ready-built wheels.",
        ),
        # Source only, and its build needs PostgreSQL's pg_config.
        (
            "psycopg2==2.9.10",
            "✗ Root Cause: Building `psycopg2==2.9.10` needs `pg_config`, from a system "
            "library the agent image doesn't have. Use `psycopg2-binary` instead, which "
            "has it built in.",
        ),
    ],
)
def test_a_package_the_image_cant_build_names_why(
    recorder, starter, requirement, expected
):
    (workflow_dir(starter) / ".python-version").write_text("3.12\n")
    config = _manifest(starter)
    text = config.read_text()
    entrypoint = "    entrypoint: agents/my_agent.py\n"
    assert entrypoint in text, text
    config.write_text(
        text.replace(entrypoint, f"{entrypoint}    requirements: ['{requirement}']\n")
    )
    call = _deploy(recorder, starter, check=False)
    assert call.code != 0, call.output
    assert expected in call.output.splitlines(), call.output
