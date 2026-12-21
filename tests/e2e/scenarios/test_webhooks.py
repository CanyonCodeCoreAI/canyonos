# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A deployed workflow's webhooks on the CanyonOS API, one per provider, called without
the API key and
signed as each provider signs: a signed sample of each is queued and its method gets
the parsed event, a forged one is refused; on GitHub a wanted event is queued once and an
unwanted one dropped, Stripe and Square refuse a stale event, an oversized body is refused, and Slack's and Discord's setup
challenges are answered. The cases are steps on one deploy."""

import base64
import hashlib
import hmac
import json
import time
from collections.abc import Callable
from datetime import UTC, datetime
from dataclasses import dataclass, field

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ..conftest import DEPLOY_TIMEOUT
from ..harness import (
    Endpoint,
    api_url,
    canyonos,
    controller_headers,
    deployed_endpoint,
    finished,
    http,
    stage,
    stop_workflow_group,
    workflow_dir,
    workflow_group_id,
)
from ..workflows import load_workflow

pytestmark = pytest.mark.steps

STANDARD_SECRET = "whsec_" + base64.b64encode(b"e2e-standard-webhook-key").decode()
FORGED_STANDARD_SECRET = "whsec_" + base64.b64encode(b"forged-standard-key").decode()
DISCORD_KEY = Ed25519PrivateKey.generate()
# Each provider's webhook secret, put in the workflow's .env as <PROVIDER>_WEBHOOK_SECRET.
SECRETS = {
    **{
        provider: f"e2e-{provider}-secret"
        for provider in (
            *("attio", "calendly", "elevenlabs", "firecrawl", "github", "gitlab"),
            *("linear", "shopify", "slack", "square", "tailscale", "vercel"),
        )
    },
    **dict.fromkeys(("clerk", "openai", "resend", "standard"), STANDARD_SECRET),
    "stripe": "whsec_e2e-stripe-secret",
    "discord": DISCORD_KEY.public_key().public_bytes_raw().hex(),
}
# Square signs the URL it was given, so the webhook sets it rather than use the endpoint's.
SQUARE_URL = "https://example.test/square"
STALE_SECONDS = 600
WORKFLOW = """\
import json


class Workflow:
    def on_event(self, event: dict):
        return event
"""
CONFIG = (
    """\
agents:
  - name: Workflow
    entrypoint: agents/workflow.py
    functions:
      - name: on_event
        arguments:
          - name: event
            type: dict
        returns:
          type: dict

endpoint:
  routes:
    - agent: Workflow
      method: on_event
  webhooks:
    github:
      events: [pull_request.labeled]
    square:
      method: Workflow.on_event
      secret: ${SQUARE_WEBHOOK_SECRET}
      url: SQUARE_URL
""".replace("SQUARE_URL", SQUARE_URL)
    + "".join(
        f"    {provider}:\n"
        for provider in sorted(SECRETS)
        if provider not in ("github", "square")
    )
)


@dataclass(frozen=True)
class WebhookDeploy:
    endpoint: Endpoint
    urls: dict[str, str]
    deploy_output: str


@pytest.fixture(scope="module")
def webhook_deploy(recorder, images, tmp_path_factory):
    """helloworld rewritten to one Workflow whose webhooks all call `on_event`, deployed
    with the session's API key."""
    directory = stage(
        recorder,
        load_workflow("helloworld"),
        tmp_path_factory.mktemp("webhooks"),
        {f"{name.upper()}_WEBHOOK_SECRET": secret for name, secret in SECRETS.items()},
    )
    folder = workflow_dir(directory)
    (folder / "agents" / "workflow.py").write_text(WORKFLOW)
    (folder / "config" / "workflow_config.yaml").write_text(CONFIG)
    try:
        deploy = canyonos(
            recorder, ["deploy", str(folder)], cwd=directory, timeout=DEPLOY_TIMEOUT
        )
        status = http(
            recorder,
            "GET",
            f"{api_url(recorder)}/v1/workflow-groups/{workflow_group_id(directory)}",
            headers=controller_headers(recorder, directory),
        ).json()
        yield WebhookDeploy(
            endpoint=deployed_endpoint(recorder, directory),
            urls={
                hook["provider"]: hook["url"] for hook in status["endpoint"]["webhooks"]
            },
            deploy_output=deploy.output,
        )
    finally:
        stop = stop_workflow_group(recorder, directory, clean=True)
        assert stop is None or stop.code == 0, stop.output[-2000:]


def _sign(secret: str, payload: bytes) -> str:
    return hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()


