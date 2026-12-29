# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A stand-in for the outside APIs E2E workflows call that have no fake of their own:
OpenAI, whose calls every staged workflow's LLM gateway sends here through
LLM_UPSTREAM_OVERRIDES, and Yahoo Finance, whose prices portfolio's PriceAgent reads
here at PRICE_HISTORY_URL. It answers each request with the response saved for it under
`recordings/`, so a run never reaches either API, costs nothing, and checks the same
numbers every time: the same request always gets the same saved response. A request
with no saved response fails with a message that says to re-record; nothing falls back
to the live API or to made-up data.

With E2E_RECORD=1 in the environment it records instead: it sends each request to the
real API, saves a successful response, and answers with it. An OpenAI call goes with
the OPENAI_API_KEY of the run's environment, not the placeholder key the workflow
holds; prices are fetched with yfinance, which the run then needs
(`uv run --with yfinance`). Every answer carries REPLAY_HEADER, naming the mode.

    POST /openai/<path>                                 an OpenAI call, saved by method, path and body
    GET  /yahoo-finance/history?ticker=&lookback_days=  a ticker's daily closes, as yfinance gave them
"""

from __future__ import annotations

import functools
import hashlib
import json
import math
import os
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import requests

RECORDINGS = Path(__file__).parent / "recordings"
OPENAI_RECORDINGS = RECORDINGS / "openai"
PRICE_RECORDINGS = RECORDINGS / "yahoo-finance"
RECORD_ENV = "E2E_RECORD"
REPLAY_HEADER = "X-E2E-Replay"
OPENAI_URL = "https://api.openai.com"
# The headers of the workflow's OpenAI call that a recorded call keeps; its key is the run's.
OPENAI_HEADERS = ("Content-Type", "Accept", "OpenAI-Beta")
OPENAI_TIMEOUT = 600
TICKER = re.compile(r"[A-Z0-9.^=-]{1,20}")
RE_RECORD = "re-record with E2E_RECORD=1, as tests/e2e/README.md says"


class NotRecorded(Exception):
    """A request has no saved response, or cannot be recorded; the message says why."""


def recording() -> bool:
    """Whether this run records responses from the real APIs instead of replaying them."""
    return os.environ.get(RECORD_ENV) == "1"


def _save(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")


def openai_recording(method: str, path: str, body: bytes) -> Path:
    """Where an OpenAI call's response is saved: named by a hash of its method, path and
    body, the body's JSON with sorted keys, so the same call always finds it."""
    try:
        canonical = json.dumps(
            json.loads(body), sort_keys=True, separators=(",", ":")
        ).encode()
    except ValueError:
        canonical = body
    digest = hashlib.sha256(f"{method} {path}\n".encode() + canonical).hexdigest()
    return OPENAI_RECORDINGS / f"{digest[:32]}.json"


def openai_response(
    method: str, path: str, body: bytes, headers
) -> tuple[int, str, str]:
    """The status, content type and body an OpenAI call gets: the saved ones, or, when
    recording, OpenAI's, saved when successful. `headers` are the call's own."""
    saved = openai_recording(method, path, body)
    if not recording():
        if not saved.is_file():
            raise NotRecorded(
                f"No saved OpenAI response for {method} {path} "
                f"(tests/e2e/recordings/openai/{saved.name}): {RE_RECORD}"
            )
        response = json.loads(saved.read_text())["response"]
        return response["status"], response["content_type"], response["body"]
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        raise NotRecorded(
            "Recording OpenAI calls needs OPENAI_API_KEY in the environment "
            "(or tests/e2e/.env)"
        )
    kept = {name: headers[name] for name in OPENAI_HEADERS if headers.get(name)}
    reply = requests.request(
        method,
        f"{OPENAI_URL}{path}",
        data=body,
        headers={**kept, "Authorization": f"Bearer {key}"},
        timeout=OPENAI_TIMEOUT,
    )
    content_type = reply.headers.get("Content-Type", "application/json")
    text = reply.content.decode()
    if reply.ok:
        try:
            request_body = json.loads(body)
        except ValueError:
            request_body = body.decode()
        _save(
            saved,
            {
                "request": {"method": method, "path": path, "body": request_body},
                "response": {
                    "status": reply.status_code,
                    "content_type": content_type,
                    "body": text,
                },
            },
        )
    return reply.status_code, content_type, text


