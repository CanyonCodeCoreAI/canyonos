# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Discord interactions and Webhook Events: an Ed25519 signature in X-Signature-Ed25519,
checked with the application's public key."""

import json

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from canyonos_core.endpoint.webhooks.providers import (
    WebhookReply,
    WebhookRequest,
    body_digest,
    body_field,
    is_timestamp_fresh,
)

RETRY_PERIOD_SECONDS = 10 * 60

INTERACTION_TYPES = {
    2: "APPLICATION_COMMAND",
    3: "MESSAGE_COMPONENT",
    4: "APPLICATION_COMMAND_AUTOCOMPLETE",
    5: "MODAL_SUBMIT",
}


def challenge(request: WebhookRequest, secret: str) -> WebhookReply | None:
    """Answer a PING: a PONG for an interaction, an empty 204 for a webhook event."""
    body = json.loads(request.body)
    if body.get("type") == 0:
        return WebhookReply(status=204)
    # Interactions use type 1 for PING; webhook events use it for an event, which has `event`.
    if body.get("type") == 1 and "event" not in body:
        return WebhookReply(
            status=200, body='{"type": 1}', content_type="application/json"
        )
    return None


def verify(request: WebhookRequest, secret: str) -> bool:
    """True when X-Signature-Ed25519 signs `<X-Signature-Timestamp><body>` under the public key
    and that timestamp is within Discord's 10-minute retry period."""
    public_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(secret))
    message = request.headers.get("x-signature-timestamp", "").encode() + request.body
    try:
        public_key.verify(
            bytes.fromhex(request.headers.get("x-signature-ed25519", "")), message
        )
    except (InvalidSignature, ValueError):
        return False
    return is_timestamp_fresh(
        request.headers.get("x-signature-timestamp", ""), RETRY_PERIOD_SECONDS
    )


def event_id(request: WebhookRequest) -> str:
    """Return the interaction's `id`; a webhook event has none, so the body's SHA-256."""
    if "event" in json.loads(request.body):
        return body_digest(request)
    return body_field(request, "id")


def event_type(request: WebhookRequest) -> str:
    """Return a webhook event's `event.type` (e.g. `APPLICATION_AUTHORIZED`), or the interaction
    type's name (e.g. `APPLICATION_COMMAND`)."""
    body = json.loads(request.body)
    if "event" in body:
        return body_field(request, "event", "type")
    if body.get("type") not in INTERACTION_TYPES:
        raise ValueError("body has no interaction type")
    return INTERACTION_TYPES[body["type"]]


def accepted(request: WebhookRequest) -> WebhookReply:
    """The reply once an event is queued: an empty 204 for a webhook event, or a deferred
    response for an interaction, which the agent then completes through Discord's API."""
    if "event" in json.loads(request.body):
        return WebhookReply(status=204)
    return WebhookReply(status=200, body='{"type": 5}', content_type="application/json")
