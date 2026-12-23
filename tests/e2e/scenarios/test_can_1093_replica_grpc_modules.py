# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A deployed agent's replica ships the Local Controller's generated gRPC modules, the
only gRPC contract it uses, and no others."""

import pytest

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    VENV_DIR,
    canyonos,
    deployment_group,
    docker,
    stop_workflow_group,
    workflow_dir,
    workflow_group_containers,
    workflow_group_id,
)


@pytest.fixture
def starter(recorder, images, tmp_path):
    """The workflow group folder of a deployed `canyonos new-app` workflow, stopped and
    cleaned afterwards."""
    directory = tmp_path / "starter"
    workflow_dir(directory).mkdir(parents=True)
    canyonos(recorder, ["new-app"], cwd=workflow_dir(directory))
    try:
        canyonos(
            recorder,
            [
                "deploy",
                "--target",
                recorder.target,
                str(workflow_dir(directory)),
                "--serve",
                "false",
            ],
            cwd=directory,
            timeout=DEPLOY_TIMEOUT,
        )
        yield directory
    finally:
        stop_workflow_group(recorder, directory, clean=True)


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
        group = deployment_group(recorder, directory)
        found = {
            container: set(
                docker(
                    recorder,
                    [
                        "exec",
                        container,
                        "find",
                        "/app",
                        "-maxdepth",
                        "1",
                        "-name",
                        "*_pb2*.py",
                        "-printf",
                        "%f\\n",
                    ],
                    check=False,
                ).stdout.split()
            )
            for container in workflow_group_containers(recorder, group)
        }
    return {replica: modules for replica, modules in found.items() if modules}


def test_replicas_ship_only_the_local_controller_grpc_modules(recorder, starter):
    replicas = _grpc_modules(recorder, starter)
    assert replicas, "no replica has any generated gRPC module"
    expected = {"local_controller_pb2.py", "local_controller_pb2_grpc.py"}
    assert replicas == dict.fromkeys(replicas, expected)
