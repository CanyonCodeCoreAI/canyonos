# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Slack Events API: `v0=<signature>` in X-Slack-Signature, and the url_verification challenge."""

import hashlib
import hmac
import json

from canyonos_core.endpoint.webhooks.providers import (
    WebhookReply,
    WebhookRequest,
    body_field,
    is_timestamp_fresh,
)


def challenge(request: WebhookRequest, secret: str) -> WebhookReply | None:
    """Return the challenge value for a url_verification request, else None."""
    body = json.loads(request.body)
    if body.get("type") != "url_verification":
        return None
    return WebhookReply(status=200, body=body["challenge"])


def verify(request: WebhookRequest, secret: str) -> bool:
    """True when X-Slack-Signature is the HMAC-SHA256 of `v0:<timestamp>:<body>` and it is under 5 minutes old."""
    timestamp = request.headers.get("x-slack-request-timestamp", "")
    basestring = b"v0:" + timestamp.encode() + b":" + request.body
    expected = "v0=" + hmac.new(secret.encode(), basestring, hashlib.sha256).hexdigest()
    return is_timestamp_fresh(timestamp) and hmac.compare_digest(
        expected.encode(), request.headers.get("x-slack-signature", "").encode()
    )


def event_id(request: WebhookRequest) -> str:
    """Return the body's `event_id`."""
    return body_field(request, "event_id")


def event_type(request: WebhookRequest) -> str:
    """Return the inner event's type, e.g. `app_mention`."""
    return body_field(request, "event", "type")
