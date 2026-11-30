# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Square webhooks: a base64 HMAC-SHA256 of the notification URL and the body in
X-Square-HmacSha256-Signature."""

import base64
import hashlib
import hmac
from datetime import datetime

from canyonos_core.endpoint.webhooks.providers import (
    WebhookReply,
    WebhookRequest,
    body_field,
    is_timestamp_fresh,
)

RETRY_PERIOD_SECONDS = 24 * 60 * 60


def challenge(request: WebhookRequest, secret: str) -> WebhookReply | None:
    """Square has no setup challenge."""
    return None


def verify(request: WebhookRequest, secret: str) -> bool:
    """True when X-Square-HmacSha256-Signature is the HMAC-SHA256 of `<url><body>` under the secret
    and the body's created_at is within Square's 24-hour retry period."""
    signed = request.url.encode() + request.body
    expected = base64.b64encode(
        hmac.new(secret.encode(), signed, hashlib.sha256).digest()
    )
    if not hmac.compare_digest(
        expected, request.headers.get("x-square-hmacsha256-signature", "").encode()
    ):
        return False
    try:
        created_at = datetime.fromisoformat(body_field(request, "created_at"))
    except ValueError:
        return False
    return is_timestamp_fresh(str(int(created_at.timestamp())), RETRY_PERIOD_SECONDS)


def event_id(request: WebhookRequest) -> str:
    """Return the body's `event_id`."""
    return body_field(request, "event_id")


def event_type(request: WebhookRequest) -> str:
    """Return the body's `type`, e.g. `payment.updated`."""
    return body_field(request, "type")
