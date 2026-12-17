# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Bedrock call paths ("model/<modelId>/<op>"), for the Bedrock provider and for the
Local Controller, which reads a call's model before it reaches the gateway."""

from __future__ import annotations


def model_and_op(subpath: str):
    """The (model_id, op) a Bedrock subpath names; (None, None) if it names none."""
    if not subpath.startswith("model/"):
        return None, None
    # The model id may itself contain "/" (inference-profile ARNs), so peel the op off the right.
    model_id, sep, op = subpath[len("model/") :].rpartition("/")
    return (model_id, op) if sep else (None, None)
