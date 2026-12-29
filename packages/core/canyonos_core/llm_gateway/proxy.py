# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The mitmproxy every HTTP(S) call in an agent container leaves through, run in the
gateway's process. It decrypts calls to known LLM hosts only, sends their LLM calls to
the gateway and passes every other call through untouched, counting it by host. With
CANYONOS_UPSTREAM_PROXY set, every connection it makes, but the one to the gateway, goes
through that proxy."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import ssl
import threading
from urllib.parse import unquote, urlsplit

from canyonos_core.llm_gateway.hooks import (
    APP_CA_BUNDLE_ENV_PREFIX,
    CA_BUNDLE_ENVS,
    GATEWAY_HOST,
    LLM_PATHS,
    PROXY_CA_BUNDLE,
    PROXY_PORT,
    REPLICA_AGENT,
    UPSTREAM_HEADER,
)
from canyonos_core.llm_gateway.ledger import LEDGER, workflow_of
from canyonos_core.llm_gateway.pricing import (
    MODEL_ACCESS_HOST,
    is_model_access,
    llm_host,
)

log = logging.getLogger("llm_gateway")

# The proxy, such as a company's, that the gateway's own calls and every connection its
# proxy makes leave through, `http://[user:password@]host:port`; unset, they go out
# directly. Both come from the workflow's `.env`.
UPSTREAM_PROXY = os.environ.get("CANYONOS_UPSTREAM_PROXY") or None
# A PEM file of certificate authorities to trust beside the public ones, such as a
# company proxy's, relative to the workflow root, where the replica runs.
CA_FILE = os.environ.get("CANYONOS_CA_FILE") or None
PEM_CERTIFICATE = re.compile(
    r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", re.DOTALL
)


def _llm_provider(req):
    """The provider whose LLM-call path a POST goes to, or None for any other request,
    such as one to the CanyonOS model passthrough's host outside its URL's path."""
    if req.method != "POST":
        return None
    path = req.path.partition("?")[0]
    host = req.pretty_host
    if host == MODEL_ACCESS_HOST and not is_model_access(host, path):
        return None
    return next((name for name, p in LLM_PATHS.items() if p.search(path)), None)


class LlmCalls:
    """mitmproxy addon that sends LLM calls to the gateway."""

    def __init__(self):
        self.listening = threading.Event()

    def running(self):
        """mitmproxy is listening; it exits without getting here if it cannot bind its port."""
        self.listening.set()

    def tls_clienthello(self, data):
        """Pass a connection to any other host through still encrypted, so its client keeps
        its own TLS: fingerprint, pinned certificate, client certificate. Count it by
        host."""
        sni = data.client_hello.sni
        data.ignore_connection = llm_host(sni) is None
        if data.ignore_connection:
            host = sni
            if not host:
                try:
                    host = data.context.server.address[0]
                except (AttributeError, IndexError, TypeError):
                    host = "unknown"
            LEDGER.count_host(workflow_of(REPLICA_AGENT), host)

    def requestheaders(self, flow):
        """Stream every request body except a possible LLM call's, which `request` reads."""
        flow.request.stream = _llm_provider(flow.request) is None

    def request(self, flow):
        """Send a call whose JSON body names a model to the gateway under its provider's
        prefix; another API's POST to a path like /responses names none."""
        req = flow.request
        provider = _llm_provider(req)
        if provider is None:
            return
        try:
            model = json.loads(req.content).get("model")
        except Exception:
            return
        if isinstance(model, str):
            req.headers[UPSTREAM_HEADER] = (
                f"{req.scheme}://{req.pretty_host}:{req.port}"
            )
            req.url = f"{GATEWAY_HOST}/{provider}{req.path}"
            if flow.server_conn.via:
                # The gateway is in this container: reach it directly, as a server and
                # not a proxy is asked, without the upstream proxy's credentials. A new
                # connection, as the client's next call on this one may still go upstream.
                from mitmproxy.connection import Server  # ty: ignore[unresolved-import]

                flow.server_conn = Server(address=(req.host, req.port))
                req.authority = ""
                req.headers.pop("Proxy-Authorization", None)

    def responseheaders(self, flow):
        """Relay every response as it arrives, so streamed LLM output is not held back."""
        flow.response.stream = True


