# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Configuration, read once from the environment at startup.

OpenAI-format and Anthropic calls carry the agent's own key through.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlsplit

from canyonos_shared.redis_address import default_redis_host, default_redis_port


@dataclass
class Config:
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
    # Host -> the URL calls addressed to it go to instead, such as a test's stand-in.
    upstream_overrides: dict[str, str]

    @classmethod
    def from_env(cls) -> "Config":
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
            redis_host=default_redis_host(),
            redis_port=default_redis_port(),
            budget_redis=os.getenv("CANYONOS_BUDGET_REDIS"),
            upstream_overrides=_upstream_overrides(
                os.getenv("LLM_UPSTREAM_OVERRIDES", "")
            ),
        )


def _upstream_overrides(setting: str) -> dict[str, str]:
    """The stand-in URL of each host LLM_UPSTREAM_OVERRIDES maps, from its
    comma-separated `host=url` pairs. A malformed pair stops the gateway from starting."""
    overrides = {}
    for pair in filter(None, map(str.strip, setting.split(","))):
        host, _, url = (part.strip() for part in pair.partition("="))
        host = host.lower()
        if urlsplit(f"//{host}").hostname != host or not urlsplit(url).hostname:
            raise ValueError(
                f"LLM_UPSTREAM_OVERRIDES: '{pair}' is not host=url, "
                "such as openrouter.ai=http://127.0.0.1:9001"
            )
        overrides[host] = url.rstrip("/")
    return overrides
