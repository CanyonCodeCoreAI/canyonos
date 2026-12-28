# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Entry point: ``python -m canyonos_core.llm_gateway``."""

from __future__ import annotations

import logging
import os

from canyonos_core.llm_gateway import proxy
from canyonos_core.llm_gateway.app import create_app
from canyonos_core.llm_gateway.config import Config


def main() -> None:
    """Start the LLM gateway: a local server that passes an agent's LLM calls on to the
    provider and records their token usage. The Local Controller starts one inside
    every replica."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # The gateway's own calls, such as to the provider, leave through the upstream proxy
    # when one is set; the Local Controller took away the variables naming its own proxy.
    # Set before create_app, as a boto3 client reads them when it is made.
    if proxy.UPSTREAM_PROXY:
        os.environ["HTTP_PROXY"] = os.environ["HTTPS_PROXY"] = proxy.UPSTREAM_PROXY
    cfg = Config.from_env()
    app = create_app(cfg)
    proxy.start()
    logging.getLogger("llm_gateway").info(
        "llm_gateway on http://%s:%d  (bedrock=%s [%s])",
        cfg.host,
        cfg.port,
        cfg.bedrock_upstream_url,
        cfg.bedrock_region,
    )
    app.run(host=cfg.host, port=cfg.port, threaded=True)


if __name__ == "__main__":
    main()
