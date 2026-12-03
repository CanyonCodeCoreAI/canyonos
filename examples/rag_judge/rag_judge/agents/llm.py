# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

# The one model call every metric makes, through OpenRouter.
#
# Not an agent: nothing in the manifest names it, so it has no container of its
# own. It ships inside each agent's image and runs there.
#
# Every call asks OpenRouter for the model's fastest provider, as an agent that
# wants its answer soon does. That is the baseline. CanyonOS may replace the
# request's `provider` field on the way out, for the calls that have spare time;
# nothing here knows or needs to.
#
# Each call reports what it cost and who served it, from OpenRouter's reply:
# `provider` and `usage.cost`. The workflow adds them up per request.

import json
import os
import time

import httpx

URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_MODEL = "deepseek/deepseek-v4-pro"
DEFAULT_SORT = "throughput"
TIMEOUT_SECONDS = 300


def chat(system, user, max_tokens):
    """Send one judge call and return (the JSON object the model wrote, step).

    `step` is the call's record: provider, seconds, cost and tokens. Raises when
    the reply is not a JSON object, rather than scoring a guess.
    """
    body = {
        "model": os.environ.get("JUDGE_MODEL", DEFAULT_MODEL),
        "max_tokens": max_tokens,
        "temperature": 0,
        # DeepSeek V4 Pro reasons by default, which would spend the small max_tokens before any reply.
        "reasoning": {"enabled": False},
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }
    sort = os.environ.get("OPENROUTER_PROVIDER_SORT", DEFAULT_SORT).strip()
    if sort:
        body["provider"] = {"sort": sort}
    key = os.environ.get("OPENROUTER_API_KEY") or "no-key"
    started = time.monotonic()
    response = httpx.post(
        URL,
        headers={"Authorization": f"Bearer {key}"},
        json=body,
        timeout=TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    reply = response.json()
    seconds = time.monotonic() - started
    usage = reply.get("usage") or {}
    step = {
        "provider": reply.get("provider"),
        "seconds": round(seconds, 3),
        "cost": usage.get("cost") or 0.0,
        "input_tokens": usage.get("prompt_tokens") or 0,
        "output_tokens": usage.get("completion_tokens") or 0,
    }
    return parse(reply["choices"][0]["message"]["content"] or ""), step


def parse(text):
    """The JSON object in a model's reply, which may wrap it in prose or a code fence."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError(f"the judge's reply holds no JSON object: {text[:200]!r}")
    try:
        value = json.loads(text[start : end + 1])
    except ValueError as error:
        raise ValueError(
            f"the judge's reply is not valid JSON ({error}): {text[:200]!r}"
        ) from None
    if not isinstance(value, dict):
        raise ValueError(f"the judge's reply is not a JSON object: {text[:200]!r}")
    return value


def numbered(items):
    """The items as a numbered list, one per line."""
    return "\n".join(f"{index}. {item}" for index, item in enumerate(items, 1))


def flag(value):
    """A 0/1 verdict from what a model wrote for one: 1, "1", true or "yes"."""
    return 1 if str(value).strip().lower() in ("1", "true", "yes") else 0
