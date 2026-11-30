# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Webhooks from outside services: check one with its provider and queue its event as a
call to the webhook's agent method."""

import json

from flask import Response, jsonify

from canyonos_core.endpoint import webhook_path
from canyonos_core.endpoint.webhooks.providers import PROVIDERS, WebhookRequest

# How long a delivered event's id is remembered, so a resent copy is not queued again.
SEEN_SECONDS = 7 * 24 * 60 * 60
# GitHub's payload cap, the largest of any supported provider; a bigger body gets 413.
MAX_WEBHOOK_BODY_BYTES = 25 * 1024 * 1024


def answer_webhook(webhook, flask_request, redis_client, queue_call):
    """Answer one request to a webhook's path: 401 for a bad signature, a provider's setup
    challenge, 400 for an unreadable event, 200 for an unwanted or repeated event, or
    `queue_call(webhook, {"event": ...})` with the event's provider, type, id and parsed body."""
    flask_request.max_content_length = MAX_WEBHOOK_BODY_BYTES
    request = WebhookRequest(
        method=flask_request.method,
        query=flask_request.args.to_dict(),
        headers={name.lower(): value for name, value in flask_request.headers.items()},
        body=flask_request.get_data(),
        url=webhook.get("url") or flask_request.url,
    )
    # Werkzeug stops a chunked body at the cap without error; reading past it raises 413.
    flask_request.stream.read(1)
    provider = PROVIDERS[webhook["provider"]]
    if not provider.verify(request, webhook["secret"]):
        return jsonify({"error": "Invalid webhook signature"}), 401
    reply = provider.challenge(request, webhook["secret"])
    if reply is not None:
        return _flask_response(reply)
    try:
        event_id = provider.event_id(request)
        event_type = provider.event_type(request)
        data = json.loads(request.body)
    except ValueError as error:
        return jsonify({"error": f"Unreadable webhook event: {error}"}), 400
    if webhook.get("events") and event_type not in webhook["events"]:
        return jsonify({"status": "ignored", "event": event_type}), 200
    seen_key = f"webhook:seen:{webhook_path(webhook)}:{event_id}"
    if not redis_client.set(seen_key, 1, nx=True, ex=SEEN_SECONDS):
        return jsonify({"status": "already received"}), 200
    event = {
        "provider": webhook["provider"],
        "type": event_type,
        "id": event_id,
        "data": data,
    }
    reply, status = queue_call(webhook, {"event": event})
    if status != 202:
        # Forgotten, so the provider's retry of a refused event is queued.
        redis_client.delete(seen_key)
        return reply, status
    # A provider that needs a set reply to a queued event, such as Discord, defines accepted().
    accepted = getattr(provider, "accepted", None)
    if accepted is None:
        return reply, status
    return _flask_response(accepted(request))


def _flask_response(reply):
    """The Flask response for a provider's WebhookReply."""
    return Response(
        reply.body,
        status=reply.status,
        content_type=reply.content_type,
        headers=reply.headers,
    )
