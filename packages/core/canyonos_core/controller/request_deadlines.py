# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The Global Controller's check of every open request: how long it has run, how long
it has waited on a person, and the expiry of its keys while it waits.

A request may run for its workflow's max running time, 1 hour by default. Time while a
question waits on a person does not count. That covers input(), review gates and
budget approvals. Each question keeps its own wait limit. All the time a request waits
on a person may add up to its workflow's max waiting time, 7 days by default. Past
either limit the request ends: its root call fails with the reason, and its waiting
questions are closed.

The check keeps each request's clock in `request:<id>:clock` on every machine's Redis,
so a call waiting on another call's result can stop its own timeout while a person is
asked (future.wait_for_result). While a request is open, it renews the expiry of the
request's keys every RENEW_SECONDS, so a long review, or a workflow whose max running
time is over a day, keeps its data.
"""

import json
import logging
import time

from canyonos_core.controller import governance
from canyonos_core.controller.utils import request_end
from canyonos_core.controller.utils.redis_client import (
    OPEN_REQUESTS_KEY,
    REQUEST_KEY_TTL_SECONDS,
    request_clock_key,
)
from canyonos_core.llm_gateway.budget import REQUEST_KEYS as BUDGET_KEYS

logger = logging.getLogger(__name__)

# How often the expiry of a waiting request's keys is renewed to REQUEST_KEY_TTL_SECONDS.
RENEW_SECONDS = 3600


def _text(value):
    return value.decode("utf-8") if isinstance(value, bytes) else value


def _now_ms():
    return time.time_ns() // 1_000_000


def _questions(raw_entries):
    """The entries of a request's waiting list that read as questions."""
    questions = []
    for raw in raw_entries or []:
        try:
            entry = json.loads(_text(raw))
        except (TypeError, ValueError):
            continue
        if isinstance(entry, dict):
            questions.append(entry)
    return questions


def _is_live(question, now_ms):
    """Whether someone still waits for the question's answer: it has no wait limit, or
    its limit has not passed. The CanyonOS API lists the same ones."""
    expires_at = question.get("expires_at")
    return expires_at is None or expires_at > now_ms


def request_keys(client, request_id):
    """Every key of `request_id` in one machine's Redis, as cleanup deletes them."""
    future_ids = [
        _text(fid) for fid in client.smembers(f"request:{request_id}:futures")
    ]
    return [
        f"request:{request_id}:futures",
        f"request:{request_id}:future",
        f"request:{request_id}:context",
        f"request:{request_id}:waiting",
        request_clock_key(request_id),
        *(f"request:{request_id}:{part}" for part in BUDGET_KEYS),
        f"affinity:{request_id}",
        *(
            key
            for fid in future_ids
            for key in (
                f"future:{fid}",
                f"future:{fid}:children",
                f"future:{fid}:consumers",
                f"future:{fid}:model",
                f"future:{fid}:logs",
            )
        ),
    ]


def _renew(clients, request_id):
    """Give every key of `request_id`, on every machine, REQUEST_KEY_TTL_SECONDS again."""
    for client in clients:
        try:
            pipe = client.client.pipeline(transaction=False)
            for key in request_keys(client, request_id):
                pipe.expire(key, REQUEST_KEY_TTL_SECONDS)
            pipe.execute()
        except Exception as e:
            logger.warning("Could not renew the keys of request %s: %s", request_id, e)


def _write_clock(pipe, request_id, fields):
    """Add the write of a request's clock `fields`, with its expiry, to `pipe`."""
    pipe.hset(request_clock_key(request_id), mapping=fields)
    pipe.expire(request_clock_key(request_id), REQUEST_KEY_TTL_SECONDS)


class _ClockWrites:
    """The clock writes of one check, one pipeline for each Redis, each sent once at
    the end of the check: one round trip per Redis, not one per request."""

    def __init__(self, main):
        self.main = main
        self._pipes = {}

    def to(self, client):
        """The pipeline for `client`, a RedisClient."""
        if id(client) not in self._pipes:
            self._pipes[id(client)] = (
                client,
                client.client.pipeline(transaction=False),
            )
        return self._pipes[id(client)][1]

    def send(self):
        for client, pipe in self._pipes.values():
            try:
                pipe.execute()
            except Exception as e:
                if client is self.main:
                    raise
                logger.warning("Could not copy request clocks to a Redis: %s", e)


def _limits(main):
    """Each workflow's max running and waiting time, in seconds, by workflow name."""
    return {
        key: {
            _text(name): int(float(_text(value)))
            for name, value in main.client.hgetall(key).items()
        }
        for key in (
            governance.MAX_RUNNING_SECONDS_KEY,
            governance.MAX_WAITING_SECONDS_KEY,
        )
    }


