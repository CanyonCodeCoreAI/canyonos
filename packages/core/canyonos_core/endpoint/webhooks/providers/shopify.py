# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Shopify webhooks: a base64 HMAC-SHA256 of the body in X-Shopify-Hmac-Sha256."""

import base64
import hashlib
import hmac

from canyonos_core.endpoint.webhooks.providers import (
    WebhookReply,
    WebhookRequest,
    header_value,
)


def challenge(request: WebhookRequest, secret: str) -> WebhookReply | None:
    """Shopify has no setup challenge."""
    return None


def verify(request: WebhookRequest, secret: str) -> bool:
    """True when X-Shopify-Hmac-Sha256 is the body's HMAC-SHA256 under the secret."""
    expected = base64.b64encode(
        hmac.new(secret.encode(), request.body, hashlib.sha256).digest()
    )
    return hmac.compare_digest(
        expected, request.headers.get("x-shopify-hmac-sha256", "").encode()
    )


def event_id(request: WebhookRequest) -> str:
    """Return the delivery id from X-Shopify-Webhook-Id."""
    return header_value(request, "x-shopify-webhook-id")


def event_type(request: WebhookRequest) -> str:
    """Return X-Shopify-Topic, e.g. `orders/create`."""
    return header_value(request, "x-shopify-topic")
