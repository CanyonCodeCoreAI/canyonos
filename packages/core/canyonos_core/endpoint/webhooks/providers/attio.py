# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Attio webhooks: a hex HMAC-SHA256 of the body in Attio-Signature."""

import json

from canyonos_core.endpoint.webhooks.providers import (
    WebhookReply,
    WebhookRequest,
    header_value,
    verify_body_hmac,
)


def challenge(request: WebhookRequest, secret: str) -> WebhookReply | None:
    """Attio has no setup challenge."""
    return None


def verify(request: WebhookRequest, secret: str) -> bool:
    """True when Attio-Signature is the body's HMAC-SHA256 under the secret."""
    return verify_body_hmac(request, secret, "attio-signature")


def event_id(request: WebhookRequest) -> str:
    """Return Idempotency-Key, which Attio keeps the same across retries."""
    return header_value(request, "idempotency-key")


def event_type(request: WebhookRequest) -> str:
    """Return the first event's `event_type`, e.g. `record.created`; Attio sends one event per delivery."""
    return json.loads(request.body)["events"][0]["event_type"]
