# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""logging.Handler that streams a running future's own log lines into its log stream."""

import logging
import os

try:
    import canyonos_core.controller.canyonos_context as canyonos_context
except ImportError:
    import canyonos_context

try:
    from canyonos_core.controller.utils.log_entry import (
        build_log_entry,
        append_log_entry,
    )
except ImportError:
    from log_entry import build_log_entry, append_log_entry


# The loggers of the HTTP and model clients an agent calls models with. They write a line per
# model call, which a call that runs for days turns into most of its logs. Kept only when
# CANYONOS_MODEL_CALL_LOGS is true.
MODEL_CALL_LOGGERS = ("httpx", "httpcore", "openai", "anthropic", "litellm", "urllib3")


def _is_model_call_logger(name):
    """Whether logger `name` is one of MODEL_CALL_LOGGERS or under one."""
    return any(
        name == root or name.startswith(f"{root}.") for root in MODEL_CALL_LOGGERS
    )


class LogHandler(logging.Handler):
    """Streams DEBUG/INFO log records onto the currently-executing future's log stream.

    Deliberately never captures WARNING and above -- those are always recorded by
    `_mark_future_failed`/`Future._submit_request` via `build_failure_entry` instead, so
    widening this handler's range would double-record the same failure.
    """

    def __init__(self, redis_client, replica_id=None, agent_name=None, address=None):
        super().__init__(level=logging.DEBUG)
        self._redis = redis_client
        self._replica_id = replica_id
        self._agent_name = agent_name
        self._address = address
        self._model_call_logs = (
            os.environ.get("CANYONOS_MODEL_CALL_LOGS", "false").lower() == "true"
        )

    def emit(self, record):
        # Skips logging if log is above a warning as its considered an error and handled elsewhere, this prevents duplicate error logging
        """Append an info/debug record to the log of the future running on this thread;
        warnings and errors are skipped, as failures are recorded elsewhere."""
        if record.levelno >= logging.WARNING:
            return
        if not self._model_call_logs and _is_model_call_logger(record.name):
            return
        future_id = canyonos_context.get_current_future_id()
        if not future_id:
            return
        try:
            entry = build_log_entry(
                record,
                replica_id=self._replica_id,
                agent_name=self._agent_name,
                address=self._address,
            )
            append_log_entry(
                self._redis,
                canyonos_context.get_request_id(),
                future_id,
                entry,
            )
        except Exception:
            self.handleError(record)
