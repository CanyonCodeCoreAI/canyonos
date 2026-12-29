# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The gateway's providers, one per API format, by the request's first path part."""

from __future__ import annotations

from canyonos_core.llm_gateway.providers.anthropic import AnthropicProvider
from canyonos_core.llm_gateway.providers.base import Provider
from canyonos_core.llm_gateway.providers.openai_format import OpenAIFormatProvider

# boto3 ships only in images whose agent declares it, so Bedrock is registered only when present.
try:
    from canyonos_core.llm_gateway.providers.bedrock import BedrockProvider
except ImportError:
    BedrockProvider = None


def build_registry(cfg) -> dict[str, Provider]:
    """Map the URL prefix -> provider instance."""
    registry: dict[str, Provider] = {
        "openai": OpenAIFormatProvider(cfg),
        "anthropic": AnthropicProvider(cfg),
    }
    if BedrockProvider is not None:
        registry["bedrock"] = BedrockProvider(cfg)
    return registry
