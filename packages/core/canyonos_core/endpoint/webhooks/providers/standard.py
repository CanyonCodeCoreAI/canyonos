# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Standard Webhooks (standardwebhooks.com), as OpenAI sends them: webhook-id, webhook-timestamp
and webhook-signature headers. Svix, which Resend and Clerk send through, names them svix-*."""

import base64
import hashlib
import hmac

from canyonos_core.endpoint.webhooks.providers import (
    WebhookReply,
    WebhookRequest,
    body_field,
    header_value,
    is_timestamp_fresh,
)


def challenge(request: WebhookRequest, secret: str) -> WebhookReply | None:
    """Standard Webhooks has no setup challenge."""
    return None


def verify(request: WebhookRequest, secret: str) -> bool:
    """True when any v1 signature is the HMAC-SHA256 of `<id>.<timestamp>.<body>` and it is under 5 minutes old."""
    prefix = "svix-" if "svix-id" in request.headers else "webhook-"
    timestamp = request.headers.get(f"{prefix}timestamp", "")
    signed_content = (
        f"{request.headers.get(f'{prefix}id', '')}.{timestamp}.".encode() + request.body
    )
    key = base64.b64decode(secret.removeprefix("whsec_"))
    expected = base64.b64encode(hmac.new(key, signed_content, hashlib.sha256).digest())
    signatures = [
        entry.partition(",")
        for entry in request.headers.get(f"{prefix}signature", "").split()
    ]
    return is_timestamp_fresh(timestamp) and any(
        hmac.compare_digest(expected, signature.encode())
        for version, _, signature in signatures
        if version == "v1"
    )


def event_id(request: WebhookRequest) -> str:
    """Return the message id from webhook-id or svix-id."""
    prefix = "svix-" if "svix-id" in request.headers else "webhook-"
    return header_value(request, f"{prefix}id")


def event_type(request: WebhookRequest) -> str:
    """Return the body's `type`."""
    return body_field(request, "type")
