# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""ElevenLabs webhooks: `t=<timestamp>,v0=<signature>` in ElevenLabs-Signature."""

from canyonos_core.endpoint.webhooks.providers import (
    WebhookReply,
    WebhookRequest,
    body_digest,
    body_field,
    verify_timestamped_hmac,
)

# ElevenLabs' SDK accepts signatures up to 30 minutes old.
SIGNATURE_MAX_AGE_SECONDS = 30 * 60


def challenge(request: WebhookRequest, secret: str) -> WebhookReply | None:
    """ElevenLabs has no setup challenge."""
    return None


def verify(request: WebhookRequest, secret: str) -> bool:
    """True when the v0 signature is the HMAC-SHA256 of `<t>.<body>` and t is under 30 minutes old."""
    return verify_timestamped_hmac(
        request, secret, "elevenlabs-signature", "v0", SIGNATURE_MAX_AGE_SECONDS
    )


def event_id(request: WebhookRequest) -> str:
    """Return the body's SHA-256: ElevenLabs sends no delivery id and resends the same body."""
    return body_digest(request)


def event_type(request: WebhookRequest) -> str:
    """Return the body's `type`, e.g. `post_call_transcription`."""
    return body_field(request, "type")