def _post(recorder, url: str, body: dict, headers: dict, *, sign=None):
    """POST `body` as JSON with `headers`, plus whatever `sign(payload)` adds."""
    payload = json.dumps(body).encode()
    signed = sign(payload) if sign else {}
    headers = {"Content-Type": "application/json", **headers, **signed}
    return http(recorder, "POST", url, data=payload, headers=headers, check=False)


def _github(secret=SECRETS["github"]):
    return lambda payload: {"X-Hub-Signature-256": f"sha256={_sign(secret, payload)}"}


def _timestamped(header: str, scheme: str, timestamp: int):
    """Sign as Stripe, Calendly, ElevenLabs and Tailscale do: `t=<t>,<scheme>=` the HMAC of `<t>.<body>`."""
    return lambda secret: (
        lambda payload: {
            header: f"t={timestamp},{scheme}="
            + _sign(secret, f"{timestamp}.".encode() + payload)
        }
    )


def _stripe(timestamp: int):
    return _timestamped("Stripe-Signature", "v1", timestamp)(SECRETS["stripe"])


def _slack(timestamp: int, secret=SECRETS["slack"]):
    return lambda payload: {
        "X-Slack-Request-Timestamp": str(timestamp),
        "X-Slack-Signature": "v0="
        + _sign(secret, f"v0:{timestamp}:".encode() + payload),
    }


def _hex_hmac(header: str, prefix: str = ""):
    return lambda secret: lambda payload: {header: prefix + _sign(secret, payload)}


def _base64_hmac(header: str, url: str = ""):
    return lambda secret: (
        lambda payload: {
            header: base64.b64encode(
                hmac.new(
                    secret.encode(), url.encode() + payload, hashlib.sha256
                ).digest()
            ).decode()
        }
    )


def _standard(prefix: str, timestamp: int, message_id: str):
    """Sign as Standard Webhooks does, with `webhook-*` headers or Svix's `svix-*`."""

    def sign(secret: str):
        key = base64.b64decode(secret.removeprefix("whsec_"))
        return lambda payload: {
            f"{prefix}-id": message_id,
            f"{prefix}-timestamp": str(timestamp),
            f"{prefix}-signature": "v1,"
            + base64.b64encode(
                hmac.new(
                    key, f"{message_id}.{timestamp}.".encode() + payload, hashlib.sha256
                ).digest()
            ).decode(),
        }

    return sign


def _discord(timestamp: int, key=DISCORD_KEY):
    return lambda payload: {
        "X-Signature-Timestamp": str(timestamp),
        "X-Signature-Ed25519": key.sign(str(timestamp).encode() + payload).hex(),
    }


@dataclass(frozen=True)
class Sample:
    """One provider's delivery: its body, unsigned headers, and `sign(secret)`, which
    returns what `_post` takes as `sign`."""

    body: dict | list
    sign: Callable
    headers: dict = field(default_factory=dict)
    forged: str = "wrong-secret"


