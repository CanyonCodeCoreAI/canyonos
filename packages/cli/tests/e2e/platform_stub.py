# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A stand-in for the Canyon Code platform's API on 127.0.0.1: it serves `/config`
pointing at a sign-in server and `POST /v1/account/get`, and plays the sign-in
server's token (`POST /token`) and revocation (`POST /revoke`) endpoints. It records
every request so a test can check what the CLI sent."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_PERSONAL_CONTEXT = {
    "id": "o1",
    "slug": "felipe",
    "name": "Individual",
    "kind": "personal",
    "role": {"key": "owner", "name": "Owner"},
}
DEFAULT_ACCOUNT = {
    "id": "u1",
    "email": "felipe@example.com",
    "name": "Felipe Augustos",
    "contexts": [
        _PERSONAL_CONTEXT,
        {
            "id": "o2",
            "slug": "canyon",
            "name": "Canyon Code",
            "kind": "team",
            "role": {"key": "owner", "name": "Owner"},
        },
    ],
    "active": _PERSONAL_CONTEXT,
}

Answer = dict | int | tuple[int, dict]
FRESH_TOKENS = {"access_token": "fr3sh", "token_type": "Bearer", "expires_in": 300}


@dataclass(frozen=True)
class Recorded:
    """One request the stub received; header names are lower-cased."""

    method: str
    path: str
    headers: dict[str, str]
    body: str


class _Server(ThreadingHTTPServer):
    def __init__(
        self,
        config: dict,
        account: Answer,
        tokens: Answer,
        revocation: Answer,
        client_warning: str | None = None,
    ):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.config = config
        self.client_warning = client_warning
        self.answers = {
            "/v1/account/get": account,
            "/token": tokens,
            "/revoke": revocation,
        }
        self.requests: list[Recorded] = []


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def do_GET(self):
        self._record()
        if self.path == "/config":
            self._answer(HTTPStatus.OK, self.server.config)
        else:
            self._answer(HTTPStatus.NOT_FOUND, None)

    def do_POST(self):
        self._record()
        if self.path not in self.server.answers:
            self._answer(HTTPStatus.NOT_FOUND, None)
            return
        answer = self.server.answers[self.path]
        if isinstance(answer, dict):
            self._answer(HTTPStatus.OK, answer)
        elif isinstance(answer, tuple):
            self._answer(*answer)
        else:
            self._answer(answer, None)

    def _record(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        self.server.requests.append(
            Recorded(
                method=self.command,
                path=self.path,
                headers={name.lower(): value for name, value in self.headers.items()},
                body=self.rfile.read(length).decode(),
            )
        )

    def _answer(self, status: int, payload: dict | None) -> None:
        body = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(status)
        if self.server.client_warning:
            self.send_header("X-Client-Warning", self.server.client_warning)
        if payload is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        """Keep the stub's requests out of the test output."""


class PlatformStub:
    """Serve a fake platform while the `with` block runs. `app_client_id=None` stands
    for an older platform whose `/config` names no app client. `account`, `tokens` and
    `revocation` are what `/v1/account/get`, `/token` and `/revoke` answer: a JSON
    object, a bare status with no body (the load balancer's refusal), or a status with
    a JSON body. `client_warning` is the X-Client-Warning every answer carries, as the
    platform sends to a client older than it recommends."""

    def __init__(
        self,
        issuer: str,
        app_client_id: str | None = "canyonos-app",
        account: Answer = DEFAULT_ACCOUNT,
        tokens: Answer = FRESH_TOKENS,
        revocation: Answer = HTTPStatus.OK,
        client_warning: str | None = None,
    ):
        oidc = {"issuer": issuer, "clientId": "platform-web"}
        if app_client_id is not None:
            oidc["appClientId"] = app_client_id
        config = {"oidc": oidc, "addWorkflowEnabled": True}
        self._server = _Server(config, account, tokens, revocation, client_warning)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    @property
    def requests(self) -> list[Recorded]:
        return self._server.requests

    def __enter__(self) -> PlatformStub:
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def calls(self, path: str) -> list[Recorded]:
        return [request for request in self.requests if request.path == path]

    def __exit__(self, *_exc_info) -> None:
        self._server.shutdown()
        self._server.server_close()
