# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Local LLM gateway: every call goes through ``core.proxy_request``, where the metrics
hooks fire."""

__all__ = ["__version__"]

__version__ = "0.1.0"
