# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Build the OTel Log Data Model-shaped records of a call's logs, and append them to its log
stream in Redis, `future:{id}:logs`.

`build_failure_entry` and `build_log_entry` are a matched pair with a fixed boundary between
them: `build_failure_entry` covers every WARNING-and-above failure and is always invoked by
`_mark_future_failed`/`Future._submit_request`, regardless of any feature flag. `build_log_entry`
covers ambient DEBUG/INFO records only, captured by `LogHandler` and gated by a config flag off
by default. Nothing may widen `LogHandler` to WARNING-and-above -- that range is exclusively
`build_failure_entry`'s, and overlap means the same event gets recorded twice.

A line is appended with one stream entry, so writing it costs the same however long the
call has run. A call written before its logs were a stream keeps them in its hash's `logs`
field, a JSON list; the Global Controller still reads that field.
"""

import json
import logging
import time
import traceback

try:
    from canyonos_core.controller.utils.redis_client import (
        REQUEST_KEY_TTL_SECONDS,
        call_function,
    )
except ImportError:
    from redis_client import REQUEST_KEY_TTL_SECONDS, call_function

# A call keeps at most this many log entries and this many bytes of them in Redis, its
# newest. The Global Controller stores the new entries of a running call at every poll, so
# it has most dropped lines already.
MAX_LOG_ENTRIES = 1000
MAX_LOG_BYTES = 512 * 1024
# One entry's message is cut to this many characters.
MAX_LOG_BODY_CHARACTERS = 16_000
# The future's field that counts the entries the cap dropped.
LOGS_DROPPED_FIELD = "logs_dropped"
# The future's field that holds the bytes of the entries in its log stream.
LOGS_BYTES_FIELD = "logs_bytes"
# The field of a stream entry that holds the log record, as JSON.
ENTRY_FIELD = "e"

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


def log_stream_key(future_id):
    """The Redis stream that holds a call's log entries."""
    return f"future:{future_id}:logs"


def sequence(entry, index):
    """An entry's sequence number in a call's `logs` field, from before logs were a
    stream: the one it was given, or its place in the list."""
    number = entry.get("Sequence") if isinstance(entry, dict) else None
    return number if isinstance(number, int) else index


def entry_text(entry):
    """`entry` as the JSON a stream entry holds, its message cut to
    MAX_LOG_BODY_CHARACTERS."""
    body = entry.get("Body")
    if isinstance(body, str) and len(body) > MAX_LOG_BODY_CHARACTERS:
        entry = {
            **entry,
            "Body": f"{body[:MAX_LOG_BODY_CHARACTERS]}... "
            f"({len(body) - MAX_LOG_BODY_CHARACTERS} more characters)",
        }
    return json.dumps(entry)


def log_commands(future_id, entry):
    """The write_unless_locked commands that append `entry` to a call's log stream. For
    a call's failure, written in the same step as the failure itself. It is one entry,
    so these skip the cap."""
    text = entry_text(entry)
    return [
        ("XADD", log_stream_key(future_id), "*", ENTRY_FIELD, text),
        ("HINCRBY", f"future:{future_id}", LOGS_BYTES_FIELD, len(text)),
    ]


def append_log_entry(redis_client, request_id, future_id, entry):
    """Append `entry` to the call's log stream, keeping it within MAX_LOG_ENTRIES and
    MAX_LOG_BYTES and counting dropped entries in the future's `logs_dropped` field. The
    newest are kept: a call's last lines say most about how it ended. Nothing is written
    once cleanup has locked the request. Runs as the `append_log` function of the
    `canyonos` Redis function library (redis_client.FUNCTION_LIBRARY)."""
    call_function(
        redis_client.client,
        "append_log",
        [
            f"request:{request_id}:locked",
            log_stream_key(future_id),
            f"future:{future_id}",
        ],
        [
            REQUEST_KEY_TTL_SECONDS,
            entry_text(entry),
            MAX_LOG_ENTRIES,
            MAX_LOG_BYTES,
        ],
    )
