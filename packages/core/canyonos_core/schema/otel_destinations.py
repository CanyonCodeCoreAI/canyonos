# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The `otel.destinations` contract: the rules the manifest schema checks a deploy
with, and the form the OpenTelemetry Collector's config is written from."""

import math

SUPPORTED_PROTOCOLS = ("grpc", "http", "http/protobuf")
DESTINATION_KEYS = frozenset(
    {"name", "protocol", "endpoint", "headers", "insecure", "timeout"}
)
# The local CanyonOS API by its container name, on the network each workflow shares
# with it, so its host port never matters here.
LOCAL_API_ENDPOINT = "http://canyonos-api:8080"
# Its name before 0.2.5, which configs and running Global Controllers may still use;
# matched too until v0.2.6.
LEGACY_LOCAL_API_ENDPOINT = "http://canyonos-dashboard-api:8080"
# Docker Desktop's name for the machine Docker runs on, which a config written for Docker
# may name; it means nothing inside a cluster.
DOCKER_HOST = "host.docker.internal"


def is_local_api_endpoint(endpoint):
    """Whether `endpoint` is the local CanyonOS API, by its name now or before 0.2.5."""
    return endpoint.startswith((LOCAL_API_ENDPOINT, LEGACY_LOCAL_API_ENDPOINT))


def _normalize_protocol(protocol):
    """Protocols are matched in any casing."""
    return protocol.lower() if isinstance(protocol, str) else protocol


def _non_empty_string(value):
    return isinstance(value, str) and bool(value.strip())


def destinations_problem(destinations):
    """Why the destinations value as a whole is unusable, or None."""
    if not isinstance(destinations, list) or not destinations:
        return "must be a non-empty list"
    return None


def destination_problems(destination):
    """Yield `(key, message)` for every rule one destination mapping breaks."""
    if not _non_empty_string(destination.get("name")):
        yield "name", "name must be a non-empty string"

    protocol = destination.get("protocol")
    if _normalize_protocol(protocol) not in SUPPORTED_PROTOCOLS:
        yield (
            "protocol",
            f"protocol must be one of {list(SUPPORTED_PROTOCOLS)}; got {protocol!r}",
        )

    if not _non_empty_string(destination.get("endpoint")):
        yield "endpoint", "endpoint must be a non-empty string"

    headers = destination.get("headers")
    if headers is not None:
        if not isinstance(headers, dict):
            yield "headers", "headers must be a mapping"
        elif any(
            not _non_empty_string(key) or not isinstance(value, str)
            for key, value in headers.items()
        ):
            yield "headers", "headers must map non-empty strings to strings"

    insecure = destination.get("insecure")
    if insecure is not None and not isinstance(insecure, bool):
        yield "insecure", "insecure must be a boolean"

    timeout = destination.get("timeout")
    if timeout is not None and _positive_number(timeout) is None:
        yield "timeout", "timeout must be a positive number"


def _positive_number(value):
    """`value` as a finite float above zero, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) and number > 0 else None


def normalize_destination(destination):
    """A destination that passed `destination_problems`, in the form the collector's config is written from."""
    headers = destination.get("headers")
    timeout = destination.get("timeout")
    return {
        "name": destination["name"].strip(),
        "protocol": _normalize_protocol(destination["protocol"]),
        "endpoint": destination["endpoint"].strip(),
        "headers": dict(headers) if headers is not None else None,
        "insecure": destination.get("insecure"),
        "timeout": float(timeout) if timeout is not None else None,
        # What an HTTP signal's name goes after, under the endpoint; the Global Controller
        # sets it to nothing for the CanyonOS API, which takes `<endpoint>/traces`.
        "signal_prefix": destination.get("signal_prefix", "v1/"),
    }


def duplicate_name_message(name):
    """Return the error message for an OTel destination name used twice."""
    return f"destination names must be unique; duplicate {name!r}"
