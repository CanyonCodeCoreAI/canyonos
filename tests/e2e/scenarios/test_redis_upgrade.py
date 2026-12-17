# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A workflow group an older CanyonOS deployed runs a Redis with one password and no
users: `redis:alpine` with `--requirepass`, over TLS, its data in the container. A
deploy with this CanyonOS replaces it with a Redis that has users and keeps its keys,
each type with its time to live, and says so. helloworld deploys, then its Redis is
swapped for one as an older CanyonOS started it, holding a few keys, with the Global
Controller and the replicas gone, as when a stop could not finish; the next deploy moves the keys and the workflow answers. The cases
are steps on one fleet: once one fails, the rest are skipped."""

import json
from dataclasses import dataclass
from pathlib import Path

import pytest
import redis

from ..harness import (
    canyonos,
    deployment_group,
    docker,
    greets,
    poll,
    redis_client_files,
    redis_port,
    stage,
    stop_workflow_group,
    workflow_dir,
    workflow_group_containers,
    workflow_group_redis,
)
from ..workflows import load_workflow

pytestmark = pytest.mark.steps

DEPLOY_TIMEOUT = 1800
# The image an older CanyonOS ran its Redis on, unpinned.
OLD_IMAGE = "redis:alpine"
OLD_PASSWORD = "e2e-old-redis-password"
TLS_DIR = "/tmp/canyonos-tls"
# The keys the old Redis holds, by type.
STRING, HASH, LIST, SET, ZSET = (
    f"e2e:upgrade:{kind}" for kind in ("s", "h", "l", "e", "z")
)


@dataclass
class Fleet:
    """helloworld's folder and its Redis container's name."""

    dir: Path
    redis: str


@pytest.fixture(scope="module")
def fleet(request, recorder, images, tmp_path_factory) -> Fleet:
    """helloworld staged and deployed; stopped and cleaned afterwards, with any old
    Redis a failed step left behind."""
    parent = tmp_path_factory.mktemp("redis-upgrade")
    directory = stage(recorder, load_workflow("helloworld"), parent, {})
    holder: dict[str, str] = {}

    def tear_down():
        stop_workflow_group(recorder, directory, clean=True)
        if "redis" in holder:
            docker(
                recorder,
                ["rm", "-f", "-v", f"{holder['redis']}-before-upgrade"],
                check=False,
            )

    request.addfinalizer(tear_down)
    _deploy(recorder, directory)
    holder["group"] = deployment_group(recorder, directory)
    holder["redis"] = f"{holder['group']}-redis-localhost"
    return Fleet(dir=directory, redis=holder["redis"])


def _deploy(recorder, directory: Path, *flags: str):
    return canyonos(
        recorder,
        ["deploy", str(workflow_dir(directory)), *flags],
        cwd=directory,
        timeout=DEPLOY_TIMEOUT,
    )


def _old_command(port: int) -> list[str]:
    """The command an older CanyonOS ran its Redis with: TLS from the certificate in
    its environment, and the workflow group's one password."""
    writes = " && ".join(
        f'printf %s "${env}" | base64 -d > {TLS_DIR}/{name}'
        for env, name in (
            ("CANYONOS_TLS_CA_CERT", "ca.crt"),
            ("CANYONOS_TLS_CERT", "tls.crt"),
            ("CANYONOS_TLS_KEY", "tls.key"),
        )
    )
    return [
        "sh",
        "-c",
        f"umask 077 && mkdir -p {TLS_DIR} && {writes} && chown -R redis {TLS_DIR} && "
        f"exec docker-entrypoint.sh redis-server --port 0 --tls-port {port} "
        f"--tls-ca-cert-file {TLS_DIR}/ca.crt --tls-cert-file {TLS_DIR}/tls.crt "
        f"--tls-key-file {TLS_DIR}/tls.key --tls-auth-clients yes "
        '--requirepass "$CANYONOS_REDIS_PASSWORD"',
    ]


