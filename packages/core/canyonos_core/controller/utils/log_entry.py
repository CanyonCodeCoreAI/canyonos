# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Builds a call's OTel log records and appends them to its Redis stream `future:{id}:logs`.
`build_failure_entry` covers WARNING and above, always; `build_log_entry` only DEBUG/INFO
from `LogHandler`, which must not take WARNING and above, or events get recorded twice."""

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

# A call keeps at most this many of its newest log entries, and bytes of them, in Redis.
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
    """An entry's sequence number in a future's `logs` field list: the one it was given,
    or its place in the list."""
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
    """The write_unless_locked commands that append `entry` to a call's log stream,
    without the cap; a call's failure is written with them in the same step."""
    text = entry_text(entry)
    return [
        ("XADD", log_stream_key(future_id), "*", ENTRY_FIELD, text),
        ("HINCRBY", f"future:{future_id}", LOGS_BYTES_FIELD, len(text)),
    ]


def append_log_entry(redis_client, request_id, future_id, entry):
    """Append `entry` to the call's log stream with the `append_log` Redis function, keeping
    its newest MAX_LOG_ENTRIES and MAX_LOG_BYTES and counting dropped entries in the
    future's `logs_dropped` field. Writes nothing once cleanup has locked the request."""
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
