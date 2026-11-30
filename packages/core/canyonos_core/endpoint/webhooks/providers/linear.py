# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Linear webhooks: a hex HMAC-SHA256 of the body in Linear-Signature."""

import json

from canyonos_core.endpoint.webhooks.providers import (
    WebhookReply,
    WebhookRequest,
    body_field,
    header_value,
    is_timestamp_fresh,
    verify_body_hmac,
)


def challenge(request: WebhookRequest, secret: str) -> WebhookReply | None:
    """Linear has no setup challenge."""
    return None


def verify(request: WebhookRequest, secret: str) -> bool:
    """True when Linear-Signature is the body's HMAC-SHA256 and the body's webhookTimestamp is under 5 minutes old."""
    if not verify_body_hmac(request, secret, "linear-signature"):
        return False
    # webhookTimestamp is in milliseconds
    return is_timestamp_fresh(str(json.loads(request.body)["webhookTimestamp"] // 1000))


def event_id(request: WebhookRequest) -> str:
    """Return the delivery id from Linear-Delivery."""
    return header_value(request, "linear-delivery")


def event_type(request: WebhookRequest) -> str:
    """Return Linear-Event and the body's `action`, e.g. `Issue.create`."""
    return f"{header_value(request, 'linear-event')}.{body_field(request, 'action')}"
