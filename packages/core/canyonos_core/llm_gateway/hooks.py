# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The metrics seam.

Every proxied call passes through ``on_request`` / ``on_response``, which logs
and (when Redis is configured) extracts token usage per provider/op/model --
see ``Hooks._extract_usage``. Bedrock invoke's usage schema is only known for
anthropic.* models today; other model families remain unhandled.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional

import redis

from canyonos_core.llm_gateway import pricing
from canyonos_core.llm_gateway.budget import RESERVATION_HEADER, Budget

try:
    from canyonos_core.controller.utils.redis_client import (
        connection_options,
        write_unless_locked,
    )
except ImportError:
    from redis_client import connection_options, write_unless_locked

log = logging.getLogger("llm_gateway")

FUTURE_ID_HEADER = "x-canyonos-future-id"
# The request the call belongs to, whose cost the gateway adds the call's cost to.
REQUEST_ID_HEADER = "x-canyonos-request-id"
# The agent function making the call, so the gateway can pick its prompt.
FUNCTION_HEADER = "x-canyonos-function"
# The agent making the call, for its prompts, LLM access and governance rules.
AGENT_HEADER = "x-canyonos-agent"
# The workflow group and workflow making the call, sent only to the CanyonOS model
# passthrough, which records its usage under them.
WORKFLOW_GROUP_HEADER = "x-canyonos-workflow-group"
WORKFLOW_HEADER = "x-canyonos-workflow"
# The gateway always runs on localhost inside the agent's own container.
GATEWAY_HOST = "http://127.0.0.1:8081"
# Every HTTP(S) call in the container leaves through the gateway's proxy on this port.
PROXY_PORT = 8082
# Trusted roots plus the proxy's certificate authority, so clients accept its certificates.
PROXY_CA_BUNDLE = "/tmp/canyonos-proxy/ca-bundle.pem"
# Where an LLM call was addressed (scheme://host:port) before the proxy sent it to the gateway.
UPSTREAM_HEADER = "x-canyonos-upstream"
# The paths of each provider's LLM calls, which the container's proxy sends to the gateway.
LLM_PATHS = {
    "openai": re.compile(
        r"/((chat/)?completions|embeddings|responses(/input_tokens)?)$"
    ),
    "anthropic": re.compile(r"/messages(/count_tokens)?$"),
}


@dataclass
class TokenUsage:
    """Token usage extracted from LLM responses."""

    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    input_cache_tokens: int = 0
    input_cache_write_tokens: int = 0

    def __repr__(self):
        parts = [f"in={self.input_tokens}", f"out={self.output_tokens}"]
        if self.input_cache_tokens:
            parts.append(f"cache_read={self.input_cache_tokens}")
        if self.input_cache_write_tokens:
            parts.append(f"cache_write={self.input_cache_write_tokens}")
        return f"TokenUsage({', '.join(parts)})"


@dataclass
class Ctx:
    """What the gateway knows about one request, for the logging and telemetry hooks."""

    provider: str
    method: str
    subpath: str
    body: bytes
    headers: Dict[str, str]
    t0: float
    model: Optional[str] = None
    prompt_name: Optional[str] = None
    prompt_version: Optional[str] = None
    # LiteLLM's price prefix for the host an OpenAI-format call went to, e.g. "together_ai".
    price_prefix: Optional[str] = None

    def elapsed_ms(self) -> float:
        """Return milliseconds since the request started."""
        return (time.monotonic() - self.t0) * 1000.0


def _guess_model(body: bytes) -> Optional[str]:
    """Best-effort model name from the JSON body.

    Never raises. Returns None for requests whose model isn't in the body
    (e.g. Bedrock, where it's in the path and already shown via the subpath).
    """
    try:
        model = json.loads(body).get("model")
        return model if isinstance(model, str) else None
    except Exception:
        return None


