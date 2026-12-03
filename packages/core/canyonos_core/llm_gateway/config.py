# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Configuration, read once from the environment at startup.

OpenAI-format and Anthropic calls carry the agent's own key through.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional


@dataclass
class Config:
    """The LLM gateway's settings: where it listens, where it forwards Bedrock calls, the
    Redis it writes telemetry to, and a stand-in for OpenRouter if one is set."""

    host: str
    port: int
    connect_timeout: float
    read_timeout: float

    bedrock_region: str
    bedrock_upstream_url: str

    redis_host: str
    redis_port: int
    # `host:port` of the main machine's Redis, which holds each request's budget; None uses this one.
    budget_redis: Optional[str]
    # Where calls addressed to OpenRouter go instead, such as a test's fake; empty for OpenRouter itself.
    openrouter_upstream_url: str

    @classmethod
    def from_env(cls) -> "Config":
        """Build the settings from environment variables, defaulting anything unset."""
        region = (
            os.getenv("BEDROCK_REGION")
            or os.getenv("AWS_REGION")
            or os.getenv("AWS_DEFAULT_REGION")
            or "us-east-1"
        )
        return cls(
            host=os.getenv("GATEWAY_HOST", "127.0.0.1"),
            port=int(os.getenv("GATEWAY_PORT", "8080")),
            connect_timeout=float(os.getenv("GATEWAY_CONNECT_TIMEOUT", "10")),
            read_timeout=float(os.getenv("GATEWAY_READ_TIMEOUT", "600")),
            bedrock_region=region,
            bedrock_upstream_url=os.getenv(
                "BEDROCK_UPSTREAM_URL",
                f"https://bedrock-runtime.{region}.amazonaws.com",
            ),
            redis_host=os.getenv("CANYONOS_REDIS_HOST", "localhost"),
            redis_port=int(os.getenv("CANYONOS_REDIS_PORT", "6379")),
            budget_redis=os.getenv("CANYONOS_BUDGET_REDIS"),
            openrouter_upstream_url=os.getenv("OPENROUTER_UPSTREAM_URL", "").rstrip(
                "/"
            ),
        )
