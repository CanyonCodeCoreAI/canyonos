# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""GitLab webhooks: the webhook's secret token, sent as is in X-Gitlab-Token."""

import hmac

from canyonos_core.endpoint.webhooks.providers import (
    WebhookReply,
    WebhookRequest,
    body_field,
    header_value,
)


def challenge(request: WebhookRequest, secret: str) -> WebhookReply | None:
    """GitLab has no setup challenge."""
    return None


def verify(request: WebhookRequest, secret: str) -> bool:
    """True when X-Gitlab-Token equals the secret."""
    return hmac.compare_digest(
        secret.encode(), request.headers.get("x-gitlab-token", "").encode()
    )


def event_id(request: WebhookRequest) -> str:
    """Return Idempotency-Key, which GitLab keeps the same across retries."""
    return header_value(request, "idempotency-key")


def event_type(request: WebhookRequest) -> str:
    """Return the body's `object_kind`, e.g. `merge_request`."""
    return body_field(request, "object_kind")
