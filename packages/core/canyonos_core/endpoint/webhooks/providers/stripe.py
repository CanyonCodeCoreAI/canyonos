# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Stripe webhooks: `t=<timestamp>,v1=<signature>` in Stripe-Signature."""

from canyonos_core.endpoint.webhooks.providers import (
    SIGNATURE_MAX_AGE_SECONDS,
    WebhookReply,
    WebhookRequest,
    body_field,
    verify_timestamped_hmac,
)


def challenge(request: WebhookRequest, secret: str) -> WebhookReply | None:
    """Stripe has no setup challenge."""
    return None


def verify(request: WebhookRequest, secret: str) -> bool:
    """True when any v1 signature is the HMAC-SHA256 of `<t>.<body>` and t is under 5 minutes old."""
    return verify_timestamped_hmac(
        request, secret, "stripe-signature", "v1", SIGNATURE_MAX_AGE_SECONDS
    )


def event_id(request: WebhookRequest) -> str:
    """Return the event's `id` from the body."""
    return body_field(request, "id")


def event_type(request: WebhookRequest) -> str:
    """Return the event's `type` from the body, e.g. `payment_intent.succeeded`."""
    return body_field(request, "type")
