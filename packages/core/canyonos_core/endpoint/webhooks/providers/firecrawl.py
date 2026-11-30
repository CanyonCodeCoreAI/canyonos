# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Firecrawl webhooks: `sha256=<signature>` in X-Firecrawl-Signature."""

from canyonos_core.endpoint.webhooks.providers import (
    WebhookReply,
    WebhookRequest,
    body_field,
    verify_body_hmac,
)


def challenge(request: WebhookRequest, secret: str) -> WebhookReply | None:
    """Firecrawl has no setup challenge."""
    return None


def verify(request: WebhookRequest, secret: str) -> bool:
    """True when X-Firecrawl-Signature is the body's HMAC-SHA256 under the secret."""
    return verify_body_hmac(request, secret, "x-firecrawl-signature", "sha256=")


def event_id(request: WebhookRequest) -> str:
    """Return the body's `webhookId`; `id` is the job's, shared by all its events."""
    return body_field(request, "webhookId")


def event_type(request: WebhookRequest) -> str:
    """Return the body's `type`, e.g. `crawl.page`."""
    return body_field(request, "type")
