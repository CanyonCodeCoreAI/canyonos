# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Blocks proxied calls to a model the calling agent isn't allowed to use, or that could
cost more than its cap, asks a workflow's router for a call's model and provider, and sets
the provider an OpenRouter call is served by."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.request
from typing import TYPE_CHECKING, Optional

from canyonos_core.llm_gateway import llms, pricing, prompts

if TYPE_CHECKING:
    from canyonos_core.llm_gateway.providers.base import GatewayResponse

try:
    from canyonos_core.controller import governance
except ImportError:
    import canyonos_governance as governance

log = logging.getLogger("llm_gateway")

# The agent this replica runs as: the agent, or a toy bundle.
REPLICA_AGENT = os.environ.get("CANYONOS_AGENT_NAME")
# The agents this replica runs, by name: its own, or a toy bundle's.
HOSTED_AGENTS = json.loads(os.environ.get("CANYONOS_AGENTS", "{}"))
REFRESH_SECONDS = 5
ROUTER_TIMEOUT_SECONDS = 5
# Rough bytes-per-token ratio, so input tokens are estimated without asking the provider.
BYTES_PER_TOKEN = 4

# None until the first successful load, so no model is switched before the rules are known.
rules: Optional[governance.Rules] = None

# Each workflow's `router:` from its workflow_config.yaml with its workflow group, as JSON by workflow name.
ROUTER_URLS_KEY = "router:urls"
# Each workflow's `{url, picks, workflow_group_id}`, by workflow name. A workflow without one has its calls sent as is.
router_urls: dict = {}

# The workflow group's id and each workflow's, as the Global Controller publishes them
# (`endpoint.IDENTITY_KEY`, which the gateway's image cannot import).
IDENTITY_KEY = "controller:identity"
# None until the Global Controller has published it.
workflow_group_id: Optional[str] = None
# Each workflow's workflow_id, by workflow name.
workflow_ids: dict = {}


def start_refresh(redis) -> None:
    """Load the published LLM prices, llms.yaml, prompts.yaml, the governance rules,
    the router URLs and the workflow ids now and then in the background, from Redis."""

    def loop():
        while True:
            time.sleep(REFRESH_SECONDS)
            refresh(redis)

    refresh(redis)
    threading.Thread(target=loop, name="llms-config-refresh", daemon=True).start()


def refresh(redis) -> None:
    """Reload llms.yaml, prompts.yaml, the governance rules, the router URLs and the
    workflow ids from Redis, and load the published LLM prices until they are there."""
    global rules, router_urls, workflow_group_id, workflow_ids
    pricing.load_published_prices(redis)
    llms.refresh_llms(redis)
    prompts.refresh_prompts(redis)
    try:
        rules = governance.load(redis, previous=rules)
    except Exception as e:
        log.warning(
            "Failed to refresh the governance rules; keeping the last ones: %s", e
        )
    try:
        router_urls = json.loads(redis.get(ROUTER_URLS_KEY) or "{}")
    except Exception as e:
        log.warning(
            "Failed to refresh %s; keeping the last ones: %s", ROUTER_URLS_KEY, e
        )
    try:
        identity = redis.hgetall(IDENTITY_KEY)
        names = json.loads(identity.get("workflows") or "{}")
        workflow_group_id = identity.get("workflow_group_id")
        workflow_ids = {name: workflow_id for workflow_id, name in names.items()}
    except Exception as e:
        log.warning("Failed to refresh %s; keeping the last one: %s", IDENTITY_KEY, e)


