# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Fail unless the call-links result is HelloAgent greeting its own greeting, and
greeting the query.

Usage: problems(result, query=...) yields one line per problem; nothing means the
result is real. Without a query it checks workflow.yaml's, "World".
"""

DEFAULT_QUERY = "World"


def problems(result, *, query=None, request_id=None):
    """Yield why a call-links result is not exactly the two greetings for `query`."""
    name = DEFAULT_QUERY if query is None else query
    greeting = f"Hello, {name}! I'm the HelloAgent!"
    expected = {"second": f"Hello, {greeting}! I'm the HelloAgent!", "third": greeting}
    if result != expected:
        yield f"result is {result!r}, expected {expected!r}"
