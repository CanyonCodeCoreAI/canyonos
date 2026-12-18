# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Request context the controllers set before running agent code, so futures and the
LLM gateway can tag their work, and the hooks that carry it into threads and worker
processes the agent code starts."""

import _thread
import functools
import multiprocessing.pool
import multiprocessing.process
import sys
import threading
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from contextvars import ContextVar

_request_id = ContextVar("canyonos_request_id", default="")
_current_future_id = ContextVar("canyonos_current_future_id", default="")
_current_function = ContextVar("canyonos_current_function", default="")
_current_agent = ContextVar("canyonos_current_agent", default="")
_current_metrics_key = ContextVar("canyonos_current_metrics_key", default="")
_max_cost = ContextVar("canyonos_max_cost", default=None)
# The token of this run of the current call while it runs again after its replica was
# lost, "" on its first run: the calls it makes may already be recorded from an earlier
# run (future.Future reuses them).
_rerun = ContextVar("canyonos_rerun", default="")
# Threads and worker processes receive exactly these, so a new request variable goes here too.
REQUEST_CONTEXT: tuple[ContextVar, ...] = (
    _request_id,
    _current_future_id,
    _current_function,
    _current_agent,
    _current_metrics_key,
    _max_cost,
    _rerun,
)


def set_request_id(request_id: str):
    """Set the current request ID."""
    _request_id.set(request_id)


def get_request_id() -> str:
    """Get the current request ID, or an empty string if not set."""
    return _request_id.get()


def set_current_future_id(future_id: str):
    """Set the future_id currently executing."""
    _current_future_id.set(future_id)


def get_current_future_id() -> str:
    """Get the future_id currently executing, or an empty string if not set."""
    return _current_future_id.get()


def set_current_function(function: str):
    """Set the agent function currently executing."""
    _current_function.set(function)


def get_current_function() -> str:
    """Get the agent function currently executing, or an empty string if not set."""
    return _current_function.get()


def set_current_agent(agent_name: str):
    """Set the agent currently executing."""
    _current_agent.set(agent_name)


def get_current_agent() -> str:
    """Get the agent currently executing, or an empty string if not set."""
    return _current_agent.get()


def set_current_metrics_key(metrics_key: str):
    """Set the Redis metrics-hash key of the replica currently executing."""
    _current_metrics_key.set(metrics_key)


def get_current_metrics_key() -> str:
    """Get the current metrics-hash key, or an empty string if not set."""
    return _current_metrics_key.get()


def set_max_cost(max_cost):
    """Set the max cost in USD the current request's `_context` gave, or None."""
    _max_cost.set(max_cost)


def get_max_cost():
    """Get the max cost in USD the current request's `_context` gave, or None if it gave none."""
    return _max_cost.get()


def set_rerun(token: str):
    """Set the token of the current call's run when it runs again after its replica
    was lost, "" on its first run."""
    _rerun.set(token or "")


def is_rerun() -> bool:
    """Whether the current call runs again after its replica was lost."""
    return bool(_rerun.get())


def get_run() -> str:
    """The token of the current call's run, "" on its first run (set_rerun)."""
    return _rerun.get()


def _run_with_request_context(values, func, /, *args, **kwargs):
    tokens = [var.set(value) for var, value in zip(REQUEST_CONTEXT, values)]
    try:
        return func(*args, **kwargs)
    finally:
        for var, token in zip(REQUEST_CONTEXT, tokens):
            var.reset(token)


def bind(func):
    """Return ``func`` bound to the current request context, picklable when ``func`` is."""
    values = tuple(var.get() for var in REQUEST_CONTEXT)
    return functools.partial(_run_with_request_context, values, func)


def _start_new_thread_in_request_context(function, args, kwargs=None):
    return _original_start_new_thread(bind(function), args, kwargs or {})


def _binding_func(method):
    @functools.wraps(method)
    def bound_method(self, *args, **kwargs):
        if args:
            args = (bind(args[0]), *args[1:])
        else:
            kwargs["func"] = bind(kwargs["func"])
        return method(self, *args, **kwargs)

    return bound_method


def _binding_run(start):
    # Binding run rather than the low-level thread start also covers 3.14+, which runs each thread in a fresh context.
    @functools.wraps(start)
    def start_with_bound_run(self):
        self.run = bind(self.run)
        return start(self)

    return start_with_bound_run


_original_start_new_thread = _thread.start_new_thread
_POOL_SUBMITTERS = (
    (ThreadPoolExecutor, "submit"),
    (ProcessPoolExecutor, "submit"),
    (multiprocessing.pool.Pool, "apply_async"),
    (multiprocessing.pool.Pool, "_map_async"),
    (multiprocessing.pool.Pool, "imap"),
    (multiprocessing.pool.Pool, "imap_unordered"),
)


def install():
    """Carry the request context into every thread, executor task and pool task this
    process starts from now on. Only the CanyonOS values travel: other context
    variables, such as decimal's context, keep their per-thread behaviour."""
    if getattr(_thread.start_new_thread, "_canyonos_hook", False):
        return
    missing = [
        f"{owner.__name__}.{name}"
        for owner, name in _POOL_SUBMITTERS
        if not hasattr(owner, name)
    ]
    if missing:
        raise RuntimeError(
            "CanyonOS cannot carry request context into threads and worker processes "
            f"on Python {sys.version.split()[0]}: missing {', '.join(missing)}"
        )
    setattr(_start_new_thread_in_request_context, "_canyonos_hook", True)
    setattr(_thread, "start_new_thread", _start_new_thread_in_request_context)
    setattr(_thread, "start_new", _start_new_thread_in_request_context)
    for owner in (threading.Thread, multiprocessing.process.BaseProcess):
        setattr(owner, "start", _binding_run(owner.start))
    for owner, name in _POOL_SUBMITTERS:
        setattr(owner, name, _binding_func(getattr(owner, name)))
