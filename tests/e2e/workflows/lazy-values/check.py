# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Fail unless the lazy-values workflow got every agent call's result where it used
it: unpacked, awaited, read from a workflow object by a library, the Future's own
`.id` read next to a result that has none, handed to a workflow module that is not
rewritten, and given to an Enum as its names. Also fail unless each class made by a
factory that names it after its caller's module, such as namedtuple, is named after
the workflow's module, and pickles.

Usage: problems(result, query=...) yields one line per problem; nothing means the
result is real. Without a query it checks workflow.yaml's, "World".
"""

DEFAULT_QUERY = "World"


def problems(result, *, query=None, request_id=None):
    """Yield each entry of the result that differs from what `query` gives."""
    name = DEFAULT_QUERY if query is None else query
    greeting = f"Hello, {name}! I'm the HelloAgent!"
    expected = {
        "unpacked": [name, len(name)],
        "starred": [name, [len(name)]],
        "nested": [0, name, len(name)],
        "looped": [f"{name}:{len(name)}"],
        "awaited": [greeting, greeting, [name, len(name)]],
        "holder": {"greeting": greeting},
        "future_id": True,
        "helper": greeting.upper(),
        "helper_object": {"greeting": greeting},
        # The functional Enum API splits a string of names on commas and spaces.
        "labels": greeting.replace(",", " ").split(),
        "pickled": [[1, greeting], "GREEN"],
    }
    if not isinstance(result, dict):
        yield f"result is {result!r}, expected a dict"
        return
    module = result.get("module")
    names = ("Row", "Color", "Pair", "Movie", "Kind", "Labels")
    expected["modules"] = dict.fromkeys(names, module)
    for key, want in expected.items():
        if result.get(key) != want:
            yield f"{key} was {result.get(key)!r}, expected {want!r}"
