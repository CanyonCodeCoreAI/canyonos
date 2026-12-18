# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Keep a replica's output after its container or machine is gone.

The agent container's command runs this module, which runs the Local Controller as a
child and passes the child's stdout and stderr through unchanged, so `docker logs` and
the pod's log read as before. It also appends each line to the replica's output stream in its machine's
Redis, `replica:<replica_id>:output`, once a second. When the child stops, even on a
crash or an out-of-memory kill, it reads the pipes to their end and sends the last lines
before it exits with the child's exit code. A traceback printed as the child dies is
kept.

The Global Controller moves the lines to the CanyonOS API's database at each poll
(otel_writer.store_replica_output) and deletes them from Redis. There they follow the
retention of every other log, and `canyonos logs <agent>` reads the lines of replicas
that stopped.

Agent images import it flat, as `canyonos_replica_output`.
"""

import json
import os
import signal
import subprocess
import sys
import threading
import time

try:
    from canyonos_core.controller.utils import replica_identity
    from canyonos_core.controller.utils.redis_client import (
        REQUEST_KEY_TTL_SECONDS,
        RedisClient,
    )
except ImportError:
    import canyonos_replica_identity as replica_identity
    from redis_client import REQUEST_KEY_TTL_SECONDS, RedisClient

# A replica's output stream: `replica:<replica_id>:output`. Agents may write it
# (redis_users.AGENT_WRITE_KEYS).
KEY_PATTERN = "replica:*:output"
# The field of a stream entry that holds the line, as JSON: {"t": epoch seconds, "s":
# "stdout" or "stderr", "b": the line}.
ENTRY_FIELD = "e"
# A stream keeps at most this many lines, its newest, while the database is away.
MAX_STREAM_LINES = 5000
# One line is cut to this many characters.
MAX_LINE_CHARACTERS = 16_000
# Lines waiting to be sent while Redis does not answer; the oldest go first.
MAX_PENDING_LINES = 5000
SEND_INTERVAL_SECONDS = 1.0
# How long the last lines may take to reach Redis once the child stopped.
FINAL_SEND_SECONDS = 5.0
REDIS_TIMEOUT_SECONDS = 2.0


def output_key(replica_id):
    """The Redis stream that holds `replica_id`'s output."""
    return f"replica:{replica_id}:output"


def replica_of(key):
    """The replica ID of an output stream's key."""
    return key[len("replica:") : -len(":output")]


class _Sender:
    """Collects lines and appends them to the output stream from a thread of its own, so
    a slow or absent Redis never holds up the child's output."""

    def __init__(self, client, key):
        self._client = client
        self._key = key
        self._pending = []
        self._lock = threading.Lock()
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def add(self, iostream, line):
        """Queue one line read from `iostream` ("stdout" or "stderr")."""
        entry = {"t": time.time(), "s": iostream, "b": line[:MAX_LINE_CHARACTERS]}
        with self._lock:
            self._pending.append(json.dumps(entry))
            del self._pending[:-MAX_PENDING_LINES]

    def _run(self):
        while not self._stopped.wait(SEND_INTERVAL_SECONDS):
            self.send()

    def send(self):
        """Append the queued lines to the stream; on a Redis error, keep them for the
        next try. Returns whether nothing is left to send."""
        with self._lock:
            lines, self._pending = self._pending, []
        if not lines:
            return True
        try:
            pipe = self._client.pipeline(transaction=False)
            for line in lines:
                pipe.xadd(
                    self._key,
                    {ENTRY_FIELD: line},
                    maxlen=MAX_STREAM_LINES,
                    approximate=True,
                )
            pipe.expire(self._key, REQUEST_KEY_TTL_SECONDS)
            pipe.execute()
            return True
        except Exception:
            with self._lock:
                self._pending[:0] = lines
                del self._pending[:-MAX_PENDING_LINES]
            return False

    def close(self):
        """Stop the thread and send what is left, trying for up to FINAL_SEND_SECONDS."""
        self._stopped.set()
        self._thread.join()
        deadline = time.monotonic() + FINAL_SEND_SECONDS
        while not self.send() and time.monotonic() < deadline:
            time.sleep(0.2)


def _pass_through(pipe, out, iostream, sender):
    """Copy the child's `pipe` to `out` line by line, and queue each line, until the
    pipe ends."""
    for raw in iter(pipe.readline, b""):
        try:
            out.write(raw)
            out.flush()
        except (OSError, ValueError):
            pass
        sender.add(iostream, raw.decode(errors="replace").rstrip("\r\n"))
    pipe.close()


def supervise(replica_id, command, redis_host, redis_port):
    """Run `command` as a child with its output passed through and kept in Redis, and
    forward SIGTERM and SIGINT to it. Returns the child's exit code; a child a signal
    killed gives 128 + that signal, as a shell does."""
    sender = _Sender(
        RedisClient(
            host=redis_host, port=redis_port, timeout=REDIS_TIMEOUT_SECONDS
        ).client,
        output_key(replica_id),
    )
    # In a process group of its own, so what it started can be ended once it stopped.
    child = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda signum, frame: child.send_signal(signum))
    readers = [
        threading.Thread(
            target=_pass_through,
            args=(child.stdout, sys.stdout.buffer, "stdout", sender),
            daemon=True,
        ),
        threading.Thread(
            target=_pass_through,
            args=(child.stderr, sys.stderr.buffer, "stderr", sender),
            daemon=True,
        ),
    ]
    for reader in readers:
        reader.start()
    code = child.wait()
    # What the child started, such as its LLM gateway, holds the pipes open and would
    # have died with the container: end it now, so the pipes close and the container
    # exits before the reconciler removes the stopped replica with a kill.
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    # A process that left the child's group may still hold the pipes: wait only so long.
    deadline = time.monotonic() + FINAL_SEND_SECONDS
    for reader in readers:
        reader.join(max(0.0, deadline - time.monotonic()))
    sender.close()
    return 128 - code if code < 0 else code


def main(argv):
    """`python canyonos_replica_output.py <script> [args]`, the agent container's
    command: run `python <script> [args]` supervised, or in its place when the replica
    has no ID or its logs are off (`logs: false`)."""
    command = [sys.executable, *argv]
    replica_id = replica_identity.from_environment()
    logs_enabled = os.environ.get("CANYONOS_LOGS_ENABLED", "true").lower() == "true"
    if not replica_id or not logs_enabled:
        os.execv(sys.executable, command)
    sys.exit(
        supervise(
            replica_id,
            command,
            os.environ.get("CANYONOS_REDIS_HOST", "localhost"),
            int(os.environ.get("CANYONOS_REDIS_PORT", 6379)),
        )
    )


if __name__ == "__main__":
    main(sys.argv[1:])
