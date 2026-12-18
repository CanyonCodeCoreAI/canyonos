# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Every Redis container CanyonOS starts on Docker and EC2, this machine's
(global_controller.py) and each other machine's (reconciler/replicas.py): its `docker
run` flags and the command it runs."""

from canyonos_core.controller.utils import internal_tls
from canyonos_core.controller.utils.container_names import (
    docker_group_label_args,
    redis_data_volume,
)
from canyonos_core.controller.utils.redis_users import ACL_ENV

# The image of every Redis container, as on Kubernetes (packages/operator/internal/
# builders/redis.go): pinned, since a rotation's `CLIENT KILL ... MAXAGE` needs Redis 7.4,
# and `docker run` would take an older `redis:alpine` the machine has cached.
REDIS_IMAGE = "redis:7.4-alpine"
# Where a Redis container keeps its data: its data volume.
DATA_DIR = "/data"
# Its users (redis_users.py), on its data volume.
ACL_FILE = f"{DATA_DIR}/users.acl"
# The container that wrote ACL_FILE from its ACL_ENV, by its hostname: Docker's
# container ID.
ACL_WRITER_FILE = f"{DATA_DIR}/users.acl.written-by"
# Redis's own memory limit: 60% of its container's 512 MiB (resource_limit_args gives
# every container 512 MiB, Redis included), as on Kubernetes. The rest is headroom for
# the copy Redis makes when it rewrites its AOF. At this limit Redis refuses writes and
# never evicts a key (noeviction): a future or a route must never be dropped to make room.
# The Global Controller frees memory well before that (redis_memory.py).
MAXMEMORY = "300mb"
# Where it keeps the certificate it was given.
SERVER_TLS_DIR = "/tmp/canyonos-tls"
_SERVER_TLS_FILES = (
    (internal_tls.CA_CERT_ENV, "ca.crt"),
    (internal_tls.CERT_ENV, "tls.crt"),
    (internal_tls.KEY_ENV, "tls.key"),
)


def redis_run_args(host, run):
    """The `docker run` flags of the Redis container on `host` that keep its data: its
    data volume, made first with the workflow group's label (so `canyonos stop` finds
    it), and a restart setting, so Redis comes back with its machine or after a crash.
    `run(cmd)` runs a command on that machine. Raises RuntimeError when the volume can't
    be made."""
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
    """The command a Redis container runs on `port`, through the image's entrypoint, which
    starts Redis as its own user, not root. Its users and their passwords come from
    ACL_FILE (_acl_setup); none is ever on its command line. Every write is appended to
    its disk (as on Kubernetes), so a restart loses nothing. Its memory is limited to
    MAXMEMORY, with no eviction.

    With `tls`, Redis serves `port` over TLS alone and takes only clients with a
    certificate the workflow group's CA signed (_tls_setup)."""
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
    """Shell steps that give Redis its ACL_FILE. A new container writes it from the
    ACL_ENV its env file holds (redis_users.acl_env_file_args), even over one an earlier
    Redis of the workflow group left on the volume. A container Docker starts again keeps
    the file, which ACL SAVE rewrote with a rotation's passwords that its env does not
    have. A new container given no users fails to start: an empty ACL file would let
    anyone in as Redis's default user.

    Then the file goes to Redis's user, who rewrites it on ACL SAVE: Redis 8's
    entrypoint leaves a data volume holding a file it does not know as it is."""
    written_here = f'[ "$(cat {ACL_WRITER_FILE} 2>/dev/null)" = "$(hostname)" ]'
    write = (
        f'[ -n "${ACL_ENV}" ] && printf %s "${ACL_ENV}" | base64 -d > {ACL_FILE} '
        f"&& hostname > {ACL_WRITER_FILE}"
    )
    return [
        f"{{ {written_here} || {{ {write}; }}; }}",
        f"chown redis {DATA_DIR} {ACL_FILE}",
    ]
