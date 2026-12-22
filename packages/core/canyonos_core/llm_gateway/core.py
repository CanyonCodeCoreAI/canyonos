# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The single choke point every proxied call flows through."""

from __future__ import annotations

import json
import logging
import time
from typing import TYPE_CHECKING, Optional
from urllib.parse import urlsplit

from flask import Response, stream_with_context

from canyonos_core.llm_gateway import budget, pricing, prompts, routing
from canyonos_core.llm_gateway.budget import MAX_COST_MODEL_HEADER, RESERVATION_HEADER
from canyonos_core.llm_gateway.hooks import (
    AGENT_HEADER,
    FUNCTION_HEADER,
    FUTURE_ID_HEADER,
    REQUEST_ID_HEADER,
    RUN_HEADER,
    UPSTREAM_HEADER,
    WORKFLOW_GROUP_HEADER,
    WORKFLOW_HEADER,
    Ctx,
    _guess_model,
)
from canyonos_core.llm_gateway.providers.base import GatewayResponse
from canyonos_core.llm_gateway.replay import Replay
from canyonos_core.llm_gateway.routing import (
    HOSTED_AGENTS,
    REPLICA_AGENT,
    route,
)

try:
    from canyonos_core.controller import governance
except ImportError:
    import canyonos_governance as governance

if TYPE_CHECKING:
    from canyonos_core.llm_gateway.providers.base import Provider

log = logging.getLogger("llm_gateway")

# Under boto3's 60s read timeout.
PAUSE_SECONDS = 55

_replay = None


def denied_response(reason: str) -> GatewayResponse:
    """A 403 that the OpenAI, Anthropic and boto3 clients all surface with the reason."""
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


def _replay_for(hooks):
    """The Replay on the hooks' Redis, made on first use; None without Redis."""
    global _replay
    if _replay is None and hooks._redis is not None:
        _replay = Replay(hooks._redis)
    return _replay


def _wait_while_paused(agent_name) -> Optional[str]:
    """Hold the call while `agent_name`'s spend rule pauses it, up to PAUSE_SECONDS, and
    return why it is refused, or None to let it through."""
    rule = governance.tripped_rule(routing.rules, agent_name) if routing.rules else None
    kind = rule and rule["action"]["kind"]
    if kind != "pause":
        return None
    log.info("Holding %s's call: it is over its spend cap", agent_name)
    deadline = time.monotonic() + PAUSE_SECONDS
    while kind == "pause" and time.monotonic() < deadline:
        time.sleep(1)
        rule = governance.tripped_rule(routing.rules, agent_name)
        kind = rule and rule["action"]["kind"]
    if kind == "pause":
        return (
            f"canyonos paused: {agent_name} is over its spend cap and it was not "
            f"raised within {PAUSE_SECONDS}s"
        )
    if kind == "deny":
        return f"canyonos denied: {agent_name} is over its spend cap"
    return None


def _attribution(agent_name, headers) -> dict[str, str]:
    """The headers naming the workflow group, workflow, agent, function and request a
    call comes from, each one only when it is known."""
    values = {
        WORKFLOW_GROUP_HEADER: routing.workflow_group_id,
        WORKFLOW_HEADER: routing.workflow_ids.get((agent_name or "").partition(".")[0]),
        AGENT_HEADER: agent_name,
        FUNCTION_HEADER: headers.get(FUNCTION_HEADER),
        REQUEST_ID_HEADER: headers.get(REQUEST_ID_HEADER),
    }
    return {name: value for name, value in values.items() if value}


