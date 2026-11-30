# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""GitHub webhooks: an HMAC-SHA256 of the body in X-Hub-Signature-256."""

import json

from canyonos_core.endpoint.webhooks.providers import (
    WebhookReply,
    WebhookRequest,
    header_value,
    verify_body_hmac,
)


def challenge(request: WebhookRequest, secret: str) -> WebhookReply | None:
    """GitHub has no setup challenge."""
    return None


def verify(request: WebhookRequest, secret: str) -> bool:
    """True when X-Hub-Signature-256 is the body's HMAC-SHA256 under the secret."""
    return verify_body_hmac(request, secret, "x-hub-signature-256", "sha256=")


def event_id(request: WebhookRequest) -> str:
    """Return the delivery id from X-GitHub-Delivery."""
    return header_value(request, "x-github-delivery")


def event_type(request: WebhookRequest) -> str:
    """Return X-GitHub-Event, plus `.<action>` when the body has one (e.g. `pull_request.labeled`)."""
    event = header_value(request, "x-github-event")
    action = json.loads(request.body).get("action")
    return f"{event}.{action}" if action else event
