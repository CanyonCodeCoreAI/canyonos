# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A running workflow group checked against the replica contract,
packages/core/canyonos_core/controller/replica_contract.json, the same way on every
target: each replica's record and the keys around it in the workflow group's Redis, the
env the replica runs with, and the ID the calls it ran carry. It also checks core's
replica_id against the contract's example IDs, which the operator's envtest suites
check its redisstate.ReplicaID against.

cases/test_8_replica_contract.py runs it on Docker and venv. On Kubernetes,
scripts/kind/e2e.sh runs this file, which reads each pod's env with `kubectl exec`:

    python tests/e2e/replica_contract.py --namespace <ns> --redis-port <forwarded port> \\
        [--redis-username <user>] --redis-password <password> [--certificate-dir <dir>] \\
        [--request-id <id>]
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import redis

from canyonos_core.controller.utils.replica_identity import (
    AGENT_ENV,
    UID_ENV,
    replica_id,
)
from canyonos_core.reconciler.providers.shared_utils.llm_gateway_env import (
    _llm_gateway_env_vars,
)
from canyonos_core.reconciler.replicas import PROCESSES_DIR
from canyonos_shared.targets import TARGETS

CONTRACT_PATH = (
    Path(__file__).resolve().parents[2]
    / "packages/core/canyonos_core/controller/replica_contract.json"
)
ENDPOINT_AGENT_NAME = "endpoint"

# A replica's env, from its record; None when it cannot be read.
EnvOf = Callable[[dict[str, str]], "dict[str, str] | None"]


def contract() -> dict:
    return json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))


def problems(
    redis_client: redis.Redis,
    target: str,
    env_of: EnvOf,
    *,
    request_id: str | None = None,
    ignored: Callable[[str], bool] = lambda name: False,
) -> Iterator[str]:
    """One line for each way the workflow group in `redis_client` breaks the contract on
    `target`, and for each of the contract's example IDs that core's replica_id does not
    build. `env_of` reads a replica's env; `ignored` names env the platform adds that no
    orchestrator sets, such as Kubernetes' service links."""
    terms = contract()
    keys = terms["keys"]
    others = [name for name in TARGETS if name != target]
    pattern = re.compile(terms["replica_id"]["pattern"])
    records = {}
    for key in sorted(redis_client.scan_iter("agent_instance:*")):
        record = redis_client.hgetall(key)
        if record.get("address"):  # one without is still starting
            records[key.removeprefix("agent_instance:")] = record
    if not records:
        yield "no replica has a finished record"
    for example in terms["replica_id"]["examples"]:
        agent, uid, wanted = example["agent"], example["uid"], example["replica_id"]
        built = replica_id(agent, uid)
        if built != wanted:
            yield f"replica_id makes {built} of {agent} and {uid}, not {wanted}"

    for name, record in records.items():
        agent = record.get("agent_name", "")
        yield from _record_problems(terms, target, others, pattern, name, record)
        replica_set = keys["replica_set"].replace("<agent>", agent)
        if not redis_client.sismember(replica_set, name):
            yield f"{name}: not in {replica_set}"
        kind = "endpoint" if agent == ENDPOINT_AGENT_NAME else "agent"
        env = env_of(record)
        if env is None:
            yield f"{name}: its env could not be read"
            continue
        yield from _env_problems(
            terms, target, others, kind, name, record, env, ignored
        )

    if target == "venv":
        # Every venv process listens on this machine, so no two may share a port.
        claims = {}
        for name, record in records.items():
            for field in ("host_port", "gateway_port", "proxy_port"):
                claims.setdefault(record[field], []).append(f"{name} {field}")
        for port, claimed in sorted(claims.items()):
            if len(claimed) > 1:
                yield f"port {port} is claimed by {' and '.join(claimed)}"

    addresses = {record["address"] for record in records.values()}
    for agent in sorted(redis_client.smembers(keys["routing_agents"])):
        routed = json.loads(redis_client.hget(keys["routing_addresses"], agent) or "[]")
        for address in routed:
            if address not in addresses:
                yield f"{keys['routing_addresses']} sends {agent} to {address}, which no record has"

    if request_id:
        for future_id in sorted(redis_client.smembers(f"request:{request_id}:futures")):
            ran_on = redis_client.hget(f"future:{future_id}", "agent")
            if ran_on and ran_on not in records:
                yield f"call {future_id} ran on {ran_on}, which has no record"


