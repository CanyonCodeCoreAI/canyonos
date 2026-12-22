# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Generate the agents' build contexts and build what their replicas run from: Docker
images, or venvs on venv. `canyonos deploy` and the in-cluster build use it."""

import glob
import json
import logging
import os
import subprocess
import sys
from functools import partial

from canyonos_core.controller.utils.container_names import docker_name, image_name
from canyonos_core.controller.utils.docker_utils import docker_available
from canyonos_core.schema import workflow_names

logger = logging.getLogger(__name__)


def _get_package_dir():
    """Return the absolute path to the canyonos package directory."""
    return os.path.dirname(os.path.abspath(__file__))


def normalize_requirements(agent_spec):
    """Return an agent's `requirements` list; the schema already checked its shape."""
    return list(agent_spec.get("requirements") or [])


def write_bake_file(bake_targets, bake_file_path, platform, push_to=None):
    """Write a docker-buildx-bake JSON file describing all build targets.

    Context paths are written absolute: `docker buildx bake` resolves relative
    `context` values against the invocation cwd (not the bake file's own
    directory), so an absolute path sidesteps that ambiguity entirely.

    `push_to` is (registry, tag) for a remote builder: each image is pushed straight
    to the registry from there, as there is no Docker daemon here to load it into.
    """

    def tags(target):
        if push_to is None:
            return [target["image_name"]]
        registry, tag = push_to
        return [f"{registry.rstrip('/')}/{target['image_name']}:{tag}"]

    bake_config = {
        "target": {
            target["name"]: {
                "context": os.path.abspath(target["context"]),
                "dockerfile": "Dockerfile",
                "tags": tags(target),
                "platforms": [platform],
                # Uncompressed: these images stay in this Docker, and EC2 transfers compress their own stream.
                "output": [
                    "type=docker,compression=uncompressed"
                    if push_to is None
                    else "type=registry"
                ],
                # type=docker could be changed to tarring it up, which would be
                # faster but skipped because that change would alter canyonos deploy
            }
            for target in bake_targets
        }
    }
    with open(bake_file_path, "w") as f:
        json.dump(bake_config, f, indent=2)
    return bake_file_path


def generate_build_contexts(manifest, config, workspace):
    """Generate stubs, compile gRPC protos and generate a Docker context for every
    agent, from its own workflow's folder; return their bake targets."""
    package_dir = _get_package_dir()

    # -------------------------------------------------------------- #
    #  Step 1: Compile gRPC protobuf stubs, shared by every image     #
    # -------------------------------------------------------------- #
    grpc_stubs_dir = os.path.join(workspace, "grpc_stubs")
    os.makedirs(grpc_stubs_dir, exist_ok=True)

    proto_dir = os.path.join(package_dir, "controller", "proto")
    proto_files = glob.glob(os.path.join(proto_dir, "*.proto"))

    for proto_file in proto_files:
        logger.info("Compiling gRPC proto: %s", proto_file)
        subprocess.run(
            [
                sys.executable,
                "-m",
                "grpc_tools.protoc",
                f"-I{proto_dir}",
                f"--python_out={grpc_stubs_dir}",
                f"--grpc_python_out={grpc_stubs_dir}",
                proto_file,
            ],
            check=True,
        )

    # Every replica imports these, and generate_docker copies only what is here, so
    # without them the images would build and every replica would crash on start.
    missing_grpc_stubs = [
        stub
        for stub in ("local_controller_pb2.py", "local_controller_pb2_grpc.py")
        if not os.path.isfile(os.path.join(grpc_stubs_dir, stub))
    ]
    if missing_grpc_stubs:
        raise RuntimeError(
            f"Build failed: compiling the protos in {proto_dir} wrote no "
            f"{' or '.join(missing_grpc_stubs)}, which every replica imports. "
            "This CanyonOS install is incomplete."
        )

    from canyonos_core.stub_generator import generate_stub, generate_docker

    bake_targets = []
    for workflow in workflow_names(workspace):
        workflow_dir = os.path.join(workspace, workflow)

        # ---------------------------------------------------------- #
        #  Step 2: Generate Python stubs from the agents' functions   #
        # ---------------------------------------------------------- #
        agent_specs = [
            agent_spec
            for agent_spec in manifest.agents
            if agent_spec.workflow == workflow
        ]
        # Keyed by the stub's own basename, which is the entrypoint's: the stub is
        # written to `stubs/<entrypoint>` below.
        stub_entrypoints = {
            os.path.basename(agent_spec.entrypoint): agent_spec.entrypoint
            for agent_spec in agent_specs
        }
        stub_paths = []
        for agent_spec in agent_specs:
            output_path = os.path.join(workflow_dir, "stubs", agent_spec.entrypoint)
            os.makedirs(os.path.dirname(output_path), exist_ok=True)
            logger.info("Generating stub: %s -> %s", agent_spec.name, output_path)
            generate_stub(agent_spec, output_path)
            stub_paths.append(output_path)

        # ---------------------------------------------------------- #
        #  Step 3: Generate Docker contexts                           #
        # ---------------------------------------------------------- #
        for agent_spec in config.get("agents", []):
            if agent_spec["workflow"] != workflow:
                continue
            agent_name = agent_spec["name"]
            # Every key read below is one the schema requires and has checked,
            # down to the file being on disk -- an agent that cannot be built
            # fails the deploy rather than dropping quietly out of it.
            agent_files = {
                hosted["name"]: os.path.join(workflow_dir, hosted["entrypoint"])
                for hosted in agent_spec.get("agents", [agent_spec])
            }
            docker_context = os.path.join(
                workspace, "docker_container", docker_name(agent_name)
            )
            logger.info("Generating Docker context for '%s'", agent_name)
            generate_docker(
                agent_name,
                agent_files,
                output_dir=docker_context,
                grpc_stubs_dir=grpc_stubs_dir,
                stub_files=stub_paths,
                workflow_dir=workflow_dir,
                requirements=normalize_requirements(agent_spec),
                stub_entrypoints=stub_entrypoints,
            )

            bake_targets.append(
                {
                    "name": docker_name(agent_name),
                    "service": agent_name,
                    "context": docker_context,
                    "image_name": image_name(agent_name),
                }
            )
    return bake_targets


