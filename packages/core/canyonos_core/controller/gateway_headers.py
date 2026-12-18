# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Adds the running future's ID and the agent and function making the call to every LLM
call an agent sends through the LLM gateway, so the gateway can record that call's tokens
on the future, apply the agent's rules and send the function's live prompt. The Local
Controller calls `install` once at startup."""

import asyncio
import importlib
import logging
from functools import wraps

from canyonos_core.llm_gateway.hooks import (
    AGENT_HEADER,
    FUNCTION_HEADER,
    FUTURE_ID_HEADER,
    LLM_PATHS,
    REQUEST_ID_HEADER,
    RUN_HEADER,
)

log = logging.getLogger(__name__)

_PATCH_MARKER = "_canyonos_future_id_header_injection"
# Where a Bedrock call's request context keeps the headers it was sent with, until its attempt ends.
_SENT_HEADERS = "canyonos_sent_headers"


def install(
    get_future_id,
    get_function,
    get_agent,
    get_request_id,
    before_call,
    after_failed_send,
    get_run=None,
):
    """Add the future-id, function, agent and request-id headers, read from the four
    getters, to Bedrock calls when boto3 is installed and to every POST to an
    OpenAI-format or Anthropic LLM path, which the proxy sends to the gateway when it
    names a model.
    `before_call` runs first on each of those calls, given its headers to add to, its URL
    and its body, and returns why it is refused, or None to send it.
    `after_failed_send` runs, given its headers, on each of those calls that failed to send.
    `get_run`, when given, reads the token of the call's run, sent in RUN_HEADER on a run
    after the first."""

    def add_header(headers):
        future_id = get_future_id()
        if future_id:
            headers[FUTURE_ID_HEADER] = future_id
        function = get_function()
        if function:
            headers[FUNCTION_HEADER] = function
        agent = get_agent()
        if agent:
            headers[AGENT_HEADER] = agent
        request_id = get_request_id()
        if request_id:
            headers[REQUEST_ID_HEADER] = request_id
        run = get_run() if get_run else ""
        if run:
            headers[RUN_HEADER] = run

    try:
        import boto3
    except ImportError:
        boto3 = None
    if boto3 is not None:
        session = boto3.Session()

        def before_bedrock_call(request, **kwargs):
            reason = before_call(request.headers, request.url, request.body)
            if reason:
                raise RuntimeError(reason)
            add_header(request.headers)
            request.context[_SENT_HEADERS] = request.headers

        def after_bedrock_attempt(context, exception, **kwargs):
            headers = context.pop(_SENT_HEADERS, None)
            if exception is not None and headers is not None:
                after_failed_send(headers)

        session.events.register_first(
            "before-sign.bedrock-runtime", before_bedrock_call
        )
        # After each attempt; `exception` is set when the attempt failed to send.
        session.events.register(
            "response-received.bedrock-runtime", after_bedrock_attempt
        )
        boto3.DEFAULT_SESSION = session
        log.info("Bedrock calls will carry the future-id header")

    # The SDKs vendor httpx under two distribution names, and a container may have either or both.
    for name in ("httpx", "httpx2"):
        try:
            _patch_httpx(
                importlib.import_module(name),
                add_header,
                before_call,
                after_failed_send,
            )
        except ImportError:
            continue


def _patch_httpx(httpx, add_header, before_call, after_failed_send):
    """Wrap httpx's sync and async send so calls that may reach the gateway run
    `before_call` and carry the headers. A failure adding them leaves the request as
    the agent sent it."""

    def refusal(request, reason):
        """A 403 with `reason`, shaped like the gateway's, so the SDK raises it as is."""
        error = {"type": "llm_policy_blocked", "message": reason}
        return httpx.Response(
            403, json={"message": reason, "error": error}, request=request
        )

    def add_if_gateway(request):
        """Add the headers to a call that may reach the gateway, and return whether it may."""
        try:
            if request.method == "POST" and any(
                p.search(request.url.path) for p in LLM_PATHS.values()
            ):
                add_header(request.headers)
                return True
        except Exception:
            log.warning(
                "Could not add the CanyonOS headers to this call", exc_info=True
            )
        return False

    sync_send = httpx.Client.send
    if not getattr(sync_send, _PATCH_MARKER, False):

        @wraps(sync_send)
        def send(self, request, *args, **kwargs):
            gateway = add_if_gateway(request)
            if gateway and (
                reason := before_call(
                    request.headers, str(request.url), request.content
                )
            ):
                return refusal(request, reason)
            try:
                return sync_send(self, request, *args, **kwargs)
            except BaseException:
                if gateway:
                    after_failed_send(request.headers)
                raise

        setattr(send, _PATCH_MARKER, True)
        httpx.Client.send = send

    async_send = httpx.AsyncClient.send
    if not getattr(async_send, _PATCH_MARKER, False):

        @wraps(async_send)
        async def async_send_with_header(self, request, *args, **kwargs):
            # It may wait for a person's answer, which must not block the event loop.
            gateway = add_if_gateway(request)
            if gateway and (
                reason := await asyncio.to_thread(
                    before_call, request.headers, str(request.url), request.content
                )
            ):
                return refusal(request, reason)
            try:
                return await async_send(self, request, *args, **kwargs)
            except BaseException:
                if gateway:
                    after_failed_send(request.headers)
                raise

        setattr(async_send_with_header, _PATCH_MARKER, True)
        httpx.AsyncClient.send = async_send_with_header