def _record_problems(terms, target, others, pattern, name, record):
    fields = terms["record"]
    if record.get("replica_id") != name:
        yield f"{name}: its record says replica_id {record.get('replica_id')!r}"
    if not pattern.fullmatch(name):
        yield f"{name}: not {terms['replica_id']['format']}"
    if record.get("agent_name") and record.get("replica_uid"):
        built = replica_id(record["agent_name"], record["replica_uid"])
        if built != name:
            yield f"{name}: its agent and replica_uid make {built}"
    for field in [*fields["both"], *fields[target]]:
        if field not in record:
            yield f"{name}: its record has no {field}"
    known = {*fields["both"], *fields[target], *fields["sometimes"][target]}
    for field in sorted(set(record) - known):
        where = next(
            (
                f"only on {other}"
                for other in others
                if field in fields[other] or field in fields["sometimes"][other]
            ),
            "in no contract",
        )
        yield f"{name}: its record has {field}, {where}"


def _env_problems(terms, target, others, kind, name, record, env, ignored):
    spec = terms["env"][kind]
    gateway = terms["llm_gateway_env"]
    if target == "venv":
        gateway = _llm_gateway_env_vars(
            int(record["gateway_port"]),
            int(record["proxy_port"]),
            f"{PROCESSES_DIR}/{record['container_name']}/proxy/ca-bundle.pem",
        )
    for variable in [*spec["both"], *spec["image"], *spec[target]]:
        if variable not in env:
            yield f"{name} ({kind}): no {variable} in its env"
    known = {
        *spec["both"],
        *spec["image"],
        *spec["optional"],
        *spec[target],
        *terms["set_by_user"],
    }
    for variable in sorted(env):
        checked = variable.startswith("CANYONOS_") or variable in gateway
        if checked and variable not in known and not ignored(variable):
            where = next(
                (f"only on {other}" for other in others if variable in spec[other]),
                "in no contract",
            )
            yield f"{name} ({kind}): {variable} is in its env, {where}"
    for variable, value in gateway.items():
        if variable in env and variable in known and env[variable] != value:
            yield f"{name} ({kind}): {variable} is {env[variable]!r}, not {value!r}"
    if AGENT_ENV in env and UID_ENV in env:
        built = replica_id(env[AGENT_ENV], env[UID_ENV])
        if built != name:
            yield f"{name} ({kind}): its env makes it {built}"


def _service_links(namespace: str) -> Callable[[str], bool]:
    """Whether an env name is one of the variables Kubernetes adds to every pod for
    each Service of `namespace` (<NAME>_SERVICE_HOST, <NAME>_PORT_6379_TCP, ...)."""
    names = subprocess.run(
        ["kubectl", "-n", namespace, "get", "services", "-o", "name"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    prefixes = tuple(
        name.removeprefix("service/").upper().replace("-", "_") + "_" for name in names
    )

    def ignored(variable: str) -> bool:
        if not variable.startswith(prefixes):
            return False
        rest = variable.removeprefix(
            next(prefix for prefix in prefixes if variable.startswith(prefix))
        )
        # Every replica sets CANYONOS_REDIS_PORT itself, which overrides the link's.
        return rest.startswith(("SERVICE_", "PORT_")) or (
            rest == "PORT" and variable != "CANYONOS_REDIS_PORT"
        )

    return ignored


def _pod_env(namespace: str) -> EnvOf:
    def env_of(record: dict[str, str]) -> dict[str, str] | None:
        run = subprocess.run(
            ["kubectl", "-n", namespace, "exec", record["container_name"], "--", "env"],
            capture_output=True,
            text=True,
        )
        if run.returncode:
            return None
        return dict(
            line.split("=", 1) for line in run.stdout.splitlines() if "=" in line
        )

    return env_of


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--redis-port", type=int, required=True)
    parser.add_argument("--redis-username")
    parser.add_argument("--redis-password")
    parser.add_argument(
        "--certificate-dir",
        help="ca.crt, tls.crt and tls.key of a client certificate, for a Redis that "
        "takes only mutual TLS",
    )
    parser.add_argument("--request-id")
    args = parser.parse_args()
    tls = {}
    if args.certificate_dir:
        folder = Path(args.certificate_dir)
        tls = {
            "ssl": True,
            "ssl_ca_certs": str(folder / "ca.crt"),
            "ssl_certfile": str(folder / "tls.crt"),
            "ssl_keyfile": str(folder / "tls.key"),
        }
    redis_client = redis.Redis(
        host="127.0.0.1",
        port=args.redis_port,
        username=args.redis_username,
        password=args.redis_password,
        decode_responses=True,
        **tls,
    )
    found = list(
        problems(
            redis_client,
            "kubernetes",
            _pod_env(args.namespace),
            request_id=args.request_id,
            ignored=_service_links(args.namespace),
        )
    )
    for line in found:
        print(line)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