def check_open_requests(main, clients, end_request):
    """Check every request in OPEN_REQUESTS_KEY on the `main` Redis, a RedisClient:
    keep its clock on every Redis in `clients`, renew its keys while it waits, and call
    `end_request(request_id, root_id, message)` for one past a limit. Requests that
    finished, or whose keys are gone, leave the set.

    Returns each request still open whose root call a replica took, as (request_id,
    root_id, agent, method, taken_by, taken_started_at), for LostRootCalls.check, so
    the open requests are read once per pass."""
    opened = main.client.zrange(OPEN_REQUESTS_KEY, 0, -1, withscores=True)
    if not opened:
        return []
    requests = [(_text(member), int(score)) for member, score in opened]
    pipe = main.client.pipeline(transaction=False)
    for request_id, _ in requests:
        pipe.get(f"request:{request_id}:future")
        pipe.lrange(f"request:{request_id}:waiting", 0, -1)
        pipe.hgetall(request_clock_key(request_id))
    replies = pipe.execute()
    pipe = main.client.pipeline(transaction=False)
    for index in range(len(requests)):
        root_id = _text(replies[3 * index])
        pipe.hmget(
            f"future:{root_id or ''}",
            "failed",
            "result",
            "service",
            "method",
            request_end.TAKEN_BY_FIELD,
            request_end.TAKEN_STARTED_AT_FIELD,
        )
    roots = pipe.execute()
    limits = _limits(main)
    now = _now_ms()
    gone = []
    taken = []
    clocks = _ClockWrites(main)
    for index, (request_id, sent_at) in enumerate(requests):
        root_id = _text(replies[3 * index])
        failed, result, agent, method, taken_by, taken_started_at = (
            _text(value) for value in roots[index]
        )
        if not root_id or agent is None:
            gone.append(request_id)
            continue
        if str(failed) == "1" or result is not None:
            gone.append(request_id)
            continue
        clock = {_text(k): _text(v) for k, v in replies[3 * index + 2].items()}
        try:
            ended = _check(
                main,
                clients,
                clocks,
                end_request,
                request_id,
                root_id,
                agent.split(".", 1)[0],
                sent_at,
                _questions(replies[3 * index + 1]),
                clock,
                limits,
                now,
            )
        except Exception as e:
            logger.warning("Could not check request %s: %s", request_id, e)
            ended = False
        if taken_by and not ended:
            taken.append(
                (request_id, root_id, agent, method, taken_by, taken_started_at)
            )
    if gone:
        main.client.zrem(OPEN_REQUESTS_KEY, *gone)
    clocks.send()
    return taken


def _check(
    main,
    clients,
    clocks,
    end_request,
    request_id,
    root_id,
    workflow,
    sent_at,
    questions,
    clock,
    limits,
    now,
):
    """Advance one request's clock to `now`, in `clocks` (_ClockWrites), and end it
    when it is past a limit. True when it ended it."""
    live = [question for question in questions if _is_live(question, now)]
    checked_at = int(clock.get("checked_at") or sent_at)
    waited = int(clock.get("waited_ms") or 0)
    if live:
        # Counted from when the oldest live question was asked, or from the last check.
        asked_at = min(int(question.get("asked_at") or now) for question in live)
        waited += max(0, now - max(checked_at, asked_at))
    elif str(clock.get("waiting") or 0) == "1":
        # A question waited at the last check and was answered since. When it was
        # answered is not known, so the whole time since that check counts as waiting.
        # Most checks are a poll apart, but after a Global Controller restart this keeps
        # a long wait from counting as running time.
        waited += max(0, now - checked_at)
    running = now - sent_at - waited
    max_running = limits[governance.MAX_RUNNING_SECONDS_KEY].get(
        workflow, governance.DEFAULT_MAX_RUNNING_SECONDS
    )
    max_waiting = limits[governance.MAX_WAITING_SECONDS_KEY].get(
        workflow, governance.DEFAULT_MAX_WAITING_SECONDS
    )

    shared = {"waited_ms": waited, "waiting": int(bool(live))}
    renewed_at = int(clock.get("renewed_at") or now)
    renew = now - renewed_at >= RENEW_SECONDS * 1000
    if renew:
        renewed_at = now
    _write_clock(
        clocks.to(main),
        request_id,
        {**shared, "checked_at": now, "renewed_at": renewed_at},
    )
    if str(clock.get("waited_ms") or 0) != str(waited) or str(
        clock.get("waiting") or 0
    ) != str(shared["waiting"]):
        for client in clients:
            if client is not main:
                _write_clock(clocks.to(client), request_id, shared)
    if renew:
        _renew(clients, request_id)

    if live and waited > max_waiting * 1000:
        message = (
            "Request waited for an answer for over "
            f"{governance.duration_text(max_waiting)}"
        )
    elif not live and running > max_running * 1000:
        message = f"Request ran over {governance.duration_text(max_running)}"
    else:
        return False
    logger.warning("Ending request %s: %s", request_id, message)
    end_request(request_id, root_id, message)
    return True