def _answers(store: redis.Redis) -> bool:
    try:
        return bool(store.ping())
    except redis.exceptions.ConnectionError:
        return False


def test_a_redis_an_older_canyonos_started_holds_keys(recorder, fleet, tmp_path):
    greets(recorder, fleet.dir, "before")
    group = deployment_group(recorder, fleet.dir)
    config = json.loads(
        docker(recorder, ["inspect", "-f", "{{json .}}", fleet.redis]).output
    )
    env = [
        entry for entry in config["Config"]["Env"] if entry.startswith("CANYONOS_TLS_")
    ]
    assert len(env) == 3, "the Redis has no certificate in its environment"
    env_file = tmp_path / "old-redis.env"
    env_file.write_text("\n".join([*env, f"CANYONOS_REDIS_PASSWORD={OLD_PASSWORD}"]))
    env_file.chmod(0o600)
    port = redis_port(recorder, fleet.dir)
    labels = [
        arg
        for name, value in config["Config"]["Labels"].items()
        for arg in ("--label", f"{name}={value}")
    ]
    # The Global Controller and the replicas gone, so the next deploy can't tear the
    # workflow group down and finds its old Redis still running.
    others = [
        name
        for name in workflow_group_containers(recorder, group, every=True)
        if name != fleet.redis
    ]
    docker(recorder, ["rm", "-f", *others])
    docker(recorder, ["rm", "-f", "-v", fleet.redis])
    docker(recorder, ["volume", "rm", f"{fleet.redis}-data"])
    docker(
        recorder,
        [
            "run",
            "-d",
            "--name",
            fleet.redis,
            "--network",
            config["HostConfig"]["NetworkMode"],
            *labels,
            "-p",
            f"127.0.0.1:{port}:{port}",
            "--env-file",
            str(env_file),
            OLD_IMAGE,
            *_old_command(port),
        ],
    )
    files = redis_client_files(recorder, fleet.dir)
    assert files, "the workflow group's Redis takes plaintext"
    old = redis.Redis(
        host="127.0.0.1",
        port=port,
        password=OLD_PASSWORD,
        decode_responses=True,
        ssl=True,
        ssl_ca_certs=files["ca"],
        ssl_certfile=files["cert"],
        ssl_keyfile=files["key"],
    )
    poll(lambda: _answers(old), timeout=30, interval=1, what="the old Redis")
    old.set(STRING, "kept", ex=3600)
    old.hset(HASH, mapping={"a": "1", "b": "2"})
    old.rpush(LIST, "x", "y", "x")
    old.sadd(SET, "p", "q")
    old.zadd(ZSET, {"low": 1, "high": 2.5})


def test_a_deploy_moves_its_keys_to_a_redis_with_users(recorder, fleet):
    # -v: the whole log of the Global Controller, which moves the keys.
    deploy = _deploy(recorder, fleet.dir, "-v")
    assert "was started by an older CanyonOS" in deploy.output, deploy.output[-3000:]
    assert "keys from the Redis an older CanyonOS started" in deploy.output
    store = workflow_group_redis(recorder, fleet.dir)
    assert store.get(STRING) == "kept"
    assert 0 < store.ttl(STRING) <= 3600
    assert store.hgetall(HASH) == {"a": "1", "b": "2"}
    assert store.lrange(LIST, 0, -1) == ["x", "y", "x"]
    assert store.smembers(SET) == {"p", "q"}
    assert store.zrange(ZSET, 0, -1, withscores=True) == [("low", 1.0), ("high", 2.5)]
    command = docker(
        recorder, ["inspect", "-f", "{{json .Config.Cmd}}", fleet.redis]
    ).output
    assert "--aclfile" in command
    gone = docker(recorder, ["inspect", f"{fleet.redis}-before-upgrade"], check=False)
    assert gone.code != 0, "the old Redis container is still there"
    greets(recorder, fleet.dir, "after")
