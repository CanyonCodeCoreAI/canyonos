# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Every Redis container CanyonOS starts on Docker and EC2, this machine's
(canyon_orchestrator.py) and each other machine's (reconciler/replicas.py): its `docker
run` flags and the command it runs."""

from canyonos_core.controller.utils import internal_tls
from canyonos_core.controller.utils.container_names import (
    docker_group_label_args,
    redis_data_volume,
)
from canyonos_core.controller.utils.redis_users import ACL_ENV

# Pinned: a rotation's `CLIENT KILL ... MAXAGE` needs Redis 7.4.
REDIS_IMAGE = "redis:7.4-alpine"
DATA_DIR = "/data"
ACL_FILE = f"{DATA_DIR}/users.acl"
# The hostname, Docker's container ID, of the container that wrote ACL_FILE.
ACL_WRITER_FILE = f"{DATA_DIR}/users.acl.written-by"
# 60% of the container's 512 MiB; the rest is headroom for AOF rewrites.
MAXMEMORY = "300mb"
# Where it keeps the certificate it was given.
SERVER_TLS_DIR = "/tmp/canyonos-tls"
_SERVER_TLS_FILES = (
    (internal_tls.CA_CERT_ENV, "ca.crt"),
    (internal_tls.CERT_ENV, "tls.crt"),
    (internal_tls.KEY_ENV, "tls.key"),
)


def redis_run_args(host, run):
    """The `docker run` flags that keep the data of the Redis container on `host`: its
    data volume, made first with the workflow group's label, and a restart policy. `run`
    runs a command there; raises RuntimeError when the volume can't be made."""
    volume = redis_data_volume(host)
    result = run(["docker", "volume", "create", *docker_group_label_args(), volume])
    if result.returncode != 0:
        raise RuntimeError(
            f"Could not create Redis's data volume {volume} on {host}: "
            f"{(result.stderr or result.stdout or '').strip()}"
        )
    return ["-v", f"{volume}:{DATA_DIR}", "--restart", "unless-stopped"]


def remove_redis_volume(host, run):
    """Remove the data volume of the Redis container on `host`, once that container is
    gone; returns an error to report, or None (a volume already gone included)."""
    volume = redis_data_volume(host)
    result = run(["docker", "volume", "rm", volume])
    if result.returncode != 0 and "no such volume" not in (result.stderr or "").lower():
        return f"docker volume rm {volume}: {(result.stderr or '').strip()}"
    return None


def redis_server_command(port, tls=False):
    """The command a Redis container runs on `port`, as its own user: users from
    ACL_FILE, every write appended to disk, memory capped at MAXMEMORY with no eviction,
    and with `tls`, TLS alone for clients the workflow group's CA signed."""
    command = ["redis-server", "--appendonly", "yes", "--dir", DATA_DIR]
    command += ["--maxmemory", MAXMEMORY, "--maxmemory-policy", "noeviction"]
    command += ["--aclfile", ACL_FILE]
    if tls:
        command += redis_tls_args(port)
    else:
        command += ["--port", str(port)]
    setup = ["umask 077", *(_tls_setup() if tls else []), *_acl_setup()]
    return [
        "sh",
        "-c",
        f"{' && '.join(setup)} && exec docker-entrypoint.sh {' '.join(command)}",
    ]


def redis_tls_args(port, tls_dir=SERVER_TLS_DIR):
    """The redis-server flags that serve `port` over TLS alone, to clients with a
    certificate the workflow group's CA signed, the certificate files being in `tls_dir`."""
    return [
        "--port",
        "0",
        "--tls-port",
        str(port),
        "--tls-ca-cert-file",
        f"{tls_dir}/ca.crt",
        "--tls-cert-file",
        f"{tls_dir}/tls.crt",
        "--tls-key-file",
        f"{tls_dir}/tls.key",
        "--tls-auth-clients",
        "yes",
    ]


def _tls_setup():
    """Shell steps that write the certificate the container was given
    (internal_ca.certificate_env_file_args) to files Redis's user reads."""
    writes = [
        f'printf %s "${env_name}" | base64 -d > {SERVER_TLS_DIR}/{file_name}'
        for env_name, file_name in _SERVER_TLS_FILES
    ]
    return [f"mkdir -p {SERVER_TLS_DIR}", *writes, f"chown -R redis {SERVER_TLS_DIR}"]


def _acl_setup():
    """Shell steps that give Redis's user its ACL_FILE: a new container writes it from
    its ACL_ENV, and fails to start without one; a container Docker restarts keeps the
    file, which ACL SAVE may have rewritten with a rotation's passwords."""
    written_here = f'[ "$(cat {ACL_WRITER_FILE} 2>/dev/null)" = "$(hostname)" ]'
    write = (
        f'[ -n "${ACL_ENV}" ] && printf %s "${ACL_ENV}" | base64 -d > {ACL_FILE} '
        f"&& hostname > {ACL_WRITER_FILE}"
    )
    return [
        f"{{ {written_here} || {{ {write}; }}; }}",
        f"chown redis {DATA_DIR} {ACL_FILE}",
    ]
