# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The LLM gateway behind a company network: CANYONOS_CA_FILE adds a company CA to the
bundle the gateway writes, beside its own, and CANYONOS_UPSTREAM_PROXY sends every call
the gateway and its proxy make through a company proxy, while agents' calls still reach
the gateway first. The checkout's gateway runs in a container of the agent base image,
beside a Redis, and company_network_check.py makes the calls from inside it. A toy
replica's package install, which runs before its gateway is up, goes through the
company proxy too. That a `.env`'s proxy variables never reach a replica, every deploy
of the suite shows (harness.PROXY_PROBE)."""

import uuid
from pathlib import Path

from canyonos_core.reconciler.providers.shared_utils.llm_gateway_env import (
    _llm_gateway_env_vars,
)
from canyonos_core.stub_generator import agent_base_image, generate_docker

from ..certificates import write_certificates
from ..harness import docker
from .test_model_access import GATEWAY_FILES, MODEL_HOST, REDIS_IMAGE

CHECK = Path(__file__).parent.parent / "company_network_check.py"
GATEWAY_PYTHON = "/opt/canyonos-gateway/bin/python"


def test_gateway_works_behind_a_company_proxy(recorder, tmp_path):
    certs = tmp_path / "certs"
    certs.mkdir()
    write_certificates(certs, MODEL_HOST, "model")
    name = f"canyonos-company-network-{uuid.uuid4().hex[:8]}"
    redis = f"{name}-redis"
    docker(recorder, ["network", "create", name])
    try:
        docker(
            recorder,
            ["run", "-d", "--rm", "--name", redis, "--network", name, REDIS_IMAGE],
        )
        check = docker(
            recorder,
            [
                "run",
                "--rm",
                "--network",
                name,
                "-e",
                f"MODEL_HOST={MODEL_HOST}",
                "-e",
                f"REDIS_HOST={redis}",
                *(
                    argument
                    for source, target in {
                        **GATEWAY_FILES,
                        CHECK: "/check/company_network_check.py",
                        certs: "/check/certs",
                    }.items()
                    for argument in ("-v", f"{source}:{target}:ro")
                ),
                agent_base_image(str(tmp_path)),
                GATEWAY_PYTHON,
                "/check/company_network_check.py",
            ],
            timeout=600,
        )
        print(check.stdout)
    finally:
        docker(recorder, ["rm", "-f", redis], check=False)
        docker(recorder, ["network", "rm", name], check=False)


def test_toy_install_goes_through_the_company_proxy(recorder, tmp_path):
    workflow = tmp_path / "workflow"
    workflow.mkdir()
    agent = workflow / "agent.py"
    agent.write_text("class ToyAgent:\n    pass\n")
    context = tmp_path / "context"
    generate_docker(
        "company_network.toy",
        {"company_network.ToyAgent": agent.name},
        output_dir=str(context),
        workflow_dir=str(workflow),
    )
    # The agent's process, which the start script ends by running, stands in: it prints
    # the proxy it gets.
    (context / "canyonos_replica_output.py").write_text(
        'import os\nprint(os.environ["HTTPS_PROXY"])\n'
    )
    check = docker(
        recorder,
        [
            "run",
            "--rm",
            "-e",
            f"MODEL_HOST={MODEL_HOST}",
            # As a replica starts: the variables naming its gateway's proxy and bundle.
            *(
                argument
                for name, value in _llm_gateway_env_vars().items()
                for argument in ("-e", f"{name}={value}")
            ),
            "-v",
            f"{context}:/app:ro",
            "-v",
            f"{CHECK}:/check/company_network_check.py:ro",
            agent_base_image(str(workflow)),
            GATEWAY_PYTHON,
            "/check/company_network_check.py",
            "toy-install",
        ],
        timeout=600,
    )
    print(check.stdout)
