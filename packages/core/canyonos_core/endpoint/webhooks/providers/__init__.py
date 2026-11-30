# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Webhook providers: each module checks one service's signatures and reads its event id and type."""

import hashlib
import hmac
import json
import time
from dataclasses import dataclass, field

SIGNATURE_MAX_AGE_SECONDS = 300


@dataclass(frozen=True)
class WebhookRequest:
    """One incoming webhook request; header names are lower-cased, the body is the raw bytes,
    and url is the address the provider was given."""

    method: str
    query: dict[str, str]
    headers: dict[str, str]
    body: bytes
    url: str


@dataclass(frozen=True)
class WebhookReply:
    """A reply the endpoint sends back as is, such as a setup challenge answer."""

    status: int
    body: str = ""
    content_type: str = "text/plain"
    headers: dict[str, str] = field(default_factory=dict)


def is_timestamp_fresh(
    timestamp: str, max_age_seconds: int = SIGNATURE_MAX_AGE_SECONDS
) -> bool:
    """True when a Unix-seconds timestamp is within max_age_seconds of now; False when it is not a number."""
    try:
        return abs(time.time() - int(timestamp)) <= max_age_seconds
    except ValueError:
        return False


def header_value(request: WebhookRequest, name: str) -> str:
    """Return a header's value; raise ValueError when the request does not have it."""
    if name not in request.headers:
        raise ValueError(f"missing {name} header")
    return request.headers[name]


def verify_timestamped_hmac(
    request: WebhookRequest,
    secret: str,
    header: str,
    scheme: str,
    max_age_seconds: int,
) -> bool:
    """True when any `<scheme>=` signature in a `t=<timestamp>,<scheme>=<hex>` header is the
    HMAC-SHA256 of `<t>.<body>` and t is within `max_age_seconds` of now."""
    entries = [
        entry.partition("=") for entry in request.headers.get(header, "").split(",")
    ]
    timestamp = next((value for key, _, value in entries if key == "t"), "")
    signed_payload = timestamp.encode() + b"." + request.body
    expected = (
        hmac.new(secret.encode(), signed_payload, hashlib.sha256).hexdigest().encode()
    )
    return is_timestamp_fresh(timestamp, max_age_seconds) and any(
        hmac.compare_digest(expected, value.encode())
        for key, _, value in entries
        if key == scheme
    )


def verify_body_hmac(
    request: WebhookRequest, secret: str, header: str, prefix: str = ""
) -> bool:
    """True when `header` is `prefix` plus the hex HMAC-SHA256 of the body under the secret."""
    expected = hmac.new(secret.encode(), request.body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(
        (prefix + expected).encode(), request.headers.get(header, "").encode()
    )


def body_digest(request: WebhookRequest) -> str:
    """The SHA-256 of the raw body: the event id of a provider that sends none, so an identical resend is a repeat."""
    return hashlib.sha256(request.body).hexdigest()


def body_field(request: WebhookRequest, *path: str) -> str:
    """Return the string at `path` in the JSON body; raise ValueError when it is not there."""
    value = json.loads(request.body)
    for key in path:
        if not isinstance(value, dict) or key not in value:
            raise ValueError(f"body has no {'.'.join(path)}")
        value = value[key]
    if not isinstance(value, str):
        raise ValueError(f"body {'.'.join(path)} is not a string")
    return value


from canyonos_core.endpoint.webhooks.providers import (
    attio,
    calendly,
    discord,
    elevenlabs,
    firecrawl,
    github,
    gitlab,
    linear,
    shopify,
    slack,
    square,
    standard,
    stripe,
    tailscale,
    vercel,
)

PROVIDERS = {
    "attio": attio,
    "calendly": calendly,
    "clerk": standard,
    "discord": discord,
    "elevenlabs": elevenlabs,
    "firecrawl": firecrawl,
    "github": github,
    "gitlab": gitlab,
    "linear": linear,
    "openai": standard,
    "resend": standard,
    "shopify": shopify,
    "slack": slack,
    "square": square,
    "standard": standard,
    "stripe": stripe,
    "tailscale": tailscale,
    "vercel": vercel,
}