def _run_tracked(cmd, processes, **popen_kwargs):
    """Run `cmd`, adding its process to `processes`; raises if it fails."""
    build = subprocess.Popen(cmd, **popen_kwargs)
    processes.append(build)
    if build.wait():
        raise subprocess.CalledProcessError(build.returncode, cmd)


def build_venvs(workspace, config, processes):
    """Build the venv of every toy bundle `generate_build_contexts` generated a context for, then the
    LLM gateway's, one at a time, adding each build process to `processes`."""
    from canyonos_core.stub_generator import build_bundle_venv, build_gateway_venv

    run = partial(_run_tracked, processes=processes)
    for spec in config["agents"]:
        build_bundle_venv(
            os.path.join(workspace, "docker_container", docker_name(spec["name"])),
            os.path.join(workspace, spec["workflow"]),
            normalize_requirements(spec),
            run,
        )
    build_gateway_venv(run)


def build_images(workspace, bake_targets, platform, processes):
    """Build every agent image `generate_build_contexts` generated a Docker context for, adding each
    build process to `processes`; raises if any of them fails."""
    if not bake_targets:
        logger.info("No Docker images to build.")
    elif docker_available() and docker_available(("docker", "buildx", "version")):
        docker_container_dir = os.path.join(workspace, "docker_container")
        os.makedirs(docker_container_dir, exist_ok=True)
        bake_file_path = os.path.join(docker_container_dir, "docker-bake.json")
        write_bake_file(bake_targets, bake_file_path, platform)

        target_names = [target["name"] for target in bake_targets]
        logger.info(
            "Building %d Docker image(s) via `docker buildx bake`.",
            len(bake_targets),
        )
        _run_tracked(
            ["docker", "buildx", "bake", "--file", bake_file_path, *target_names],
            processes,
        )
    else:
        logger.info(
            "Building %d Docker image(s) via sequential `docker build`: docker buildx "
            "is unavailable.",
            len(bake_targets),
        )
        for target in bake_targets:
            logger.info("Building Docker image: %s", target["image_name"])
            _run_tracked(
                [
                    "docker",
                    "build",
                    "--platform",
                    platform,
                    "-t",
                    target["image_name"],
                    target["context"],
                ],
                processes,
            )

    logger.info("Build complete.")
    return bake_targets