def app_certificates(bundle):
    """The certificates `bundle` lacks of the CA bundles the workflow's .env names,
    which reach the replica under APP_CA_BUNDLE_ENV_PREFIX, as PEM text. A file that
    can't be read, or a certificate in it that can't be loaded, is left out with a
    warning naming the file: the replica's other calls still work."""
    names_by_path = {}
    for name in CA_BUNDLE_ENVS:
        if path := os.environ.get(APP_CA_BUNDLE_ENV_PREFIX + name):
            names_by_path.setdefault(path, []).append(name)
    known = set(PEM_CERTIFICATE.findall(bundle))
    added = []
    for path, names in names_by_path.items():
        source = f"the CA bundle {path}, {' and '.join(names)} in the workflow's .env"
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                found = PEM_CERTIFICATE.findall(f.read())
        except OSError as e:
            log.warning("Not trusting %s: it can't be read: %s", source, e)
            continue
        if not found:
            log.warning("Not trusting %s: it holds no PEM certificate.", source)
        for certificate in found:
            if certificate in known:
                continue
            try:
                ssl.create_default_context(cadata=certificate)
            except (ssl.SSLError, TypeError) as e:
                log.warning("Not trusting a certificate in %s: %s", source, e)
                continue
            known.add(certificate)
            added.append(certificate)
    return "".join(f"\n{certificate}\n" for certificate in added)


def _named_certificates() -> str:
    """The PEM certificates in CA_FILE, or "" when it is unset. Raises, naming the file,
    when it can't be read or holds no certificate."""
    if not CA_FILE:
        return ""
    try:
        with open(CA_FILE) as f:
            certificates = PEM_CERTIFICATE.findall(f.read())
    except (OSError, UnicodeDecodeError) as e:
        raise RuntimeError(
            f"CANYONOS_CA_FILE names {CA_FILE}, which can't be read: {e}"
        ) from e
    if not certificates:
        raise RuntimeError(
            f"CANYONOS_CA_FILE names {CA_FILE}, which holds no PEM certificate"
        )
    return "".join(f"{certificate}\n" for certificate in certificates)


def _upstream_options() -> dict:
    """The mitmproxy options that send every connection it makes through UPSTREAM_PROXY,
    or {} when it is unset. Its credentials go in `upstream_auth`, as a mode can't
    carry them. Raises when it isn't an http:// or https:// proxy."""
    if not UPSTREAM_PROXY:
        return {}
    url = urlsplit(
        UPSTREAM_PROXY if "://" in UPSTREAM_PROXY else f"http://{UPSTREAM_PROXY}"
    )
    if url.scheme not in ("http", "https") or not url.hostname:
        raise RuntimeError(
            f"CANYONOS_UPSTREAM_PROXY is {url.scheme}://{url.hostname}, not an http:// "
            "or https:// proxy"
        )
    options = {"mode": [f"upstream:{url.scheme}://{url.netloc.rpartition('@')[2]}"]}
    if url.username:
        options["upstream_auth"] = (
            f"{unquote(url.username)}:{unquote(url.password or '')}"
        )
    return options


def start() -> None:
    """Run mitmproxy on PROXY_PORT in a background thread, then write PROXY_CA_BUNDLE so the
    container's clients trust the certificates it presents: the public roots, CA_FILE's,
    those of the CA bundles the workflow's .env names, and the proxy's own. Raises if it
    does not come up."""
    import certifi
    from mitmproxy.options import Options  # ty: ignore[unresolved-import]
    from mitmproxy.tools.dump import DumpMaster  # ty: ignore[unresolved-import]

    confdir = os.path.dirname(PROXY_CA_BUNDLE)
    os.makedirs(confdir, exist_ok=True)
    # The roots the proxy checks hosts' certificates with: the clients' own, without
    # the proxy's CA.
    roots = os.path.join(confdir, "roots.pem")
    with open(certifi.where()) as public:
        certificates = public.read().rstrip("\n") + "\n" + _named_certificates()
    with open(roots, "w") as trusted:
        trusted.write(certificates + app_certificates(certificates))
    options = {
        "listen_host": "127.0.0.1",
        "listen_port": PROXY_PORT,
        "confdir": confdir,
        "connection_strategy": "lazy",
        "ssl_verify_upstream_trusted_ca": roots,
        **_upstream_options(),
    }
    logging.getLogger("mitmproxy").setLevel(logging.WARNING)
    addon = LlmCalls()

    async def run():
        master = DumpMaster(Options(), with_termlog=False, with_dumper=False)
        master.options.update(**options)
        master.addons.add(addon)
        await master.run()

    threading.Thread(
        target=asyncio.run, args=(run(),), name="llm-proxy", daemon=True
    ).start()
    if not addon.listening.wait(30):
        raise RuntimeError(f"LLM proxy did not listen on port {PROXY_PORT}")
    with (
        open(roots) as trusted,
        open(os.path.join(confdir, "mitmproxy-ca-cert.pem")) as ca,
        open(PROXY_CA_BUNDLE, "w") as bundle,
    ):
        bundle.write(trusted.read() + ca.read())
