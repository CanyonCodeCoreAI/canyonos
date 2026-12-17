# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Keeps every model call's cost either recorded or counted as missing.

The gateway sends its cost and token writes through `LEDGER`. A write that Redis does
not take because it is down, slow or full is kept in memory and sent again every
RETRY_SECONDS, for up to KEEP_SECONDS. When more than MAX_KEPT writes wait, the oldest
is dropped. A dropped write is counted and logged. Kept writes are lost if the gateway
process exits.

`LEDGER` also counts, per workflow, the model calls whose cost the gateway could not
record, with a reason. It adds them up in memory and sends them to
`request:cost_gaps:<workflow>` in the main machine's Redis every RETRY_SECONDS. The
counts sit under `request:` because the agent's Redis user may write only there
(redis_users.py); no request id has that form.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import Counter, defaultdict, deque
from typing import Callable, NamedTuple, Optional

import redis

try:
    from canyonos_core.controller.utils.redis_client import WRITE_ONCE_SECONDS
except ImportError:
    from redis_client import WRITE_ONCE_SECONDS

log = logging.getLogger("llm_gateway")

# Per workflow name: each reason's count of calls, and the USD amounts below.
GAPS_KEY = "request:cost_gaps:{workflow}"
# Per workflow name: TLS connections the proxy passed on without looking inside, by host.
HOSTS_KEY = "request:cost_gaps:{workflow}:hosts"

# A 200 response with no token usage: recorded as 0 tokens.
NO_USAGE = "no_usage"
# A TLS connection to a host the proxy does not decrypt, so a model call in it is not seen.
UNKNOWN_HOST = "unknown_host"
# A call without an x-canyonos-future-id header: its tokens are on no future.
NO_FUTURE_ID = "no_future_id"
# USD cost of the calls without a future id.
NO_FUTURE_ID_COST = "no_future_id_cost"
# A call to a model CanyonOS has no price for: it costs $0 in every total.
NO_PRICE = "no_price"
# A call that ended after cleanup locked its request, and its USD cost.
LATE_CALLS = "late_calls"
LATE_COST = "late_cost"
# A cost or token write dropped after KEEP_SECONDS or when too many waited, and its USD cost.
LOST_WRITES = "lost_writes"
LOST_COST = "lost_cost"

# How often kept writes are sent again and counts are sent to Redis.
RETRY_SECONDS = 2
# How long a write Redis did not take is kept before it is dropped.
KEEP_SECONDS = 300
# The most writes kept at once; past it the oldest is dropped.
MAX_KEPT = 10_000
# The most hosts counted per workflow between two sends; the rest count under OTHER_HOSTS.
MAX_HOSTS = 200
OTHER_HOSTS = "(other hosts)"
# Redis errors that mean "try again later": the server is unreachable, slow, loading,
# running a long script, out of memory or a read-only replica after a failover.
# redis-py raises its own class for most replies; BUSY still arrives as text.
_RETRY_LATER_ERRORS = (
    redis.ConnectionError,
    redis.TimeoutError,
    redis.AuthenticationError,
    redis.exceptions.OutOfMemoryError,
    redis.exceptions.ReadOnlyError,
    redis.exceptions.MasterDownError,
    redis.exceptions.TryAgainError,
)
_RETRY_LATER_REPLIES = ("BUSY", "OOM", "LOADING", "READONLY", "MASTERDOWN", "TRYAGAIN")


def written_key() -> str:
    """A key unique to one write, so a write sent again after its reply was lost is not
    applied twice (redis_client.write_unless_locked's `once_key`). Under `request:` for
    the agent's Redis user; it expires after redis_client.WRITE_ONCE_SECONDS."""
    return f"request:written:{uuid.uuid4().hex}"


def workflow_of(agent: Optional[str]) -> str:
    """The workflow name of `agent` (`<workflow>.<agent>`)."""
    return (agent or "").partition(".")[0] or "unknown"


def retry_later(error: Exception) -> bool:
    """Whether a write that failed with `error` may succeed if sent again later."""
    if isinstance(error, _RETRY_LATER_ERRORS):
        return True
    return isinstance(error, redis.ResponseError) and str(error).startswith(
        _RETRY_LATER_REPLIES
    )


def _new_counts() -> defaultdict[str, defaultdict[str, float]]:
    return defaultdict(lambda: defaultdict(float))


class _Kept(NamedTuple):
    kept_at: float
    what: str
    write: Callable[[], object]
    workflow: str
    cost: float


