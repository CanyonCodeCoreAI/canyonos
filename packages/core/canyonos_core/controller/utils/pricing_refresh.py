# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Best-effort fetch of current per-model token costs from an external catalog."""

import logging
from concurrent.futures import ThreadPoolExecutor, wait

import requests

logger = logging.getLogger(__name__)

LITELLM_PRICING_URL = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
OPENROUTER_URL = "https://openrouter.ai/api/v1"
# Each model's provider list is its own request: they go out side by side, and startup
# waits at most this long for them.
OPENROUTER_WORKERS = 16
OPENROUTER_DEADLINE_SECONDS = 15
REQUEST_TIMEOUT_SECONDS = 5
CACHE_COST_KEYS = {
    "cache_read_input_token_cost": "cache_read_cost_per_million_tokens",
    "cache_creation_input_token_cost": "cache_write_cost_per_million_tokens",
}


def litellm_prices(source_url=LITELLM_PRICING_URL):
    """Prices for every model with a per-token price in source_url, keyed by LiteLLM's model
    id, in llm_prices.json's `models:` shape. Returns {} on any failure, since it runs on
    every global controller startup."""
    try:
        response = requests.get(source_url, timeout=REQUEST_TIMEOUT_SECONDS)
        response.raise_for_status()
        models = {}
        for model_id, remote in response.json().items():
            if not isinstance(remote, dict):
                continue
            input_cost = remote.get("input_cost_per_token")
            output_cost = remote.get("output_cost_per_token")
            if not isinstance(input_cost, (int, float)) or not isinstance(
                output_cost, (int, float)
            ):
                continue
            costs = {
                "input_cost_per_million_tokens": input_cost * 1_000_000,
                "output_cost_per_million_tokens": output_cost * 1_000_000,
            }
            for remote_key, local_key in CACHE_COST_KEYS.items():
                if isinstance(remote.get(remote_key), (int, float)):
                    costs[local_key] = remote[remote_key] * 1_000_000
            if isinstance(remote.get("max_output_tokens"), int):
                costs["max_output_tokens"] = remote["max_output_tokens"]
            models[model_id] = costs
        return models
    except Exception as e:
        logger.warning("LLM price fetch from %s failed: %s", source_url, e)
        return {}


def _openrouter_costs(price, max_output_tokens):
    """One OpenRouter price, in USD per token as strings, in llm_prices.json's `models:`
    shape; None for a router, which has no per-token price."""
    input_cost, output_cost = float(price["prompt"]), float(price["completion"])
    if input_cost < 0 or output_cost < 0:
        return None
    costs = {
        "input_cost_per_million_tokens": input_cost * 1_000_000,
        "output_cost_per_million_tokens": output_cost * 1_000_000,
    }
    for remote_key, local_key in (
        ("input_cache_read", "cache_read_cost_per_million_tokens"),
        ("input_cache_write", "cache_write_cost_per_million_tokens"),
    ):
        if price.get(remote_key) is not None:
            costs[local_key] = float(price[remote_key]) * 1_000_000
    if isinstance(max_output_tokens, int):
        costs["max_output_tokens"] = max_output_tokens
    return costs


def _provider_prices(model_id, base_url):
    """What each provider OpenRouter sends model_id to charges, keyed
    `openrouter/<provider>/<model_id>` under the name OpenRouter's replies give it. A
    provider whose standard endpoints differ in price is left out, since a reply doesn't
    say which one answered."""
    response = requests.get(
        f"{base_url}/models/{model_id}/endpoints", timeout=REQUEST_TIMEOUT_SECONDS
    )
    response.raise_for_status()
    by_provider = {}
    for endpoint in response.json()["data"]["endpoints"]:
        costs = not endpoint.get("service_tier") and _openrouter_costs(
            endpoint["pricing"], endpoint.get("max_completion_tokens")
        )
        if costs:
            by_provider.setdefault(endpoint["provider_name"], []).append(costs)
    return {
        f"openrouter/{provider}/{model_id}": costs[0]
        for provider, costs in by_provider.items()
        if len(
            {
                (
                    c["input_cost_per_million_tokens"],
                    c["output_cost_per_million_tokens"],
                )
                for c in costs
            }
        )
        == 1
    }


def openrouter_prices(base_url=OPENROUTER_URL):
    """OpenRouter's prices, in llm_prices.json's `models:` shape: `openrouter/<model>` for
    each model, and `openrouter/<provider>/<model>` for each provider it sends the model
    to, as far as they were fetched in time. Returns {} when the model list fails, since
    it runs on every global controller startup."""
    try:
        response = requests.get(f"{base_url}/models", timeout=REQUEST_TIMEOUT_SECONDS)
        response.raise_for_status()
        models = response.json()["data"]
    except Exception as e:
        logger.warning("LLM price fetch from %s failed: %s", base_url, e)
        return {}
    prices = {}
    for model in models:
        costs = _openrouter_costs(
            model["pricing"],
            (model.get("top_provider") or {}).get("max_completion_tokens"),
        )
        if costs:
            prices[f"openrouter/{model['id']}"] = costs
    pool = ThreadPoolExecutor(OPENROUTER_WORKERS)
    fetches = [pool.submit(_provider_prices, model["id"], base_url) for model in models]
    done, _ = wait(fetches, timeout=OPENROUTER_DEADLINE_SECONDS)
    pool.shutdown(wait=False, cancel_futures=True)
    fetched = [fetch for fetch in done if fetch.exception() is None]
    for fetch in fetched:
        prices.update(fetch.result())
    if len(fetched) < len(fetches):
        logger.warning(
            "Fetched %d of %d OpenRouter provider price lists; calls to the rest are "
            "priced at their model's OpenRouter price",
            len(fetched),
            len(fetches),
        )
    return prices