class Hooks:
    """Called before and after every proxied request: logs it and records its token
    usage on the calling future in Redis."""

    def __init__(self, config=None):
        self.config = config
        self._redis = None
        self.budget = None

        if config:
            try:
                self._redis = redis.Redis(
                    host=config.redis_host,
                    port=config.redis_port,
                    decode_responses=True,
                    **connection_options(),
                )
                self.budget = Budget(
                    config.redis_host, config.redis_port, config.budget_redis
                )
                log.info(
                    "Redis telemetry enabled: %s:%s",
                    config.redis_host,
                    config.redis_port,
                )
            except Exception as e:
                log.warning("Redis not available: %s", e)

    def on_request(self, ctx: Ctx) -> None:
        """Log an incoming request."""
        log.info(
            "→ %s %s /%s model=%s (%d bytes)",
            ctx.provider,
            ctx.method,
            ctx.subpath,
            ctx.model,
            len(ctx.body),
        )

    def on_response(self, ctx: Ctx, resp: Any) -> None:
        """Log the response and, when the request names a future, record its token usage
        on that future in Redis."""
        usage = self._extract_usage(ctx, resp)
        is_stream = getattr(resp, "stream", None) is not None
        if usage is None and getattr(resp, "status", None) == 200:
            log.warning(
                "No token usage found in the %s response to /%s; this call is recorded with 0 tokens",
                ctx.provider,
                ctx.subpath,
            )

        status = getattr(resp, "status", "?")
        if is_stream and getattr(resp, "stream_error", False):
            status = f"{status} (stream-error)"

        log.info(
            "← %s %s /%s -> %s in %.0fms | %s",
            ctx.provider,
            ctx.method,
            ctx.subpath,
            status,
            ctx.elapsed_ms(),
            usage or "no usage",
        )

        future_id = ctx.headers.get(FUTURE_ID_HEADER)
        model_id = self._extract_model_id(ctx)
        if not self._redis:
            log.warning(
                "Redis is not connected, so the tokens of this %s call to %s are not recorded",
                ctx.provider,
                model_id,
            )
        elif not future_id:
            log.warning(
                "The %s call to %s has no %s header, so its tokens are not recorded",
                ctx.provider,
                model_id,
                FUTURE_ID_HEADER,
            )
        else:
            try:
                is_error = resp.status >= 400 or (
                    is_stream and getattr(resp, "stream_error", False)
                )

                counts = {"error_count": 1 if is_error else 0}
                if usage:
                    counts.update(
                        {
                            "gen_ai.usage.input_tokens": usage.input_tokens,
                            "gen_ai.usage.output_tokens": usage.output_tokens,
                            "token_count": usage.total_tokens,
                            "gen_ai.usage.cache_read.input_tokens": usage.input_cache_tokens,
                            "input_cache_write_tokens": usage.input_cache_write_tokens,
                        }
                    )

                # A future can make several LLM calls, so each call adds to its totals.
                key = f"future:{future_id}"
                served_by = self._served_by(resp)
                if (
                    served_by
                    and ctx.price_prefix == pricing.LLM_HOSTS[pricing.OPENROUTER_HOST]
                ):
                    # Priced at what the provider OpenRouter sent the call to charges.
                    ctx.price_prefix = f"{ctx.price_prefix}/{served_by}"
                fields = {
                    "gen_ai.request.model": model_id,
                    "price_prefix": ctx.price_prefix or "",
                }
                if served_by:
                    fields["gen_ai.provider.name"] = served_by
                if ctx.prompt_version:
                    fields["prompt_name"] = ctx.prompt_name
                    fields["prompt_version"] = ctx.prompt_version
                commands = [
                    ("HSET", key, fields),
                    *(
                        ("HINCRBY", key, field, count)
                        for field, count in counts.items()
                    ),
                ]
                request_id = ctx.headers.get(REQUEST_ID_HEADER)
                cost = (
                    pricing.compute_token_cost(
                        model_id,
                        usage.input_tokens,
                        usage.output_tokens,
                        usage.input_cache_tokens,
                        usage.input_cache_write_tokens,
                        prefix=ctx.price_prefix,
                    )
                    if request_id and usage
                    else 0.0
                )
                if RESERVATION_HEADER in ctx.headers and self.budget:
                    self.budget.settle(
                        request_id, ctx.headers[RESERVATION_HEADER], cost
                    )
                elif request_id and usage:
                    commands.append(("INCRBYFLOAT", f"request:{request_id}:cost", cost))
                # A call that ends after cleanup locked its request records nothing.
                write_unless_locked(self._redis, request_id, *commands)
                log.info("Added telemetry to %s: model=%s %s", key, model_id, counts)
            except Exception as e:
                log.error("Failed to write telemetry: %s", e)

    def _extract_model_id(self, ctx: Ctx) -> str:
        """Extract model ID from context or subpath."""
        if ctx.model:
            return ctx.model
        if ctx.provider == "bedrock":
            model_id, _op = self._bedrock_model_and_op(ctx.subpath)
            if model_id:
                return model_id
        return "unknown"

    @staticmethod
    def _bedrock_model_and_op(subpath: str):
        """Split a Bedrock subpath ("model/<modelId>/<op>") into (model_id, op); (None, None) if unrecognized."""
        if not subpath.startswith("model/"):
            return None, None
        model_id, sep, op = subpath[len("model/") :].rpartition("/")
        return (model_id, op) if sep else (None, None)

    def _extract_usage(self, ctx: Ctx, resp: Any) -> Optional[TokenUsage]:
        """Dispatch to the right usage schema for this provider/op/model."""
        is_stream = getattr(resp, "stream", None) is not None

        if ctx.provider == "bedrock":
            if is_stream:
                return self._usage_from_dict(getattr(resp, "stream_usage", None))
            model_id, op = self._bedrock_model_and_op(ctx.subpath)
            # invoke's body is model-native; only anthropic.*'s schema is known so far.
            if op == "invoke" and (model_id or "").startswith("anthropic."):
                return self._extract_json_usage(resp, self._usage_from_anthropic_dict)
            return self._extract_json_usage(resp, self._usage_from_dict)

        if ctx.provider == "anthropic":
            if is_stream:
                return self._usage_from_anthropic_dict(
                    getattr(resp, "stream_usage", None)
                )
            return self._extract_json_usage(resp, self._usage_from_anthropic_dict)

        if ctx.provider == "openai":
            if is_stream:
                return self._usage_from_openai_dict(getattr(resp, "stream_usage", None))
            return self._extract_json_usage(resp, self._usage_from_openai_dict)

        return None

    @staticmethod
    def _json_body(resp: Any) -> Optional[Dict[str, Any]]:
        """A whole 200 response's JSON body; None for any other response."""
        if getattr(resp, "status", None) != 200:
            return None
        try:
            return json.loads(resp.content.decode("utf-8"))
        except Exception:
            return None

    @classmethod
    def _extract_json_usage(cls, resp: Any, parser) -> Optional[TokenUsage]:
        """Parse resp.content as JSON and hand its "usage" key to `parser`."""
        data = cls._json_body(resp)
        return None if data is None else parser(data.get("usage"))

    @classmethod
    def _served_by(cls, resp: Any) -> Optional[str]:
        """The provider an LLM marketplace says answered the call, from a stream's chunks
        or a whole response's body; None from any other upstream."""
        if getattr(resp, "stream", None) is not None:
            return resp.stream_provider
        data = cls._json_body(resp)
        return None if data is None else data.get("provider")

    @staticmethod
    def _usage_from_dict(usage: Optional[Dict[str, Any]]) -> Optional[TokenUsage]:
        """Bedrock Converse's usage schema (camelCase), used for both converse and converse-stream."""
        if not usage:
            return None
        cache_read = usage.get("cacheReadInputTokens", 0)
        cache_write = usage.get("cacheWriteInputTokens", 0)
        return TokenUsage(
            input_tokens=usage.get("inputTokens", 0) + cache_read + cache_write,
            output_tokens=usage.get("outputTokens", 0),
            total_tokens=usage.get("totalTokens", 0),
            input_cache_tokens=cache_read,
            input_cache_write_tokens=cache_write,
        )

    @staticmethod
    def _usage_from_anthropic_dict(
        usage: Optional[Dict[str, Any]],
    ) -> Optional[TokenUsage]:
        """Anthropic's native usage schema (snake_case, no total field); shared by direct Anthropic API calls and Bedrock invoke for anthropic.* models, since Bedrock returns Anthropic's own response body unchanged for that op."""
        if not usage:
            return None
        cache_read = usage.get("cache_read_input_tokens", 0)
        cache_write = usage.get("cache_creation_input_tokens", 0)
        input_tokens = usage.get("input_tokens", 0) + cache_read + cache_write
        output_tokens = usage.get("output_tokens", 0)
        return TokenUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            input_cache_tokens=cache_read,
            input_cache_write_tokens=cache_write,
        )

    @staticmethod
    def _usage_from_openai_dict(
        usage: Optional[Dict[str, Any]],
    ) -> Optional[TokenUsage]:
        """OpenAI's native usage schema: Chat Completions counts prompt/completion tokens,
        the Responses API input/output tokens."""
        if not usage:
            return None
        input_tokens = usage.get("prompt_tokens", usage.get("input_tokens", 0))
        output_tokens = usage.get("completion_tokens", usage.get("output_tokens", 0))
        details = (
            usage.get("prompt_tokens_details")
            or usage.get("input_tokens_details")
            or {}
        )
        return TokenUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=usage.get("total_tokens", input_tokens + output_tokens),
            input_cache_tokens=details.get("cached_tokens", 0),
        )
