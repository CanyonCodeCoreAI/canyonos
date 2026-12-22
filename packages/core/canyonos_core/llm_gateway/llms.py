# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Loads llms.yaml from Redis: the models each agent may use and their per-request cost caps."""

from __future__ import annotations

import json
import logging
from typing import Optional, TypeGuard

log = logging.getLogger("llm_gateway")

LLMS_CONFIG_KEY = "llms:config"

GEO_PREFIXES = ("us-gov.", "us.", "eu.", "apac.", "jp.", "au.", "ca.", "global.")
ARN_RESOURCE_MARKERS = ("foundation-model/", "inference-profile/")

# None until the first successful load, so calls are refused rather than let through unchecked.
llms_by_model_id: Optional[dict] = None


def refresh_llms(redis) -> None:
    global llms_by_model_id
    try:
        raw = redis.get(LLMS_CONFIG_KEY)
        llms_by_model_id = index_llms(json.loads(raw) if raw else {})
    except Exception as e:  # noqa: BLE001
        log.warning(
            "Failed to refresh %s; keeping the last config: %s", LLMS_CONFIG_KEY, e
        )


def normalize_model_id(model_id: str) -> str:
    """The bare model id behind a Bedrock ARN or cross-region inference profile id."""
    for marker in ARN_RESOURCE_MARKERS:
        if model_id.startswith("arn:") and marker in model_id:
            model_id = model_id.split(marker, 1)[1]
            break
    for prefix in GEO_PREFIXES:
        if model_id.startswith(prefix):
            return model_id[len(prefix) :]
    return model_id


def index_llms(llms) -> dict:
    """Key each llms.yaml entry by its normalized model_id, keeping its name."""
    indexed = {}
    for name, llm in llms.items():
        if isinstance(llm, dict) and llm.get("model_id"):
            _validate_priced_entry(name, llm)
            indexed[normalize_model_id(llm["model_id"])] = {**llm, "name": name}
    return indexed


def _validate_priced_entry(name: str, llm: dict) -> None:
    """Raise ValueError if an entry with a cap lacks the numbers needed to price a call."""
    agents = llm.get("agents") or {}
    if not isinstance(agents, dict):
        raise ValueError(
            f"llms.yaml entry {name}: agents must map each agent name to its cap, "
            "like `IntentAgent: 0.01`"
        )
    caps = agents.items()
    if all(cap is None for _, cap in caps):
        return
    if not _is_number(llm.get("max_tokens")) or llm["max_tokens"] <= 0:
        raise ValueError(
            f"llms.yaml entry {name}: max_tokens must be a positive number to enforce "
            "a cap"
        )
    for agent, cap in caps:
        if cap is not None and not _is_number(cap):
            raise ValueError(
                f"llms.yaml entry {name}: cap for {agent} must be a number, got {cap!r}"
            )


def _is_number(value) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)
