# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Find Redis values more than one process overwrites. `record` watches every Redis
container while a CI job runs and writes which client wrote which key, never values;
`report` lists each key pattern whose values two processes overwrote, as a check on the
commit in CI. It never fails.

Usage: redis_writers.py record <out-dir> | redis_writers.py report <dir>...
"""

import fnmatch
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.request
from collections import defaultdict
from itertools import dropwhile
from pathlib import Path

WRITES_FILE = "redis-writes.jsonl"
ACCEPTED = Path(__file__).with_name("redis_shared_keys.json")
TEST_CLIENTS = ("e2e-test", "gateway_check")
# No CanyonOS Redis user may run MONITOR or CLIENT LIST, so the recorder signs in as its own.
MONITOR_USER = "e2e-monitor"
MONITOR_PASSWORD = secrets.token_hex(16)
# Where a Redis container keeps the certificate it was given (redis_client.SERVER_TLS_DIR).
REDIS_CLI_TLS = [
    "--tls",
    "--cacert",
    "/tmp/canyonos-tls/ca.crt",
    "--cert",
    "/tmp/canyonos-tls/tls.crt",
    "--key",
    "/tmp/canyonos-tls/tls.key",
]
# Which arguments after the command name are the keys it overwrites whole.
WHOLE_KEY = {
    **dict.fromkeys(
        ("SET", "SETEX", "PSETEX", "GETSET", "LTRIM", "PERSIST")
        + ("EXPIRE", "PEXPIRE", "EXPIREAT", "PEXPIREAT"),
        slice(0, 1),
    ),
    "DEL": slice(None),
    "UNLINK": slice(None),
    "MSET": slice(None, None, 2),
    "RENAME": slice(0, 2),
    "RENAMENX": slice(0, 2),
}
# Which arguments after the key are the fields or members a command overwrites.
PER_FIELD = {
    "HSET": slice(None, None, 2),
    "HMSET": slice(None, None, 2),
    "HSETNX": slice(0, 1),
    "ZADD": slice(1, None, 2),
    **dict.fromkeys(("HDEL", "SADD", "SREM", "ZREM"), slice(None)),
}
ZADD_OPTIONS = {"NX", "XX", "GT", "LT", "CH", "INCR"}
MONITOR_LINE = re.compile(r"\S+ \[\d+ (\S+)\] (.*)")
ARGUMENT = re.compile(r'"((?:[^"\\]|\\.)*)"')


def redis_cli(
    container: str, port: int | str, tls: bool, user: str = "", password: str = ""
) -> list[str]:
    """`docker` arguments that run redis-cli in the Redis `container` on its `port`,
    signed in as `user` when given and, with `tls`, with the container's own certificate."""
    return [
        "exec",
        *(["-e", f"REDISCLI_AUTH={password}"] if user else []),
        container,
        "redis-cli",
        *(["--user", user] if user else []),
        *(REDIS_CLI_TLS if tls else []),
        "-p",
        str(port),
    ]


def _overwrites(args: list[str]) -> list[tuple[str, str | None]]:
    """The (key, field) pairs the command in `args` overwrites; field is None for the whole key."""
    command = args[0].upper()
    if command.endswith("STORE"):
        command = "SET"
    if command in WHOLE_KEY:
        return [(key, None) for key in args[1:][WHOLE_KEY[command]]]
    if command not in PER_FIELD:
        return []
    rest = args[2:]
    if command == "ZADD":
        rest = list(dropwhile(lambda arg: arg.upper() in ZADD_OPTIONS, rest))
    return [(args[1], field) for field in rest[PER_FIELD[command]]]


def _watch(redis: str, cli: list[str], monitor: subprocess.Popen, note) -> None:
    """Note each write the MONITOR process `monitor` on the Redis container `redis`
    shows, under its client's name: from CLIENT LIST once MONITOR is on, then from each
    CLIENT SETNAME. Writes inside Lua are the EVAL caller's, the line just before."""
    monitor.stdout.readline()
    clients = subprocess.run([*cli, "CLIENT", "LIST"], capture_output=True, text=True)
    names = dict(re.findall(r" addr=(\S+) .* name=(\S+)", clients.stdout))
    caller = None
    for line in monitor.stdout:
        monitored = MONITOR_LINE.match(line)
        if not monitored:
            continue
        address, args = monitored[1], ARGUMENT.findall(monitored[2])
        caller = caller if address == "lua" else address
        if [arg.upper() for arg in args[:2]] == ["CLIENT", "SETNAME"]:
            names[caller] = args[2]
        name = names.get(caller)
        for key, field in _overwrites(args):
            note((redis, key, field, args[0].upper(), name or caller, bool(name)))