def proxy_request(hooks, provider: Provider, subpath, flask_request):
    """Forward one agent call to its provider, on the model its max cost, governance or
    router switched it to, and record its token usage on the calling future. A call
    the router's model refuses with a 4xx goes out again on its own model."""
    body = flask_request.get_data()
    agent_name = flask_request.headers.get(AGENT_HEADER)
    # Agent code can set this header, so only trust agents this replica runs.
    if agent_name not in HOSTED_AGENTS:
        agent_name = REPLICA_AGENT
    # A call that may run again keeps its model responses, and a rerun gets them back.
    future_id = flask_request.headers.get(FUTURE_ID_HEADER)
    request_id = flask_request.headers.get(REQUEST_ID_HEADER)
    replay = _replay_for(hooks) if future_id and request_id else None
    kept_field = None
    if replay is not None and replay.enabled(agent_name):
        run = flask_request.headers.get(RUN_HEADER) or ""
        kept_field = replay.field(future_id, run, body)
        kept = replay.kept(future_id, kept_field)
        if kept is not None:
            status, headers, content = kept
            reservation = flask_request.headers.get(RESERVATION_HEADER)
            if reservation:
                hooks.free(request_id, reservation)
            log.info(
                "Answering %s's model call from its earlier run (future=%s)",
                agent_name,
                future_id,
            )
            return Response(content, status=status, headers=headers)
    # Calls made inside a future already had the spend-cap pause handled in the agent's process.
    paused = (
        None
        if flask_request.headers.get(FUTURE_ID_HEADER)
        else _wait_while_paused(agent_name)
    )
    prompt_name = f"{agent_name}.{flask_request.headers.get(FUNCTION_HEADER)}"
    model = _guess_model(body) or provider.model_from_path(subpath)
    routed = (
        routing.ask_router(
            prompt_name,
            model,
            body,
            flask_request.headers.get(REQUEST_ID_HEADER),
            flask_request.headers.get(FUTURE_ID_HEADER),
        )
        if model
        else {}
    )
    imposed = flask_request.headers.get(MAX_COST_MODEL_HEADER) or (
        governance.model_for(routing.rules, agent_name) if routing.rules else None
    )
    target = imposed or routed.get("model")
    routed_away = False
    if target:
        switched = provider.switch_model(subpath, body, target)
        if switched != (subpath, body):
            routed_away = not imposed
            subpath, body = switched
            log.info("Switched %s's call to %s", agent_name, target)
    body, prompt_version = prompts.apply(provider, prompt_name, subpath, body)
    host = urlsplit(flask_request.headers.get(UPSTREAM_HEADER, "")).hostname
    if provider.name == "openai" and host == pricing.OPENROUTER_HOST:
        body = routing.set_openrouter_provider(
            prompt_name, body, routed.get("provider")
        )
    ctx = Ctx(
        provider=provider,
        method=flask_request.method,
        subpath=subpath,
        body=body,
        headers={k.lower(): v for k, v in flask_request.headers.items()},
        t0=time.monotonic(),
        model=_guess_model(body),
        prompt_name=prompt_name if prompt_version else None,
        prompt_version=prompt_version,
        price_prefix=pricing.LLM_HOSTS.get(pricing.llm_host(host)),
        agent=agent_name,
    )
    call_id = ctx.headers.get(RESERVATION_HEADER)
    if call_id:
        # Freed when the gateway starts again, if it exits before the call settles.
        budget.hold(ctx.headers.get(REQUEST_ID_HEADER), call_id)
    attribution = (
        _attribution(agent_name, flask_request.headers)
        if pricing.is_model_access(host, f"/{subpath}")
        else {}
    )
    hooks.on_request(ctx)
    denied = paused or route(
        agent_name, hooks._extract_model_id(ctx), body, ctx.price_prefix
    )
    if denied:
        pr = denied_response(denied)
    else:
        try:
            pr = provider.forward(flask_request, subpath, body, attribution)
            if routed_away and model and 400 <= pr.status < 500:
                subpath, body = provider.switch_model(subpath, body, model)
                ctx.subpath, ctx.body, ctx.model = subpath, body, _guess_model(body)
                log.info(
                    "%s refused %s's call; sending it on %s", target, agent_name, model
                )
                pr = provider.forward(flask_request, subpath, body, attribution)
        except Exception:
            if call_id:
                hooks.free(ctx.headers.get(REQUEST_ID_HEADER), call_id)
            raise

    stream = pr.stream
    if stream is not None:

        def relay():
            chunks = [] if kept_field and replay is not None else None
            try:
                for chunk in stream:
                    if chunks is not None:
                        chunks.append(chunk)
                    yield chunk
                if chunks is not None and replay is not None:
                    # Only a stream that ended: a cut one is called again on a rerun.
                    replay.keep(
                        request_id,
                        agent_name,
                        future_id,
                        kept_field,
                        pr.status,
                        pr.headers,
                        b"".join(
                            c if isinstance(c, bytes) else c.encode() for c in chunks
                        ),
                    )
            finally:
                hooks.on_response(ctx, pr)

        return Response(
            stream_with_context(relay()),
            status=pr.status,
            headers=pr.headers,
            direct_passthrough=True,
        )

    hooks.on_response(ctx, pr)
    if kept_field and replay is not None:
        replay.keep(
            request_id,
            agent_name,
            future_id,
            kept_field,
            pr.status,
            pr.headers,
            pr.content,
        )
    return Response(pr.content, status=pr.status, headers=pr.headers)