class Ledger:
    """The gateway's kept writes and its counts of calls with missing cost."""

    def __init__(self):
        self._lock = threading.Lock()
        self._kept: deque[_Kept] = deque()
        self._counts: defaultdict[str, defaultdict[str, float]] = _new_counts()
        self._hosts: defaultdict[str, Counter] = defaultdict(Counter)
        # Counts whose send failed without a reply, with the once-key the send also
        # wrote: Redis may have added them, so they are added again only if it did not.
        self._unsure = None
        self._redis = None
        self._started = False

    def start(self, client) -> None:
        """Send counts to `client`, the main machine's Redis, and retry kept writes, from
        a background thread."""
        self._redis = client
        if self._started:
            return
        self._started = True
        threading.Thread(target=self._loop, name="cost-ledger", daemon=True).start()

    def count(self, workflow: str, field: str, amount: float = 1) -> None:
        """Add `amount` to `field` of the workflow's counts."""
        if amount:
            with self._lock:
                self._counts[workflow][field] += amount

    def count_host(self, workflow: str, host: str) -> None:
        """Count one connection to `host` that the proxy did not look inside."""
        with self._lock:
            hosts = self._hosts[workflow]
            if host not in hosts and len(hosts) >= MAX_HOSTS:
                host = OTHER_HOSTS
            hosts[host] += 1
            self._counts[workflow][UNKNOWN_HOST] += 1

    def write(
        self,
        what: str,
        write: Callable[[], object],
        workflow: str,
        cost: float = 0.0,
        later: bool = False,
    ) -> None:
        """Run `write` now, unless `later` or writes already wait. If Redis does not take
        it, keep it and send it again for up to KEEP_SECONDS. `what` names it in logs, and
        `workflow` and `cost` count it if it is dropped. Any other error is raised."""
        with self._lock:
            waiting = bool(self._kept)
        if not later and not waiting:
            try:
                write()
                return
            except Exception as error:
                if not retry_later(error):
                    raise
                log.warning(
                    "Redis did not take %s, so it is kept and sent again for up to %ds: %s",
                    what,
                    KEEP_SECONDS,
                    error,
                )
        self._keep(_Kept(time.monotonic(), what, write, workflow, cost))

    def _keep(self, kept: _Kept) -> None:
        with self._lock:
            self._kept.append(kept)
            dropped = self._kept.popleft() if len(self._kept) > MAX_KEPT else None
        if dropped:
            self._lose(dropped, f"more than {MAX_KEPT} writes were waiting")

    def _lose(self, kept: _Kept, why: str) -> None:
        log.error("Dropped %s because %s", kept.what, why)
        self.count(kept.workflow, LOST_WRITES)
        self.count(kept.workflow, LOST_COST, kept.cost)

    def _loop(self) -> None:
        while True:
            time.sleep(RETRY_SECONDS)
            try:
                self._send_kept()
                self._send_counts()
            except Exception:
                log.exception("The cost ledger failed a pass")

    def _send_kept(self) -> None:
        """Send kept writes, oldest first, until Redis refuses one again."""
        sent = 0
        while True:
            with self._lock:
                if not self._kept:
                    break
                kept = self._kept.popleft()
            if time.monotonic() - kept.kept_at > KEEP_SECONDS:
                self._lose(kept, f"Redis did not take it within {KEEP_SECONDS}s")
                continue
            try:
                kept.write()
                sent += 1
            except Exception as error:
                if not retry_later(error):
                    self._lose(kept, f"Redis refused it: {error}")
                    continue
                with self._lock:
                    self._kept.appendleft(kept)
                break
        if sent:
            log.info("Sent %d kept cost writes to Redis", sent)

    def _send_counts(self) -> None:
        """Add the counts gathered since the last send to Redis; on failure keep them."""
        if self._redis is not None and self._unsure is not None:
            counts, hosts, once_key = self._unsure
            try:
                applied = self._redis.exists(once_key)
            except Exception:
                return
            self._unsure = None
            if not applied:
                self._merge(counts, hosts)
        with self._lock:
            counts, self._counts = self._counts, _new_counts()
            hosts, self._hosts = self._hosts, defaultdict(Counter)
        if not counts and not hosts:
            return
        if self._redis is None:
            self._merge(counts, hosts)
            return
        once_key = written_key()
        pipe = self._redis.pipeline(transaction=True)
        pipe.set(once_key, "1", ex=WRITE_ONCE_SECONDS)
        for workflow, fields in counts.items():
            key = GAPS_KEY.format(workflow=workflow)
            for field, amount in fields.items():
                pipe.hincrbyfloat(key, field, amount)
        for workflow, by_host in hosts.items():
            key = HOSTS_KEY.format(workflow=workflow)
            for host, amount in by_host.items():
                pipe.hincrby(key, host, amount)
        try:
            pipe.execute()
        except Exception as error:
            if isinstance(error, (redis.ConnectionError, redis.TimeoutError)):
                # The reply may have been lost after Redis added the counts.
                self._unsure = (counts, hosts, once_key)
            elif retry_later(error):
                self._merge(counts, hosts)
            else:
                log.error(
                    "Redis refused the missing-cost counts, so they are lost: %s", error
                )

    def _merge(self, counts, hosts) -> None:
        with self._lock:
            for workflow, fields in counts.items():
                for field, amount in fields.items():
                    self._counts[workflow][field] += amount
            for workflow, by_host in hosts.items():
                self._hosts[workflow].update(by_host)


# The gateway's one ledger: hooks.py and budget writes use it, and so does the proxy,
# which runs in the gateway's process.
LEDGER = Ledger()
