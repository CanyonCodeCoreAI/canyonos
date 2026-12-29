# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""CanyonOS model access through the LLM gateway: an OpenAI SDK call to the host of
CANYONOS_MODEL_URL is caught by the proxy, recorded and priced, and carries the
workflow attribution headers, which no other host gets; without the variable, the call
passes by as before. LLM_UPSTREAM_OVERRIDES sends calls to a stand-in for the hosts it
maps and no other. The checkout's gateway runs in a container of the agent base
image, beside a Redis, and model_access_check.py makes the calls from inside it."""

import uuid
from pathlib import Path

from canyonos_core.stub_generator import agent_base_image

from ..certificates import write_certificates
from ..harness import REPO_ROOT, docker

MODEL_HOST = "models.canyonos.test"
# Resolves to the passthrough's stand-in in the check's container.
OPENROUTER_HOST = "openrouter.ai"
CHECK = Path(__file__).parent.parent / "model_access_check.py"
CORE = REPO_ROOT / "packages" / "core" / "canyonos_core"
SHARED = REPO_ROOT / "packages" / "core" / "shared" / "canyonos_shared"
# The checkout's gateway where an agent image has it: the package, the flat modules it
# falls back to, and canyonos_shared, which they import.
GATEWAY_FILES = {
    SHARED: "/gateway/canyonos_shared",
    CORE / "__init__.py": "/gateway/canyonos_core/__init__.py",
    CORE / "llm_gateway": "/gateway/canyonos_core/llm_gateway",
    CORE / "controller" / "governance.py": "/gateway/canyonos_governance.py",
    CORE / "controller" / "utils" / "redis_client.py": "/gateway/redis_client.py",
    CORE
    / "controller"
    / "utils"
    / "internal_tls.py": "/gateway/canyonos_internal_tls.py",
}
REDIS_IMAGE = "redis:7-alpine"
CLIENT_PACKAGES = ["openai==3.65.0", "redis==8.1.0"]


def test_model_access_calls_are_caught_and_attributed(recorder, tmp_path):
    certs = tmp_path / "certs"
    certs.mkdir()
    write_certificates(certs, MODEL_HOST, "model", OPENROUTER_HOST)
    name = f"canyonos-model-access-{uuid.uuid4().hex[:8]}"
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
                "--add-host",
                f"{MODEL_HOST}:127.0.0.1",
                "--add-host",
                f"{OPENROUTER_HOST}:127.0.0.1",
                "-e",
                f"MODEL_HOST={MODEL_HOST}",
                "-e",
                f"REDIS_HOST={redis}",
                *(
                    argument
                    for source, target in {
                        **GATEWAY_FILES,
                        CHECK: "/check/model_access_check.py",
                        certs: "/check/certs",
                    }.items()
                    for argument in ("-v", f"{source}:{target}:ro")
                ),
                agent_base_image(str(tmp_path)),
                "sh",
                "-c",
                "pip install --quiet --root-user-action=ignore "
                f"{' '.join(CLIENT_PACKAGES)} && python /check/model_access_check.py",
            ],
            timeout=600,
        )
        print(check.stdout)
    finally:
        docker(recorder, ["rm", "-f", redis], check=False)
        docker(recorder, ["network", "rm", name], check=False)
