# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Provider base classes and the HTTP forwarding `HttpProvider` subclasses share."""

from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter

from canyonos_core.llm_gateway.hooks import UPSTREAM_HEADER, TokenUsage, json_body

log = logging.getLogger(__name__)

# One session for every call, so connections to each provider are reused.
_SESSION = requests.Session()
# One connection per call a replica runs at once (16 by default), not urllib3's 10.
_ADAPTER = HTTPAdapter(pool_maxsize=16)
_SESSION.mount("https://", _ADAPTER)
_SESSION.mount("http://", _ADAPTER)

# Hop-by-hop, rewritten, and accept-encoding, which requests negotiates and decodes.
DROP_REQUEST_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "accept-encoding",
}

# The content is already decoded, and the WSGI server sets framing headers again.
DROP_RESPONSE_HEADERS = {
    "content-encoding",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
}


@dataclass
class UpstreamRequest:
    """The request to send to an LLM provider."""

    method: str
    url: str
    headers: Dict[str, str]
    params: Dict[str, str] = field(default_factory=dict)


@dataclass
class GatewayResponse:
    """A provider's response as the gateway returns it to the agent, whole or streamed."""

    status: int
    headers: List[Tuple[str, str]]
    content: bytes = b""
    # Set instead of ``content`` when the response is streamed.
    stream: Optional[Iterator[bytes]] = None
    stream_usage: Optional[dict] = None
    # The provider an LLM marketplace's chunks say answered the call, read as they arrive.
    stream_provider: Optional[str] = None
    stream_error: bool = False

    def json(self):
        return json.loads(self.content.decode("utf-8"))


def client_headers(incoming, drop: Iterable[str] = ()) -> Dict[str, str]:
    """Copy the caller's headers minus the ones we must not forward."""
    extra = {d.lower() for d in drop}
    return {
        k: v
        for k, v in incoming.headers.items()
        if k.lower() not in DROP_REQUEST_HEADERS and k.lower() not in extra
    }


def _filter_response_headers(headers) -> List[Tuple[str, str]]:
    return [
        (k, v) for k, v in headers.items() if k.lower() not in DROP_RESPONSE_HEADERS
    ]


class Provider(ABC):
    """Base class for an LLM provider the gateway forwards to."""

    name = "base"

    def __init__(self, cfg):
        self.cfg = cfg

    @abstractmethod
    def forward(
        self, req, subpath: str, body: bytes, added_headers: Dict[str, str]
    ) -> GatewayResponse:
        """Send the agent's request to the provider, with `added_headers` over the
        agent's own of the same name, and return its response."""

    @abstractmethod
    def set_system(self, params: dict, subpath: str, text: str) -> bool:
        """Put text into the request as its system prompt; False when this call has no place for one."""

    @abstractmethod
    def usage(self, subpath: str, resp: GatewayResponse) -> Optional[TokenUsage]:
        """The call's token usage, from the stream or the whole response; None if it has none."""

    def model_from_path(self, subpath: str) -> Optional[str]:
        """The model the call's subpath names; None when only its body names one."""
        return None

    def switch_model(self, subpath: str, body: bytes, model: str) -> Tuple[str, bytes]:
        """The call's subpath and body asking for `model` instead, in the body's `model` field."""
        try:
            payload = json.loads(body)
        except ValueError:
            return subpath, body
        if not isinstance(payload, dict) or payload.get("model") in (None, model):
            return subpath, body
        payload["model"] = model
        return subpath, json.dumps(payload).encode("utf-8")


def usage_of(resp: GatewayResponse, parse) -> Optional[TokenUsage]:
    """`parse` applied to a stream's usage, or to a whole response's "usage" key."""
    if resp.stream is not None:
        return parse(resp.stream_usage)
    data = json_body(resp)
    return None if data is None else parse(data.get("usage"))


def anthropic_usage(
    usage: Optional[Dict[str, Any]],
) -> Optional[TokenUsage]:
    """Usage in Anthropic's schema, from its own API or a Bedrock invoke."""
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


def _parse_llm_stream_line(line: bytes) -> Optional[dict]:
    """Decode one streamed LLM response "data:" line into a dict, or None if it carries no JSON."""
    if not line.startswith(b"data:"):
        return None
    data = line[len(b"data:") :].strip()
    if not data or data == b"[DONE]":
        return None
    try:
        return json.loads(data)
    except ValueError:
        return None


class HttpProvider(Provider):
    """A straight HTTP reverse proxy to the host the agent addressed."""

    def target(self, req, subpath: str) -> UpstreamRequest:
        """The agent's request, with its own credentials, to the host it addressed, or
        to that host's stand-in when LLM_UPSTREAM_OVERRIDES maps one."""
        upstream = req.headers[UPSTREAM_HEADER]
        upstream = self.cfg.upstream_overrides.get(
            urlsplit(upstream).hostname, upstream
        )
        return UpstreamRequest(
            method=req.method,
            url=f"{upstream}/{subpath}",
            headers=client_headers(req, drop=[UPSTREAM_HEADER]),
            params=req.args.to_dict(flat=True),
        )

    @abstractmethod
    def merge_stream_usage(self, payload: dict, usage: Dict[str, Any]) -> None:
        """Add the token usage one streamed event carries to `usage`."""
        raise NotImplementedError

    def forward(self, req, subpath, body, added_headers):
        """Send the request upstream, with `added_headers` over the agent's own of the
        same name, and return the response; server-sent-event replies are streamed back
        as they arrive."""
        up = self.target(req, subpath)
        up.headers = {
            name: value
            for name, value in up.headers.items()
            if name.lower() not in added_headers
        } | added_headers
        resp = _SESSION.request(
            up.method,
            up.url,
            headers=up.headers,
            params=up.params,
            data=body,
            timeout=(self.cfg.connect_timeout, self.cfg.read_timeout),
            stream=True,
        )
        headers = _filter_response_headers(resp.headers)
        # Media types are case-insensitive and may carry parameters.
        content_type = resp.headers.get("Content-Type", "")
        if content_type.split(";", 1)[0].strip().lower() != "text/event-stream":
            return GatewayResponse(
                status=resp.status_code, headers=headers, content=resp.content
            )
        pr = GatewayResponse(status=resp.status_code, headers=headers)
        pr.stream = self._relay_llm_stream(resp, pr)
        return pr

    def _relay_llm_stream(self, resp, pr: GatewayResponse):
        """Relay streamed LLM response bytes untouched while folding usage out of the events in passing."""
        usage: Dict[str, Any] = {}
        buf = b""
        completed = False
        try:
            for chunk in resp.iter_content(chunk_size=None):
                yield chunk
                buf += chunk
                lines = buf.split(b"\n")
                buf = lines.pop()
                for line in lines:
                    try:
                        payload = _parse_llm_stream_line(line)
                        if isinstance(payload, dict):
                            self.merge_stream_usage(payload, usage)
                            pr.stream_provider = payload.get(
                                "provider", pr.stream_provider
                            )
                    except Exception:
                        log.warning(
                            "Failed to parse stream usage for telemetry", exc_info=True
                        )
                        pr.stream_error = True
            completed = True
        except Exception:
            log.warning("LLM upstream stream ended early", exc_info=True)
            pr.stream_error = True
            raise
        finally:
            resp.close()
            # A disconnect's partial usage would read as a finished, cheaper call.
            if usage and (completed or pr.stream_error):
                pr.stream_usage = usage