def _samples(now: int) -> dict[str, Sample]:
    """A realistic delivery per provider but Discord, carrying the id and type fields
    it reads."""
    standard = {"forged": FORGED_STANDARD_SECRET}
    return {
        "attio": Sample(
            {
                "webhook_id": "wh_1",
                "events": [
                    {"event_type": "record.created", "id": {"record_id": "rec_1"}}
                ],
            },
            _hex_hmac("Attio-Signature"),
            {"Idempotency-Key": "attio-1"},
        ),
        "calendly": Sample(
            {"event": "invitee.created", "payload": {"email": "ada@example.com"}},
            _timestamped("Calendly-Webhook-Signature", "v1", now),
        ),
        "clerk": Sample(
            {"type": "user.created", "object": "event", "data": {"id": "user_1"}},
            _standard("svix", now, "msg_clerk_1"),
            **standard,
        ),
        "elevenlabs": Sample(
            {"type": "post_call_transcription", "data": {"conversation_id": "conv_1"}},
            _timestamped("ElevenLabs-Signature", "v0", now),
        ),
        "firecrawl": Sample(
            {
                "success": True,
                "type": "crawl.page",
                "id": "job_1",
                "webhookId": "wh_firecrawl_1",
                "data": [{"markdown": "# Hello"}],
            },
            _hex_hmac("X-Firecrawl-Signature", "sha256="),
        ),
        "github": Sample(
            {"action": "labeled", "number": 9, "label": {"name": "review"}},
            _github,
            {"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "delivery-9"},
        ),
        "gitlab": Sample(
            {"object_kind": "merge_request", "object_attributes": {"iid": 1}},
            lambda secret: lambda payload: {"X-Gitlab-Token": secret},
            {"X-Gitlab-Event": "Merge Request Hook", "Idempotency-Key": "gitlab-1"},
        ),
        "linear": Sample(
            {
                "action": "create",
                "type": "Issue",
                "data": {"id": "issue_1"},
                "webhookTimestamp": now * 1000,
            },
            _hex_hmac("Linear-Signature"),
            {"Linear-Delivery": "linear-1", "Linear-Event": "Issue"},
        ),
        "openai": Sample(
            {"id": "evt_1", "type": "response.completed", "data": {"id": "resp_1"}},
            _standard("webhook", now, "evt_1"),
            **standard,
        ),
        "resend": Sample(
            {"type": "email.sent", "data": {"email_id": "email_1"}},
            _standard("svix", now, "msg_resend_1"),
            **standard,
        ),
        "shopify": Sample(
            {"id": 820982911946154508, "total_price": "10.00"},
            _base64_hmac("X-Shopify-Hmac-Sha256"),
            {"X-Shopify-Topic": "orders/create", "X-Shopify-Webhook-Id": "shopify-1"},
        ),
        "slack": Sample(
            {
                "type": "event_callback",
                "event_id": "Ev1",
                "event": {"type": "app_mention", "text": "hi"},
            },
            lambda secret: _slack(now, secret),
        ),
        "square": Sample(
            {
                "merchant_id": "M1",
                "type": "payment.updated",
                "event_id": "square-1",
                "created_at": datetime.fromtimestamp(now, UTC).isoformat(),
                "data": {"type": "payment", "id": "pay_1"},
            },
            _base64_hmac("X-Square-HmacSha256-Signature", SQUARE_URL),
        ),
        "standard": Sample(
            {"type": "invoice.paid", "data": {"id": "inv_1"}},
            _standard("webhook", now, "msg_standard_1"),
            **standard,
        ),
        "stripe": Sample(
            {"id": "evt_9", "type": "invoice.paid", "data": {"object": {"id": "in_1"}}},
            _timestamped("Stripe-Signature", "v1", now),
        ),
        "tailscale": Sample(
            [
                {
                    "type": "nodeCreated",
                    "tailnet": "example.com",
                    "data": {"nodeID": "n1"},
                }
            ],
            _timestamped("Tailscale-Webhook-Signature", "v1", now),
        ),
        "vercel": Sample(
            {
                "id": "evt_vercel_1",
                "type": "deployment.succeeded",
                "createdAt": now * 1000,
                "payload": {},
            },
            lambda secret: (
                lambda payload: {
                    "x-vercel-signature": hmac.new(
                        secret.encode(), payload, hashlib.sha1
                    ).hexdigest()
                }
            ),
        ),
    }


def _queued_result(recorder, webhook_deploy, call) -> dict:
    assert call.code == 202, call.output
    request_id = call.json()["request_id"]
    status = finished(recorder, webhook_deploy.endpoint, request_id, timeout=120)
    assert status["status"] == "done", status
    return status["result"]


def test_deploy_lists_the_webhook_urls(webhook_deploy):
    assert set(webhook_deploy.urls) == set(SECRETS), webhook_deploy
    endpoint = webhook_deploy.endpoint
    for provider, url in webhook_deploy.urls.items():
        assert url == f"{endpoint.workflow_url}/webhooks/{provider}", url
        assert f"{provider} webhook" in webhook_deploy.deploy_output
        assert url in webhook_deploy.deploy_output, webhook_deploy.deploy_output


def test_github_queues_a_wanted_event_once_without_the_api_key(
    recorder, webhook_deploy
):
    url = webhook_deploy.urls["github"]
    labeled = {"action": "labeled", "number": 7}
    headers = {"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "delivery-1"}
    first = _post(recorder, url, labeled, headers, sign=_github())
    result = _queued_result(recorder, webhook_deploy, first)
    assert result == {
        "provider": "github",
        "type": "pull_request.labeled",
        "id": "delivery-1",
        "data": labeled,
    }

    # The deploy is keyed: the same request's status without the key is refused.
    status_url = f"{webhook_deploy.endpoint.url}/status/{first.json()['request_id']}"
    unkeyed = http(recorder, "GET", status_url, check=False)
    assert unkeyed.code == 401, unkeyed.output

    again = _post(recorder, url, labeled, headers, sign=_github())
    assert again.code == 200, again.output
    assert again.json() == {"status": "already received"}, again.output

    opened = {"action": "opened", "number": 7}
    headers = {"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "delivery-2"}
    ignored = _post(recorder, url, opened, headers, sign=_github())
    assert ignored.code == 200, ignored.output
    assert ignored.json() == {
        "status": "ignored",
        "event": "pull_request.opened",
    }, ignored.output


def test_github_refuses_a_bad_signature_and_an_unreadable_event(
    recorder, webhook_deploy
):
    url = webhook_deploy.urls["github"]
    labeled = {"action": "labeled", "number": 8}
    headers = {"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "delivery-3"}
    forged = _post(recorder, url, labeled, headers, sign=_github("wrong-secret"))
    assert forged.code == 401, forged.output

    undelivered = _post(
        recorder, url, labeled, {"X-GitHub-Event": "pull_request"}, sign=_github()
    )
    assert undelivered.code == 400, undelivered.output
    assert undelivered.json()["error"] == "webhooks.unreadable_event", (
        undelivered.output
    )
    assert "x-github-delivery" in undelivered.json()["message"], undelivered.output


def test_stripe_queues_a_fresh_event_and_refuses_a_stale_one(recorder, webhook_deploy):
    url = webhook_deploy.urls["stripe"]
    paid = {"id": "evt_1", "type": "payment_intent.succeeded"}
    fresh = _post(recorder, url, paid, {}, sign=_stripe(int(time.time())))
    result = _queued_result(recorder, webhook_deploy, fresh)
    assert result["data"] == paid, result
    assert result["type"] == paid["type"], result

    stale = _post(
        recorder,
        url,
        {"id": "evt_2", "type": "payment_intent.succeeded"},
        {},
        sign=_stripe(int(time.time()) - STALE_SECONDS),
    )
    assert stale.code == 401, stale.output


def test_an_oversized_body_and_an_old_square_event_are_refused(
    recorder, webhook_deploy
):
    oversized = http(
        recorder,
        "POST",
        webhook_deploy.urls["github"],
        data=b"x" * (25 * 1024 * 1024 + 1),
        headers={"Content-Type": "application/json"},
        check=False,
    )
    assert oversized.code == 413, oversized.output

    old = {
        "type": "payment.updated",
        "event_id": "square-old",
        "created_at": "2020-01-01T00:00:00+00:00",
    }
    sign = _base64_hmac("X-Square-HmacSha256-Signature", SQUARE_URL)(SECRETS["square"])
    stale = _post(recorder, webhook_deploy.urls["square"], old, {}, sign=sign)
    assert stale.code == 401, stale.output


def test_slack_answers_its_url_verification(recorder, webhook_deploy):
    challenge = {
        "token": "unused",
        "challenge": "e2e-challenge",
        "type": "url_verification",
    }
    reply = _post(
        recorder,
        webhook_deploy.urls["slack"],
        challenge,
        {},
        sign=_slack(int(time.time())),
    )
    assert reply.code == 200, reply.output
    assert reply.output == "e2e-challenge", reply.output


@pytest.mark.parametrize("provider", sorted(set(SECRETS) - {"discord"}))
def test_each_provider_queues_a_signed_event_and_refuses_a_forged_one(
    recorder, webhook_deploy, provider
):
    sample = _samples(int(time.time()))[provider]
    url = webhook_deploy.urls[provider]
    signed = _post(
        recorder, url, sample.body, sample.headers, sign=sample.sign(SECRETS[provider])
    )
    result = _queued_result(recorder, webhook_deploy, signed)
    assert result["data"] == sample.body, result

    forged = _post(
        recorder, url, sample.body, sample.headers, sign=sample.sign(sample.forged)
    )
    assert forged.code == 401, forged.output


def test_discord_answers_its_pings_and_defers_a_queued_interaction(
    recorder, webhook_deploy
):
    url = webhook_deploy.urls["discord"]
    sign = _discord(int(time.time()))
    ping = _post(recorder, url, {"type": 1}, {}, sign=sign)
    assert ping.code == 200, ping.output
    assert ping.headers["content-type"] == "application/json", ping
    assert ping.json() == {"type": 1}, ping.output

    event_ping = _post(recorder, url, {"type": 0}, {}, sign=sign)
    assert event_ping.code == 204, event_ping.output

    command = {"id": "1001", "type": 2, "application_id": "2", "data": {"name": "hi"}}
    deferred = _post(recorder, url, command, {}, sign=sign)
    assert deferred.code == 200, deferred.output
    assert deferred.json() == {"type": 5}, deferred.output

    again = _post(recorder, url, command, {}, sign=sign)
    assert again.json() == {"status": "already received"}, again.output

    forged_key = Ed25519PrivateKey.generate()
    forged = _post(
        recorder, url, command, {}, sign=_discord(int(time.time()), forged_key)
    )
    assert forged.code == 401, forged.output

    authorized = {
        "version": 1,
        "application_id": "2",
        "type": 1,
        "event": {"type": "APPLICATION_AUTHORIZED", "data": {"user": {"id": "3"}}},
    }
    event = _post(recorder, url, authorized, {}, sign=sign)
    assert event.code == 204, event.output
    assert event.output == "", event.output
