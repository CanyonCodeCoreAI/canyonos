# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Calendly webhooks: `t=<timestamp>,v1=<signature>` in Calendly-Webhook-Signature."""

from canyonos_core.endpoint.webhooks.providers import (
    WebhookReply,
    WebhookRequest,
    body_digest,
    body_field,
    verify_timestamped_hmac,
)

# Calendly's documented replay tolerance.
SIGNATURE_MAX_AGE_SECONDS = 180


def challenge(request: WebhookRequest, secret: str) -> WebhookReply | None:
    """Calendly has no setup challenge."""
    return None


def verify(request: WebhookRequest, secret: str) -> bool:
    """True when the v1 signature is the HMAC-SHA256 of `<t>.<body>` and t is under 3 minutes old."""
    return verify_timestamped_hmac(
        request, secret, "calendly-webhook-signature", "v1", SIGNATURE_MAX_AGE_SECONDS
    )


def event_id(request: WebhookRequest) -> str:
    """Return the body's SHA-256: Calendly sends no delivery id."""
    return body_digest(request)


def event_type(request: WebhookRequest) -> str:
    """Return the body's `event`, e.g. `invitee.created`."""
    return body_field(request, "event")
