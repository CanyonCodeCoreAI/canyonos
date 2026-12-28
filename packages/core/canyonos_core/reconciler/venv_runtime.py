# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""venv: each replica runs as a process on this machine, from the venv its workflow's
build made. Reached through `orchestrator.runtime()`."""

import collections
import json
import os
import sys
from functools import partial

from canyonos_core.agent_build import build_venvs, generate_build_contexts
from canyonos_core.controller.controller_context import _is_local_host
from canyonos_core.controller.utils import internal_ca
from canyonos_shared.config_env import read_dotenv
from canyonos_core.controller.utils.container_names import container_name, docker_name
from canyonos_core.controller.utils.env_file import is_proxy_variable
from canyonos_core.controller.utils.redis_client import PASSWORD_ENV
from canyonos_core.llm_gateway.hooks import GATEWAY_PORT, PROXY_PORT
from canyonos_core.reconciler.providers.shared_utils.resource_limits import (
    DEFAULT_MEMORY_MB,
)
from canyonos_core.reconciler.replicas import (
    PROCESSES_DIR,
    _clear_stale_status,
    finish_launch,
    prepare_replica_redis,
    process_pid,
    replica_env,
    start_process,
    stop_process,
)
from canyonos_core.stub_generator import (
    BUNDLE_ENV_FILE,
    BUNDLE_VENV_LINK,
    gateway_venv_dir,
)
from canyonos_shared.agent_image import REPLICA_COMMAND

# A venv replica's LLM gateway and proxy listen on this machine too.
CLAIMED_PORT_FIELDS: tuple[str, ...] = ("host_port", "gateway_port", "proxy_port")
# Below the ports Linux and macOS give outgoing connections (from 32768 and from 49152).
FIRST_CLAIMED_PORT: int = 20051
# Nothing starts the Global Controller's process again when it crashes.
RESTARTS_ON_FAILURE: bool = False
# The Global Controller runs this machine's metrics collector as a thread.
RUNS_COLLECTOR_CONTAINER: bool = False


def agent_builder(workspace, manifest, config):
    """Generate the agents' build contexts and return the function that, given a list to
    add its build processes to, builds their venvs and the LLM gateway's."""
    generate_build_contexts(manifest, config, workspace)
    # Outside the core image, only the workspace has these stubs.
    sys.path.append(os.path.join(workspace, "grpc_stubs"))
    return partial(build_venvs, workspace, config)


def publishes_port(machine):
    """True: a venv replica listens on a port of this machine."""
    return True


def launch(
    controller,
    machine,
    agent_spec,
    host_port,
    replica_id,
    replica_uid,
    gateway_port=GATEWAY_PORT,
    proxy_port=PROXY_PORT,
):
    """Start a replica as a process on this machine on `host_port`, its LLM gateway and
    proxy on `gateway_port` and `proxy_port`, and return its record."""
    agent_name = agent_spec["name"]
    host = machine["private_host"]
    container = container_name(replica_id)
    redis_host = "127.0.0.1"
    proxy_ca_bundle = os.path.join(PROCESSES_DIR, container, "proxy", "ca-bundle.pem")
    # A process left under this name has no record, like an orphaned container.
    stop_process(container)
    redis_port, machine_redis = prepare_replica_redis(
        controller, host, machine.get("user")
    )
    agent_host, agent_port = "127.0.0.1", host_port
    address = f"{agent_host}:{agent_port}"
    _clear_stale_status(machine_redis, host, address, container)
    env = replica_env(
        controller,
        agent_spec,
        replica_uid,
        agent_host,
        agent_port,
        redis_host,
        redis_port,
        _is_local_host(host),
        gateway_port,
        proxy_port,
        proxy_ca_bundle,
    )
    cwd = os.path.join(
        controller.workspace, "docker_container", docker_name(agent_name)
    )
    env_file = controller.env_file_of(agent_spec)
    workflow_env = {
        name: value
        for name, value in (read_dotenv(env_file) if env_file else {}).items()
        if not is_proxy_variable(name)
    }
    with open(os.path.join(cwd, BUNDLE_ENV_FILE)) as f:
        bundle_env = json.load(f)
    command = [
        os.path.realpath(os.path.join(cwd, BUNDLE_VENV_LINK)) + "/bin/python",
        *REPLICA_COMMAND,
    ]
    resources = agent_spec["resources"]
    start_process(
        container,
        [*command, "--port", str(host_port)],
        {
            # Nothing else from this environment: it holds the CA's key.
            "PATH": os.environ["PATH"],
            "HOME": os.environ["HOME"],
            **workflow_env,
            **env,
            PASSWORD_ENV: os.environ[PASSWORD_ENV],
            **internal_ca.certificate_env([container, "127.0.0.1"]),
            **bundle_env,
            "CANYONOS_LC_PORT": str(host_port),
            "CANYONOS_GATEWAY_PORT": str(gateway_port),
            "CANYONOS_PROXY_PORT": str(proxy_port),
            "CANYONOS_PROXY_CA_BUNDLE": proxy_ca_bundle,
            "CANYONOS_GATEWAY_PYTHON": os.path.join(
                gateway_venv_dir(), "bin", "python"
            ),
            "CANYONOS_MEMORY_LIMIT_MB": str(
                resources.get("memory") or DEFAULT_MEMORY_MB
            ),
            "CANYONOS_CPU_LIMIT": str(resources["cpu"]),
        },
        cwd,
    )
    return finish_launch(
        controller,
        machine,
        agent_spec,
        replica_id,
        replica_uid,
        host_port,
        host_port,
        address,
        publishes_port(machine),
        redis_host,
        redis_port,
        log_tail,
    )


def remove_container(controller, record):
    """Kill a replica's process; one already gone is not an error."""
    container = record.get("container_name")
    if not container:
        return
    stop_process(container)


def is_running(controller, record):
    """True if the replica's process is running."""
    return process_pid(record["container_name"]) is not None


def log_tail(run_cmd, record, lines):
    """Return the last `lines` lines (a number or `all`) of the replica process's output.
    Raises RuntimeError with the reason if they can't be read."""
    path = os.path.join(PROCESSES_DIR, record["container_name"], "output.log")
    try:
        with open(path) as f:
            return [
                line.rstrip("\n")
                for line in collections.deque(
                    f, maxlen=None if lines == "all" else int(lines)
                )
            ]
    except FileNotFoundError:
        raise RuntimeError(f"no output log at {path}") from None
