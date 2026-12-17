# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Build and accumulate the OTel Log Data Model-shaped records kept in a future's `logs` field.

`build_failure_entry` and `build_log_entry` are a matched pair with a fixed boundary between
them: `build_failure_entry` covers every WARNING-and-above failure and is always invoked by
`_mark_future_failed`/`Future._submit_request`, regardless of any feature flag. `build_log_entry`
covers ambient DEBUG/INFO records only, captured by `LogHandler` and gated by a config flag off
by default. Nothing may widen `LogHandler` to WARNING-and-above -- that range is exclusively
`build_failure_entry`'s, and overlap means the same event gets recorded twice.
"""

import json
import logging
import time
import traceback

try:
    from canyonos_core.controller.utils.redis_client import write_unless_locked
except ImportError:
    from redis_client import write_unless_locked

# A call keeps at most this many log entries and this many bytes of them in Redis, its
# newest. Each entry has a sequence number that never changes, so the Global Controller,
# which stores the logs of a running call at every poll, has most dropped lines already.
MAX_LOG_ENTRIES = 1000
MAX_LOG_BYTES = 512 * 1024
# One entry's message is cut to this many characters.
MAX_LOG_BODY_CHARACTERS = 16_000
# The future's field that counts the entries the cap dropped.
LOGS_DROPPED_FIELD = "logs_dropped"

# Base OTel SeverityNumber per stdlib level's range: https://opentelemetry.io/docs/specs/otel/logs/data-model/
_SEVERITY_NUMBER = {
    logging.DEBUG: 5,
    logging.INFO: 9,
    logging.WARNING: 13,
    logging.ERROR: 17,
    logging.CRITICAL: 21,
}


def _otel_entry(
    severity_number,
    severity_text,
    body,
    *,
    replica_id,
    agent_name,
    address,
    logger_name=None,
    exception_type=None,
    exception_message=None,
    exception_stacktrace=None,
):
    """Assemble one OTel Log Data Model record as a JSON-serializable dict."""
    now = time.time()
    return {
        "Timestamp": now,
        "ObservedTimestamp": now,
        "SeverityNumber": severity_number,
        "SeverityText": severity_text,
        "Body": body,
        "TraceId": None,
        "SpanId": None,
        "Attributes": {
            "logger.name": logger_name,
            "canyonos.replica.id": replica_id,
            "canyonos.agent.name": agent_name,
            "canyonos.endpoint": address,
            "exception.type": exception_type,
            "exception.message": exception_message,
            "exception.stacktrace": exception_stacktrace,
        },
        "Resource": {"service.name": agent_name},
    }


def build_failure_entry(
    error, replica_id=None, agent_name=None, address=None, error_name=None
):
    """Return an OTel-shaped log entry for one future failure (an exception or a plain message)."""
    is_exception = isinstance(error, BaseException)
    return _otel_entry(
        _SEVERITY_NUMBER[logging.ERROR],
        "ERROR",
        str(error),
        replica_id=replica_id,
        agent_name=agent_name,
        address=address,
        exception_type=error_name
        or (type(error).__name__ if is_exception else "RuntimeError"),
        exception_message=str(error) if is_exception else None,
        exception_stacktrace=(
            "".join(traceback.format_exception(type(error), error, error.__traceback__))
            if is_exception and error.__traceback__ is not None
            else None
        ),
    )


def build_log_entry(record, replica_id=None, agent_name=None, address=None):
    """Return an OTel-shaped log entry for one stdlib `logging.LogRecord`."""
    exc_type = exc_message = exc_stacktrace = None
    if record.exc_info:
        exc_type = record.exc_info[0].__name__ if record.exc_info[0] else None
        exc_message = str(record.exc_info[1]) if record.exc_info[1] else None
        exc_stacktrace = "".join(traceback.format_exception(*record.exc_info))
    return _otel_entry(
        max((v for k, v in _SEVERITY_NUMBER.items() if record.levelno >= k), default=1),
        {"WARNING": "WARN", "CRITICAL": "FATAL"}.get(
            record.levelname, record.levelname
        ),
        record.getMessage(),
        replica_id=replica_id,
        agent_name=agent_name,
        address=address,
        logger_name=record.name,
        exception_type=exc_type,
        exception_message=exc_message,
        exception_stacktrace=exc_stacktrace,
    )


def sequence(entry, index):
    """An entry's sequence number in its call's logs: the one it was given, or its
    place in the list for an entry written before entries had one."""
    number = entry.get("Sequence") if isinstance(entry, dict) else None
    return number if isinstance(number, int) else index


def capped_logs(existing, entry):
    """A future's `logs` field with `entry` added, as JSON, and how many older entries
    were dropped to keep it within MAX_LOG_ENTRIES and MAX_LOG_BYTES. The newest are
    kept: a call's last lines, and its failure, say most about how it ended. Prior logs
    that can't be read are dropped."""
    try:
        logs = json.loads(existing) if existing else []
    except (TypeError, ValueError):
        logs = []
    if not isinstance(logs, list):
        logs = []
    body = entry.get("Body")
    if isinstance(body, str) and len(body) > MAX_LOG_BODY_CHARACTERS:
        entry = {
            **entry,
            "Body": f"{body[:MAX_LOG_BODY_CHARACTERS]}... "
            f"({len(body) - MAX_LOG_BODY_CHARACTERS} more characters)",
        }
    last = sequence(logs[-1], len(logs) - 1) if logs else -1
    logs.append({**entry, "Sequence": last + 1})
    dropped = max(0, len(logs) - MAX_LOG_ENTRIES)
    del logs[:dropped]
    text = json.dumps(logs)
    while len(text) > MAX_LOG_BYTES and len(logs) > 1:
        # Drop about the share that is over, at least one entry.
        over = max(1, len(logs) * (len(text) - MAX_LOG_BYTES) // len(text))
        del logs[:over]
        dropped += over
        text = json.dumps(logs)
    return text, dropped


def logs_with_entry(existing, entry):
    """A future's `logs` field with `entry` added, as JSON, kept within the cap
    (capped_logs)."""
    return capped_logs(existing, entry)[0]


def append_log_entry(redis_client, request_id, future_key, entry):
    """Append entry to the future's `logs` hash field, preserving prior entries up to
    the cap (capped_logs) and counting dropped ones in its `logs_dropped` field;
    nothing once cleanup has locked its request."""
    logs, dropped = capped_logs(redis_client.hget(future_key, "logs"), entry)
    commands = [("HSET", future_key, "logs", logs)]
    if dropped:
        commands.append(("HINCRBY", future_key, LOGS_DROPPED_FIELD, dropped))
    write_unless_locked(redis_client.client, request_id, *commands)