def ask_router(
    function_name: str,
    model: str,
    body: bytes,
    request_id: Optional[str],
    future_id: Optional[str],
) -> dict:
    """The `{model?, provider?}` that the router of the calling function's workflow
    picks for this call, only those of its `picks`, or `{}` when the workflow has no
    router or it can't answer. The router is also told the call's request and future,
    so it can tell which calls belong to the same request."""
    router = router_urls.get(function_name.partition(".")[0])
    if not router:
        return {}
    url = router["url"]
    try:
        request = urllib.request.Request(
            url.rstrip("/") + "/route",
            data=json.dumps(
                {
                    "workflow_group_id": router["workflow_group_id"],
                    "picks": router["picks"],
                    "function": function_name,
                    "model": model,
                    "body": json.loads(body),
                    "request_id": request_id,
                    "future_id": future_id,
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(
            request, timeout=ROUTER_TIMEOUT_SECONDS
        ) as response:
            answer = json.load(response)
        return {pick: answer[pick] for pick in router["picks"] if pick in answer}
    except Exception as e:
        log.warning(
            "The router at %s did not answer for %s, so its call goes out as written: %s",
            url,
            function_name,
            e,
        )
        return {}


def set_openrouter_provider(function_name: str, body: bytes, provider) -> bytes:
    """The body of an OpenRouter call with its `provider` field replaced by `provider`.
    Unchanged when there is none, or the body is not a JSON object."""
    if not provider or not isinstance(provider, dict):
        return body
    try:
        params = json.loads(body)
    except ValueError:
        return body
    if not isinstance(params, dict):
        return body
    params["provider"] = provider
    log.info("OpenRouter provider for %s set to %s", function_name, provider)
    return json.dumps(params).encode("utf-8")


def route(
    agent_name: Optional[str], model_id: str, body: bytes, prefix: Optional[str] = None
) -> Optional[str]:
    """Why `agent_name`'s call to model_id, served by LiteLLM's provider `prefix`, is
    refused, or None to let it through."""
    if llms.llms_by_model_id is None:
        return (
            "LLM calls are blocked: CanyonOS could not load llms.yaml yet "
            f"(it retries every {REFRESH_SECONDS}s)."
        )
    llm = llms.llms_by_model_id.get(llms.normalize_model_id(model_id))
    if not llm or "agents" not in llm:
        return None

    agents = llm["agents"] or {}
    if agent_name not in agents:
        return f"canyonos denied: {agent_name} is not allowed to use {llm['name']}"

    cap = agents[agent_name]
    if cap is None:
        return None
    if pricing.token_prices(llms.normalize_model_id(llm["model_id"]), prefix) is None:
        return (
            f"canyonos denied: {agent_name} has a per-request cap on {llm['name']}, "
            "but CanyonOS has no price for it at the provider serving this call, so the "
            "cap can't be checked; remove the cap in llms.yaml"
        )
    try:
        cost = worst_case_cost(body, llms.normalize_model_id(llm["model_id"]), prefix)
    except ValueError:
        return (
            f"canyonos denied: {agent_name} has a per-request cap on {llm['name']}, "
            "so the request body must be a JSON object"
        )
    if cost is None:
        return (
            f"canyonos denied: {agent_name} has a per-request cap on {llm['name']}, "
            "but neither the call nor llms.yaml sets max_tokens, so the cap can't be "
            "checked"
        )
    if cost > cap:
        return (
            f"canyonos denied: {agent_name} call to {llm['name']} could cost up to "
            f"${cost:.4f}, over its ${cap} per-request cap"
        )
    return None


def worst_case_cost(
    body: bytes,
    model_id: str,
    prefix: Optional[str] = None,
    default_max_tokens: Optional[int] = None,
) -> Optional[float]:
    """USD cost, at LiteLLM's provider `prefix`, if the call to model_id used every output
    token it is allowed: its own limit, else llms.yaml's max_tokens for the model, else the
    model's largest output in the price data, else `default_max_tokens`. None when none of
    them is known."""
    input_tokens = len(body) / BYTES_PER_TOKEN
    payload = json.loads(body)
    if not isinstance(payload, dict):
        raise ValueError("body is not a JSON object")
    llm = (llms.llms_by_model_id or {}).get(llms.normalize_model_id(model_id), {})
    prices = pricing.token_prices(model_id, prefix)
    max_tokens = (
        _requested_max_tokens(payload)
        or llm.get("max_tokens")
        or (prices and prices[4])
        or default_max_tokens
    )
    if not max_tokens:
        return None
    return pricing.compute_token_cost(
        model_id,
        input_tokens,
        max_tokens * (payload.get("n") or 1),
        prefix=prefix,
    )


def _requested_max_tokens(payload: dict) -> Optional[int]:
    """The output-token limit the caller set, in OpenAI, Anthropic or Bedrock Converse form."""
    return (
        payload.get("max_tokens")
        or payload.get("max_completion_tokens")
        or payload.get("max_output_tokens")
        or (payload.get("inferenceConfig") or {}).get("maxTokens")
    )


def denied_response(reason: str) -> GatewayResponse:
    """A 403 that the OpenAI, Anthropic and boto3 clients all surface with the reason."""
    # Here, not at the top: the Local Controller imports this module, and agent images lack `requests`.
    from canyonos_core.llm_gateway.providers.base import GatewayResponse

    body = {
        "message": reason,
        "error": {"type": "llm_policy_blocked", "message": reason},
    }
    return GatewayResponse(
        status=403,
        headers=[
            ("Content-Type", "application/json"),
            ("x-amzn-ErrorType", "AccessDeniedException"),
        ],
        content=json.dumps(body).encode("utf-8"),
    )
