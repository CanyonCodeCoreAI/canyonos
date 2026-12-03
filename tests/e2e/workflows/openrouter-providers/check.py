# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Fail unless the openrouter-providers workflow got both of its OpenRouter calls
answered by the suite's stand-in: a text and the provider that wrote it, for the essay
and for the label. Which provider is not checked here, since the Global Controller may
have moved the label to a cheaper one.

Usage: problems(result) yields one line per problem; nothing means the result is real.
"""

PROVIDERS = {"Swift", "Steady", "Thrift"}


def problems(result, *, query=None, request_id=None):
    """Yield each part of the result that is not a text from one of the stand-in's
    providers."""
    if not isinstance(result, dict):
        yield f"result is {result!r}, expected a dict"
        return
    for part in ("essay", "label"):
        reply = result.get(part)
        if not isinstance(reply, dict):
            yield f"{part} was {reply!r}, expected a dict"
            continue
        if not isinstance(reply.get("text"), str) or not reply["text"]:
            yield f"{part}.text was {reply.get('text')!r}, expected a text"
        if reply.get("provider") not in PROVIDERS:
            yield f"{part}.provider was {reply.get('provider')!r}, expected one of {sorted(PROVIDERS)}"
