# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Bedrock adapter.

TLDR: User code calls boto3 which requires certain format, but sends requests to llm-gateway, which has its own boto3 that makes/recieves requests. But being a middleman, we need to decrypt the messages to get contents, and then re-encrypt so the users boto3 call receives the correct format.

Rather than re-sign the caller's SigV4 request (fiddly once model IDs contain
``:`` and ``/``), we re-issue the call through the gateway's own boto3 client,
which handles signing and URL-encoding correctly by construction.

``converse-stream`` and ``invoke-with-response-stream`` are both supported:
boto3 already decodes the upstream AWS event-stream response into plain
dicts for either, so we re-encode those back into the same
``application/vnd.amazon.eventstream`` wire format so the caller's own boto3
client (pointed at us via ``AWS_ENDPOINT_URL_BEDROCK_RUNTIME``) can decode it
exactly as if it had hit Bedrock directly.
"""

from __future__ import annotations

import base64
import json
import struct
import threading
import zlib

from botocore.exceptions import ClientError

from canyonos_core.llm_gateway import bedrock_paths
from canyonos_core.llm_gateway.hooks import TokenUsage
from canyonos_core.llm_gateway.providers.base import (
    GatewayResponse,
    Provider,
    anthropic_usage,
    usage_of,
)

_SUPPORTED_OPS = {
    "invoke",
    "invoke-with-response-stream",
    "converse",
    "converse-stream",
}

# Header value type ID for "string" from the AWS event-stream binary format spec (the only type Bedrock's headers use).
_HEADER_TYPE_STRING = 7


def _encode_event_headers(headers: dict) -> bytes:
    """Pack event-stream headers: [1B name len][name][1B type][2B value
    len][value], repeated. Mirrors what botocore.eventstream decodes."""
    buf = bytearray()
    for name, value in headers.items():
        name_bytes = name.encode("utf-8")
        value_bytes = value.encode("utf-8")
        buf.append(len(name_bytes))
        buf.extend(name_bytes)
        buf.append(_HEADER_TYPE_STRING)
        buf.extend(struct.pack(">H", len(value_bytes)))
        buf.extend(value_bytes)
    return bytes(buf)


def _encode_event(headers: dict, payload: bytes) -> bytes:
    """Encode one AWS event-stream frame (botocore only decodes this format, never encodes it)."""
    header_bytes = _encode_event_headers(headers)
    total_length = 8 + 4 + len(header_bytes) + len(payload) + 4
    prelude = struct.pack(">II", total_length, len(header_bytes))
    prelude_crc = struct.pack(">I", zlib.crc32(prelude) & 0xFFFFFFFF)
    message = prelude + prelude_crc + header_bytes + payload
    message_crc = struct.pack(">I", zlib.crc32(message) & 0xFFFFFFFF)
    return message + message_crc


def _jsonify_blobs(body: dict) -> dict:
    """Base64-encode any raw ``bytes`` values (e.g. InvokeModelWithResponseStream's chunk payload) so the body is JSON-serializable, matching how AWS's blob type is represented on the wire."""
    return {
        k: base64.b64encode(v).decode("ascii")
        if isinstance(v, (bytes, bytearray))
        else v
        for k, v in body.items()
    }


def _event_frame(event_type: str, body: dict) -> bytes:
    """Encode a normal Bedrock stream event (e.g. messageStart, contentBlockDelta, chunk) as a frame."""
    headers = {
        ":event-type": event_type,
        ":content-type": "application/json",
        ":message-type": "event",
    }
    return _encode_event(headers, json.dumps(_jsonify_blobs(body)).encode("utf-8"))


def _exception_frame(error_code: str, message: str) -> bytes:
    """Encode a mid-stream error frame using the generic error-code/error-message headers (botocore falls back to these unless the code exactly matches one of the operation's named exception shapes, e.g. "validationException")."""
    headers = {
        ":error-code": error_code,
        ":error-message": message,
        ":content-type": "application/json",
        ":message-type": "exception",
    }
    return _encode_event(headers, json.dumps({"message": message}).encode("utf-8"))


class BedrockProvider(Provider):
    """Forwards `/bedrock/...` requests to AWS Bedrock by re-sending them via boto3."""

    name = "bedrock"

    def __init__(self, cfg):
        super().__init__(cfg)
        self._client = None
        self._client_lock = threading.Lock()

    def _bedrock(self):
        """The gateway's Bedrock client, made on the first Bedrock call."""
        with self._client_lock:
            if self._client is None:
                # Imported here so a gateway that never calls Bedrock doesn't hold it in memory.
                import boto3

                # Explicitly set endpoint_url to bypass AWS_ENDPOINT_URL_BEDROCK_RUNTIME
                # environment variable that points to this gateway (would create infinite loop)
                self._client = boto3.client(
                    "bedrock-runtime",
                    region_name=self.cfg.bedrock_region,
                    endpoint_url=self.cfg.bedrock_upstream_url,
                )
            return self._client

    def forward(self, req, subpath, body, added_headers):
        """Run the Bedrock operation named in the path and return its response. The
        gateway's boto3 client sends no `added_headers`: they are only ever for the
        CanyonOS model passthrough, never Bedrock."""
        model_id, op = self._parse(subpath)

        try:
            if op == "invoke":
                resp = self._bedrock().invoke_model(
                    modelId=model_id,
                    body=body,
                    contentType=req.headers.get("Content-Type", "application/json"),
                    accept=req.headers.get("Accept", "application/json"),
                )
                # For invoke, return raw response body
                payload = resp["body"].read()
                status = resp.get("ResponseMetadata", {}).get("HTTPStatusCode", 200)
                headers = [
                    ("Content-Type", resp.get("contentType", "application/json"))
                ]
                return GatewayResponse(status=status, headers=headers, content=payload)

            elif op == "converse":
                params = json.loads(body)
                params["modelId"] = model_id
                resp = self._bedrock().converse(**params)

                # Return response as JSON
                response_data = {
                    "output": resp.get("output", {}),
                    "stopReason": resp.get("stopReason"),
                    "usage": resp.get("usage", {}),
                }
                # Include optional fields if present
                for field in ["metrics", "trace", "additionalModelResponseFields"]:
                    if field in resp:
                        response_data[field] = resp[field]

                payload = json.dumps(response_data).encode("utf-8")
                status = resp.get("ResponseMetadata", {}).get("HTTPStatusCode", 200)
                return GatewayResponse(
                    status=status,
                    headers=[("Content-Type", "application/json")],
                    content=payload,
                )

            elif op == "converse-stream":
                params = json.loads(body)
                params["modelId"] = model_id
                resp = self._bedrock().converse_stream(**params)

                pr = GatewayResponse(
                    status=resp.get("ResponseMetadata", {}).get("HTTPStatusCode", 200),
                    headers=[("Content-Type", "application/vnd.amazon.eventstream")],
                )
                pr.stream = self._encode_event_stream(resp["stream"], pr)
                return pr

            elif op == "invoke-with-response-stream":
                resp = self._bedrock().invoke_model_with_response_stream(
                    modelId=model_id,
                    body=body,
                    contentType=req.headers.get("Content-Type", "application/json"),
                    accept=req.headers.get("Accept", "application/json"),
                )

                pr = GatewayResponse(
                    status=resp.get("ResponseMetadata", {}).get("HTTPStatusCode", 200),
                    headers=[("Content-Type", "application/vnd.amazon.eventstream")],
                )
                pr.stream = self._encode_event_stream(resp["body"], pr)
                return pr
            else:
                raise NotImplementedError(
                    f"bedrock op '{op}' not supported (only invoke, converse, converse-stream, and invoke-with-response-stream)"
                )

        except ClientError as exc:
            return self._error_response(exc)
        except (json.JSONDecodeError, KeyError) as exc:
            return GatewayResponse(
                status=400,
                headers=[("Content-Type", "application/json")],
                content=json.dumps({"message": f"Invalid request: {exc}"}).encode(),
            )

    @staticmethod
    def _encode_event_stream(events, pr: GatewayResponse):
        """Re-frame boto3's already-decoded events (ConverseStream's
        ``{"messageStart": {...}}``, ..., ``{"metadata": {"usage": {...}}}``,
        or InvokeModelWithResponseStream's ``{"chunk": {"bytes": ...}}``) back
        into the AWS event-stream wire format the caller's own boto3 client
        expects. Shared by both streaming ops since neither's framing depends
        on which operation produced the events.

        Also captures usage off a trailing ConverseStream "metadata" event
        onto ``pr`` (a no-op for InvokeModelWithResponseStream, which has no
        such event) and turns any mid-stream failure into a single exception
        frame instead of dropping the connection.
        """
        try:
            for event in events:
                event_type, event_body = next(iter(event.items()))
                if event_type == "metadata":
                    pr.stream_usage = event_body.get("usage")
                yield _event_frame(event_type, event_body)
        except ClientError as exc:
            pr.stream_error = True
            err = exc.response.get("Error", {})
            yield _exception_frame(
                err.get("Code", "InternalServerException"),
                err.get("Message", str(exc)),
            )
        except Exception as exc:  # noqa: BLE001 - surface any mid-stream failure as an exception frame instead of truncating silently
            pr.stream_error = True
            yield _exception_frame(type(exc).__name__, str(exc))

    def set_system(self, params, subpath, text):
        """Converse takes `system`; an invoke body takes it wherever that model family expects."""
        model_id, op = self._parse(subpath)
        if op in ("converse", "converse-stream") or "amazon.nova" in model_id:
            params["system"] = [{"text": text}]
        elif "anthropic." in model_id:
            params["system"] = text
        elif "cohere.command-r" in model_id:
            params["preamble"] = text
        elif "messages" in params:
            rest = [m for m in params["messages"] if m.get("role") != "system"]
            params["messages"] = [{"role": "system", "content": text}, *rest]
        elif "prompt" in params:
            params["prompt"] = f"{text}\n\n{params['prompt']}"
        elif "inputText" in params:
            params["inputText"] = f"{text}\n\n{params['inputText']}"
        else:
            return False
        return True

    def usage(self, subpath, resp):
        """Converse's usage schema, or Anthropic's for invoke on an anthropic.* model,
        whose body Bedrock returns unchanged; other invoke models' are unknown so far."""
        model_id, op = bedrock_paths.model_and_op(subpath)
        if (
            resp.stream is None
            and op == "invoke"
            and (model_id or "").startswith("anthropic.")
        ):
            return usage_of(resp, anthropic_usage)
        return usage_of(resp, _converse_usage)

    def model_from_path(self, subpath):
        return bedrock_paths.model_and_op(subpath)[0]

    def switch_model(self, subpath, body, model):
        """Bedrock names the model in the call's path, not its body."""
        try:
            _, op = self._parse(subpath)
        except ValueError:
            return subpath, body
        return f"model/{model}/{op}", body

    @staticmethod
    def _parse(subpath):
        model_id, op = bedrock_paths.model_and_op(subpath)
        if op not in _SUPPORTED_OPS:
            raise ValueError(
                f"the CanyonOS LLM gateway does not support the Bedrock call /{subpath}; "
                f"it supports only {', '.join(sorted(_SUPPORTED_OPS))}"
            )
        return model_id, op

    @staticmethod
    def _error_response(exc: ClientError) -> GatewayResponse:
        # boto3 raises on 4xx/5xx; reconstruct a JSON error body carrying the
        # real status + message. (Byte-for-byte error passthrough is a property
        # only the HTTP providers have; this is the cost of re-issuing via boto3.)
        """Turn a boto3 error into a JSON error with Bedrock's status and message."""
        meta = exc.response.get("ResponseMetadata", {})
        err = exc.response.get("Error", {})
        status = meta.get("HTTPStatusCode", 500)
        body = json.dumps(
            {"message": err.get("Message", str(exc)), "code": err.get("Code")}
        ).encode("utf-8")
        return GatewayResponse(
            status=status,
            headers=[("Content-Type", "application/json")],
            content=body,
        )


def _converse_usage(usage: dict | None) -> TokenUsage | None:
    """Bedrock Converse's usage schema (camelCase), used for both converse and converse-stream."""
    if not usage:
        return None
    cache_read = usage.get("cacheReadInputTokens", 0)
    cache_write = usage.get("cacheWriteInputTokens", 0)
    return TokenUsage(
        input_tokens=usage.get("inputTokens", 0) + cache_read + cache_write,
        output_tokens=usage.get("outputTokens", 0),
        total_tokens=usage.get("totalTokens", 0),
        input_cache_tokens=cache_read,
        input_cache_write_tokens=cache_write,
    )
