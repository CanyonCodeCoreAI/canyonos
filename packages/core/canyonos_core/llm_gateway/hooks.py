# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The metrics seam every proxied call passes through: it logs the call and, when Redis
is configured, records the token usage its provider reads from the response."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, Optional

import redis

from canyonos_core.llm_gateway import ledger, pricing
from canyonos_core.llm_gateway.budget import (
    RESERVATION_HEADER,
    Budget,
    held,
    release,
)
from canyonos_core.llm_gateway.ledger import LEDGER, workflow_of, written_key
from canyonos_shared.redis_keys import future_key, request_cost_key

if TYPE_CHECKING:
    # Type only: the providers import this module.
    from canyonos_core.llm_gateway.providers.base import Provider

try:
    from canyonos_core.controller.utils.redis_client import (
        connection_options,
        write_unless_locked,
    )
except ImportError:
    from redis_client import connection_options, write_unless_locked

log = logging.getLogger("llm_gateway")

# The agent this replica runs as, which a call that names none of its agents counts as.
REPLICA_AGENT = os.environ.get("CANYONOS_AGENT_NAME")
FUTURE_ID_HEADER = "x-canyonos-future-id"
# The request the call belongs to, whose cost the gateway adds the call's cost to.
REQUEST_ID_HEADER = "x-canyonos-request-id"
# The token of a call's rerun after its replica was lost; absent on a first run.
RUN_HEADER = "x-canyonos-run"
# The agent function making the call, so the gateway can pick its prompt.
FUNCTION_HEADER = "x-canyonos-function"
# The agent making the call, for its prompts, LLM access and governance rules.
AGENT_HEADER = "x-canyonos-agent"
# The workflow group and workflow making the call, sent only to the CanyonOS model
# passthrough, which records its usage under them.
WORKFLOW_GROUP_HEADER = "x-canyonos-workflow-group"
WORKFLOW_HEADER = "x-canyonos-workflow"
# The gateway always runs on localhost inside the agent's own container.
GATEWAY_PORT = int(os.environ.get("CANYONOS_GATEWAY_PORT") or 8081)
GATEWAY_HOST = f"http://127.0.0.1:{GATEWAY_PORT}"
# Every HTTP(S) call in the container leaves through the gateway's proxy on this port.
PROXY_PORT = int(os.environ.get("CANYONOS_PROXY_PORT") or 8082)
# Trusted roots plus the proxy's certificate authority, so clients accept its certificates.
PROXY_CA_BUNDLE = (
    os.environ.get("CANYONOS_PROXY_CA_BUNDLE") or "/tmp/canyonos-proxy/ca-bundle.pem"
)
# The variables clients read their CA bundle from, which every replica points at
# PROXY_CA_BUNDLE, whatever the workflow's .env says.
CA_BUNDLE_ENVS = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "AWS_CA_BUNDLE")
# The workflow's own value of one, from its .env, reaches the replica under this prefix
# and its name, CANYONOS_APP_SSL_CERT_FILE, and the proxy adds that file's certificates
# to PROXY_CA_BUNDLE.
APP_CA_BUNDLE_ENV_PREFIX = "CANYONOS_APP_"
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

    provider: Provider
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
    # The agent making the call, as the gateway resolved it: one this replica runs.
    agent: Optional[str] = None

    def elapsed_ms(self) -> float:
        return (time.monotonic() - self.t0) * 1000.0


def json_body(resp: Any) -> Optional[Dict[str, Any]]:
    """A whole 200 response's JSON body; None for any other response."""
    if getattr(resp, "status", None) != 200:
        return None
    try:
        return json.loads(resp.content.decode("utf-8"))
    except Exception:
        return None


