# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Tailscale webhooks: `t=<timestamp>,v1=<signature>` in Tailscale-Webhook-Signature."""

import json

from canyonos_core.endpoint.webhooks.providers import (
    SIGNATURE_MAX_AGE_SECONDS,
    WebhookReply,
    WebhookRequest,
    body_digest,
    verify_timestamped_hmac,
)


def challenge(request: WebhookRequest, secret: str) -> WebhookReply | None:
    """Tailscale has no setup challenge."""
    return None


def verify(request: WebhookRequest, secret: str) -> bool:
    """True when any v1 signature is the HMAC-SHA256 of `<t>.<body>` and t is under 5 minutes old."""
    return verify_timestamped_hmac(
        request, secret, "tailscale-webhook-signature", "v1", SIGNATURE_MAX_AGE_SECONDS
    )


def event_id(request: WebhookRequest) -> str:
    """Return the body's SHA-256: Tailscale sends no delivery id."""
    return body_digest(request)


def event_type(request: WebhookRequest) -> str:
    """Return the first event's `type`, e.g. `nodeCreated`; one body can carry several events."""
    return json.loads(request.body)[0]["type"]
