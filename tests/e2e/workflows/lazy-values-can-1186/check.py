# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Fail unless the classes the rewritten Workflow module made with `namedtuple` and
the functional `Enum` name that module, so their values pickle and cross a process
pool, and an Enum named from an agent call's result got the result.

Usage: problems(result, query=...) yields one line per problem; nothing means the
result is real. Without a query it checks workflow.yaml's, "red green blue".
"""

DEFAULT_QUERY = "red green blue"


def problems(result, *, query=None, request_id=None):
    """Yield each entry of the result that differs from what `query` gives."""
    words = (DEFAULT_QUERY if query is None else query).split()
    if not isinstance(result, dict):
        yield f"result is {result!r}, expected a dict"
        return
    module = result.get("module")
    if module in (None, "canyonos_lazy"):
        yield f"the Workflow's module is {module!r}"
    expected = {
        "row": {
            "module": module,
            "round_trips": True,
            "scores": [len(word) for word in words],
        },
        "color": {"module": module, "round_trips": True},
        "labels": {"names": words, "module": module, "round_trips": True},
    }
    for key, want in expected.items():
        if result.get(key) != want:
            yield f"{key} was {result.get(key)!r}, expected {want!r}"