def _guess_model(body: bytes) -> Optional[str]:
    """The JSON body's `model`, or None when it has none, such as a Bedrock call's."""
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
        self.redis = None
        self.budget = None

        if config:
            try:
                self.redis = redis.Redis(
                    host=config.redis_host,
                    port=config.redis_port,
                    decode_responses=True,
                    **connection_options(),
                )
                self.budget = Budget(
                    config.redis_host, config.redis_port, config.budget_redis
                )
                # Counts go to the main machine's Redis, where the CanyonOS API reads them.
                LEDGER.start(self.budget.redis)
                self._free_held_reservations()
                log.info(
                    "Redis telemetry enabled: %s:%s",
                    config.redis_host,
                    config.redis_port,
                )
            except Exception as e:  # noqa: BLE001
                log.warning("Redis not available: %s", e)

    def on_request(self, ctx: Ctx) -> None:
        log.info(
            "→ %s %s /%s model=%s (%d bytes)",
            ctx.provider.name,
            ctx.method,
            ctx.subpath,
            ctx.model,
            len(ctx.body),
        )

    def on_response(self, ctx: Ctx, resp: Any) -> None:
        """Log the response, record its token usage on the calling future and its cost on
        its request in Redis, and count it in the ledger when its cost can't be
        recorded."""
        usage = ctx.provider.usage(ctx.subpath, resp)
        is_stream = getattr(resp, "stream", None) is not None
        workflow = workflow_of(ctx.agent or REPLICA_AGENT)
        if usage is None and getattr(resp, "status", None) == 200:
            log.warning(
                "No token usage found in the %s response to /%s; this call is recorded with 0 tokens",
                ctx.provider.name,
                ctx.subpath,
            )
            LEDGER.count(workflow, ledger.NO_USAGE)

        status = getattr(resp, "status", "?")
        if is_stream and getattr(resp, "stream_error", False):
            status = f"{status} (stream-error)"

        log.info(
            "← %s %s /%s -> %s in %.0fms | %s",
            ctx.provider.name,
            ctx.method,
            ctx.subpath,
            status,
            ctx.elapsed_ms(),
            usage or "no usage",
        )

        future_id = ctx.headers.get(FUTURE_ID_HEADER)
        request_id = ctx.headers.get(REQUEST_ID_HEADER)
        call_id = ctx.headers.get(RESERVATION_HEADER)
        model_id = self.extract_model_id(ctx)
        served_by = self._served_by(resp)
        if served_by and ctx.price_prefix == pricing.LLM_HOSTS[pricing.OPENROUTER_HOST]:
            # Priced at what the provider OpenRouter sent the call to charges.
            ctx.price_prefix = f"{ctx.price_prefix}/{served_by}"
        cost = 0.0
        if usage:
            if pricing.token_prices(model_id, ctx.price_prefix) is None:
                LEDGER.count(workflow, ledger.NO_PRICE)
            cost = pricing.compute_token_cost(
                model_id,
                usage.input_tokens,
                usage.output_tokens,
                usage.input_cache_tokens,
                usage.input_cache_write_tokens,
                prefix=ctx.price_prefix,
            )
        # A call that cost nothing, such as a refused one, is missing no cost.
        if not future_id and (usage or cost):
            log.warning(
                "The %s call to %s has no %s header, so its tokens are on no future",
                ctx.provider.name,
                model_id,
                FUTURE_ID_HEADER,
            )
            LEDGER.count(workflow, ledger.NO_FUTURE_ID)
            LEDGER.count(workflow, ledger.NO_FUTURE_ID_COST, cost)
        if not self.redis:
            log.warning(
                "Redis is not connected, so the tokens of this %s call to %s are not recorded",
                ctx.provider.name,
                model_id,
            )
            return

        try:
            if call_id and request_id and self.budget:
                self._settle(workflow, request_id, call_id, cost)
            # The request's cost goes with the settle when the call reserved budget.
            request_cost = (
                [("INCRBYFLOAT", request_cost_key(request_id), cost)]
                if request_id and usage and not call_id
                else []
            )
            if future_id:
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
                key = future_key(future_id)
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
                    *request_cost,
                ]
                self._write_unless_locked(
                    f"the tokens of {key}",
                    workflow,
                    request_id,
                    commands,
                    cost if request_cost else None,
                )
                log.info("Added telemetry to %s: model=%s %s", key, model_id, counts)
            elif request_cost:
                self._write_unless_locked(
                    f"the cost of request {request_id}",
                    workflow,
                    request_id,
                    request_cost,
                    cost,
                )
        except Exception as e:  # noqa: BLE001
            log.error("Failed to write telemetry: %s", e)

    def _late(self, workflow, cost) -> None:
        """Count a call that ended after cleanup locked its request, so its cost still
        shows; the request's own keys stay gone."""
        LEDGER.count(workflow, ledger.LATE_CALLS)
        LEDGER.count(workflow, ledger.LATE_COST, cost)

    def _write_unless_locked(self, what, workflow, request_id, commands, cost) -> None:
        """Write `commands` unless cleanup locked the request, through the ledger. When
        `cost` is not None the commands carry the call's cost, so a locked request counts
        it as late."""

        once_key = written_key()

        def write():
            written = write_unless_locked(
                self.redis, request_id, *commands, once_key=once_key
            )
            if written is None:
                if cost is not None:
                    self._late(workflow, cost)

        LEDGER.write(what, write, workflow, cost or 0.0)

    def _settle(self, workflow, request_id, call_id, cost) -> None:
        """Add the call's cost to its request and free its reservation, through the
        ledger; a locked request counts the cost as late."""
        budget = self.budget
        if budget is None:
            return
        once_key = written_key()

        def settle():
            if budget.settle(request_id, call_id, cost, once_key) is None:
                self._late(workflow, cost)
            release(request_id, call_id)

        LEDGER.write(f"the cost of request {request_id}", settle, workflow, cost)

    def free(self, request_id, call_id) -> None:
        """Free a reservation of a call that failed before it got a response, through the
        ledger."""
        budget = self.budget
        if not budget or not request_id:
            return

        def free():
            budget.free(request_id, call_id)
            release(request_id, call_id)

        LEDGER.write(
            f"the release of reservation {call_id}",
            free,
            workflow_of(REPLICA_AGENT),
        )

    def _free_held_reservations(self) -> None:
        """Free the reservations a gateway that exited held; sent in the background."""
        budget = self.budget
        if budget is None:
            return
        for request_id, call_id in held():

            def free(request_id=request_id, call_id=call_id):
                budget.free(request_id, call_id)
                release(request_id, call_id)

            log.info("Freeing reservation %s of request %s", call_id, request_id)
            LEDGER.write(
                f"the release of reservation {call_id}",
                free,
                workflow_of(REPLICA_AGENT),
                later=True,
            )

    def extract_model_id(self, ctx: Ctx) -> str:
        """The model the call's body or path names, else "unknown"."""
        return ctx.model or ctx.provider.model_from_path(ctx.subpath) or "unknown"

    @classmethod
    def _served_by(cls, resp: Any) -> Optional[str]:
        """The provider an LLM marketplace says answered the call, from a stream's chunks
        or a whole response's body; None from any other upstream."""
        if getattr(resp, "stream", None) is not None:
            return resp.stream_provider
        data = json_body(resp)
        return None if data is None else data.get("provider")
