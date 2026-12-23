# Price Agent
#
# First stage of the portfolio-analysis pipeline. Returns daily closing-price
# history for a single ticker.
#
# The E2E check's copy: it reads the Yahoo Finance prices saved under
# tests/e2e/recordings/ from the check's replay stand-in, at PRICE_HISTORY_URL.
#
# Resource profile: network/IO-bound, cheap CPU. Independent per ticker, so the
# scheduler fans these out across replicas.
import json
import os
import urllib.error
import urllib.parse
import urllib.request

REPLAY_TIMEOUT = 120


class PriceAgent(object):
    def __init__(self):
        self.tools = [self.get_history]

    def get_history(self, ticker: str, lookback_days: int = 365) -> dict:
        """Return the saved daily closing prices for a ticker over the lookback window."""
        url = os.environ.get("PRICE_HISTORY_URL")
        if not url:
            raise RuntimeError(
                "PRICE_HISTORY_URL is not set: the E2E check's stage() sets it to "
                "its replay stand-in"
            )
        query = urllib.parse.urlencode(
            {"ticker": ticker, "lookback_days": lookback_days}
        )
        try:
            with urllib.request.urlopen(
                f"{url}?{query}", timeout=REPLAY_TIMEOUT
            ) as reply:
                return json.load(reply)
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"PriceAgent: {error.read().decode()}") from None
