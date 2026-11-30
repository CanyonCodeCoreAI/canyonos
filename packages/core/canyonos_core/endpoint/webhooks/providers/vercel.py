# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Vercel webhooks: a hex HMAC-SHA1 of the body in x-vercel-signature."""

import hashlib
import hmac
import json

from canyonos_core.endpoint.webhooks.providers import (
    WebhookReply,
    WebhookRequest,
    body_field,
    is_timestamp_fresh,
)

RETRY_PERIOD_SECONDS = 24 * 60 * 60


def challenge(request: WebhookRequest, secret: str) -> WebhookReply | None:
    """Vercel has no setup challenge."""
    return None


def verify(request: WebhookRequest, secret: str) -> bool:
    """True when x-vercel-signature is the body's HMAC-SHA1 under the secret and the body's
    createdAt is within Vercel's 24-hour retry period."""
    expected = hmac.new(secret.encode(), request.body, hashlib.sha1).hexdigest()
    if not hmac.compare_digest(
        expected.encode(), request.headers.get("x-vercel-signature", "").encode()
    ):
        return False
    try:
        # createdAt is in milliseconds
        created_at = json.loads(request.body)["createdAt"] // 1000
    except (KeyError, TypeError, ValueError):
        return False
    return is_timestamp_fresh(str(created_at), RETRY_PERIOD_SECONDS)


def event_id(request: WebhookRequest) -> str:
    """Return the delivery's `id` from the body."""
    return body_field(request, "id")


def event_type(request: WebhookRequest) -> str:
    """Return the body's `type`, e.g. `deployment.succeeded`."""
    return body_field(request, "type")