def price_history(ticker: str, lookback_days: int) -> dict:
    """A ticker's daily closes over the lookback window: the saved ones, or, when
    recording, Yahoo Finance's, saved."""
    saved = PRICE_RECORDINGS / f"{ticker}-{lookback_days}d.json"
    if recording():
        history = _yfinance_history(ticker, lookback_days)
        _save(saved, history)
        return history
    if not saved.is_file():
        raise NotRecorded(
            f"No saved Yahoo Finance prices for {ticker} over {lookback_days} days "
            f"(tests/e2e/recordings/yahoo-finance/{saved.name}): {RE_RECORD}"
        )
    return json.loads(saved.read_text())


def _yfinance_history(ticker: str, lookback_days: int) -> dict:
    """A ticker's daily closes from Yahoo Finance, fetched as examples/portfolio's
    PriceAgent fetches them, without a newest day whose close has not settled (NaN)."""
    try:
        import yfinance
    except ImportError as error:
        raise NotRecorded(
            "Recording Yahoo Finance prices needs yfinance: run the check with "
            "`uv run --with yfinance`"
        ) from error
    history = yfinance.Ticker(ticker).history(period=f"{lookback_days}d")
    days = [
        (str(day.date()), float(close))
        for day, close in zip(history.index, history["Close"].tolist())
        if not math.isnan(close)
    ]
    if not days:
        raise RuntimeError(f"Yahoo Finance gave no prices for {ticker}")
    return {
        "ticker": ticker,
        "dates": [day for day, _ in days],
        "closes": [close for _, close in days],
        "source": "yfinance",
    }


class _Replay(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        """Keep the server quiet."""

    def _send(self, status, content_type, text):
        payload = text.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header(REPLAY_HEADER, "record" if recording() else "replay")
        self.end_headers()
        self.wfile.write(payload)

    def _error(self, status, message):
        # Also on the run's stderr, which pytest shows with the failing case.
        print(f"replay: {message}", file=sys.stderr, flush=True)
        document = {"error": {"message": message, "type": "e2e_replay"}}
        self._send(status, "application/json", json.dumps(document))

    def _answer(self, respond):
        try:
            self._send(*respond())
        except NotRecorded as error:
            self._error(404, str(error))
        except Exception as error:
            self._error(502, f"{type(error).__name__}: {error}")

    def do_GET(self):
        """Answer a ticker's saved price history."""
        url = urlsplit(self.path)
        if url.path != "/yahoo-finance/history":
            self._error(404, f"Not Found: {url.path}")
            return
        query = {name: values[0] for name, values in parse_qs(url.query).items()}
        ticker, days = query.get("ticker", ""), query.get("lookback_days", "")
        if not TICKER.fullmatch(ticker) or not days.isdigit():
            self._error(400, f"Expected a ticker and lookback_days, got {url.query}")
            return
        self._answer(
            lambda: (
                200,
                "application/json",
                json.dumps(price_history(ticker, int(days))),
            )
        )

    def do_POST(self):
        """Answer an OpenAI call with its saved response."""
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        prefix = "/openai/"
        if not self.path.startswith(prefix):
            self._error(404, f"Not Found: {self.path}")
            return
        path = self.path[len(prefix) - 1 :]
        self._answer(lambda: openai_response("POST", path, body, self.headers))


@functools.cache
def url() -> str:
    """Start the stand-in once per process, on a free port on every host address, and
    return the address agent containers reach it at."""
    server = ThreadingHTTPServer(("0.0.0.0", 0), _Replay)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://host.docker.internal:{server.server_port}"