def record(out_dir: str) -> None:
    """Until killed, watch each running Redis container with MONITOR, attaching again
    when one appears or restarts, and append each new
    [redis, key, field, command, writer, named] to <out_dir>/redis-writes.jsonl."""
    seen: set[tuple] = set()
    lock = threading.Lock()
    monitors: dict[str, subprocess.Popen] = {}
    with (Path(out_dir) / WRITES_FILE).open("w") as out:

        def note(write: tuple) -> None:
            with lock:
                if write not in seen:
                    seen.add(write)
                    out.write(json.dumps(write) + "\n")
                    out.flush()

        while True:
            listed = subprocess.run(
                [
                    "docker",
                    "ps",
                    "--no-trunc",
                    "--format",
                    '{{.Names}}\t{{.Image}}\t{{.Label "com.docker.compose.project"}}\t{{.Command}}',
                ],
                capture_output=True,
                text=True,
            )
            for line in listed.stdout.splitlines():
                redis, image, group, command = line.split("\t", 3)
                running = monitors.get(redis)
                if not image.startswith("redis") or (
                    running and running.poll() is None
                ):
                    continue
                port = re.search(r"--(tls-)?port ([1-9]\d*)", command)
                target = (redis, port[2] if port else 6379, bool(port and port[1]))
                cli = ["docker", *redis_cli(*target)]
                if group:
                    # A workflow group's controller user, from its login volume, creates the recorder's.
                    login = subprocess.run(
                        [
                            "docker",
                            "run",
                            "--rm",
                            "-v",
                            f"{group}-redis-login:/s:ro",
                            "--entrypoint",
                            "cat",
                            image,
                            "/s/controller",
                        ],
                        capture_output=True,
                        text=True,
                    )
                    controller = redis_cli(*target, "controller", login.stdout.strip())
                    created = subprocess.run(
                        [
                            "docker",
                            *controller,
                            "ACL",
                            "SETUSER",
                            MONITOR_USER,
                            "on",
                            f">{MONITOR_PASSWORD}",
                            "+monitor",
                            "+client|list",
                        ],
                        capture_output=True,
                        text=True,
                    )
                    if created.stdout.strip() != "OK":
                        continue
                    cli = [
                        "docker",
                        *redis_cli(*target, MONITOR_USER, MONITOR_PASSWORD),
                    ]
                monitors[redis] = subprocess.Popen(
                    [*cli, "MONITOR"],
                    stdout=subprocess.PIPE,
                    text=True,
                )
                threading.Thread(
                    target=_watch,
                    args=(redis, cli, monitors[redis], note),
                    daemon=True,
                ).start()
            time.sleep(1)


def report(dirs: list[str]) -> None:
    """Print a Markdown table of each key pattern whose values two non-test processes
    overwrote in one recording, unless redis_shared_keys.json accepts it, and of each unnamed
    writer; in GitHub Actions, also post it as the `Redis shared writers` check on the commit."""
    accepted = json.loads(ACCEPTED.read_text())
    conflicts, unnamed, files = set(), set(), 0
    for path in sorted(p for d in dirs for p in Path(d).rglob(WRITES_FILE)):
        files += 1
        writers = defaultdict(lambda: defaultdict(set))
        for line in path.read_text().splitlines():
            redis, key, field, _, writer, named = json.loads(line)
            if not named:
                unnamed.add((redis, writer))
            elif writer.split(":")[0] not in TEST_CLIENTS:
                writers[redis, key][field].add(writer)
        for (_, key), fields in writers.items():
            everyone = set().union(*fields.values())
            if None in fields and len(everyone) > 1:
                conflicts.add((key, "", tuple(sorted(everyone))))
                continue
            conflicts.update(
                (key, field, tuple(sorted(names)))
                for field, names in fields.items()
                if len(names) > 1
            )
    # Groups by key pattern: each `:` part holding a digit or a dot (an id, a port, an agent) becomes `*`.
    groups = defaultdict(lambda: (set(), set()))
    for key, field, names in conflicts:
        values, writers = groups[
            ":".join(
                "*" if re.search(r"[\d.]", part) else part for part in key.split(":")
            )
        ]
        values.add((key, field))
        writers.update(re.sub(r":.*", ":*", name) for name in names)
    shown = {
        key: (values, writers)
        for key, (values, writers) in sorted(groups.items())
        if not any(
            fnmatch.fnmatchcase(key, entry["key"])
            and all(
                any(
                    fnmatch.fnmatchcase(writer, allowed) for allowed in entry["writers"]
                )
                for writer in writers
            )
            for entry in accepted
        )
    }
    title = (
        f"{len(shown)} key patterns written by more than one process, "
        f"{len(unnamed)} unnamed writers"
    )
    summary = "\n".join(
        [
            f"{len(groups) - len(shown)} accepted, in {files} recordings.",
            "",
            "| Key pattern | Values | Writers |",
            "|---|---|---|",
            *(
                f"| `{key}` | {len(values)} | {', '.join(f'`{w}`' for w in sorted(writers))} |"
                for key, (values, writers) in shown.items()
            ),
            "",
            *(
                f"- `{address}` wrote to `{redis}` with no client name"
                for redis, address in sorted(unnamed)
            ),
        ]
    )
    print(title, summary, sep="\n\n")
    if os.environ.get("GITHUB_ACTIONS"):
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        check = {
            "name": "Redis shared writers",
            "head_sha": event.get("pull_request", {})
            .get("head", {})
            .get("sha", os.environ["GITHUB_SHA"]),
            "conclusion": "neutral" if shown or unnamed else "success",
            "output": {"title": title, "summary": summary},
        }
        urllib.request.urlopen(
            urllib.request.Request(
                f"{os.environ['GITHUB_API_URL']}/repos/{os.environ['GITHUB_REPOSITORY']}/check-runs",
                data=json.dumps(check).encode(),
                headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}"},
            )
        )


if __name__ == "__main__":
    if sys.argv[1] == "record":
        record(sys.argv[2])
    else:
        report(sys.argv[2:])
