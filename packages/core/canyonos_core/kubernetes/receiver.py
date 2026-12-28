# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Take a workflow group's upload in an in-cluster build pod."""

import io
import logging
import os
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

logger = logging.getLogger(__name__)

# The largest upload taken: a workflow group is code and config, not data.
MAX_UPLOAD_BYTES = 512 * 1024 * 1024
# Written once the upload is unpacked; the build container starts when it appears.
RECEIVED_MARKER = ".canyonos-received"


def unpack(archive, dest):
    """Unpack a gzipped tar into dest, refusing anything that would land outside it
    (absolute paths, `..`, links out) and keeping no owner from the sender."""
    # The "data" filter does that refusal, which the rule misses; tests send `../`.
    # nosemgrep: trailofbits.python.tarfile-extractall-traversal.tarfile-extractall-traversal  # noqa: ERA001
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        tar.extractall(dest, filter="data")


def receive_upload(dest, port, timeout):
    """Serve PUT / on port until one valid upload is unpacked into dest; True then,
    False when none arrives within timeout seconds."""
    os.makedirs(dest, exist_ok=True)
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_PUT(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                self.send_error(400, "the upload is empty")
                return
            if length > MAX_UPLOAD_BYTES:
                self.send_error(413, "the upload is too large")
                return
            try:
                unpack(self.rfile.read(length), dest)
            except (tarfile.TarError, OSError) as error:
                logger.error("Upload rejected: %s", error)
                self.send_error(400, f"not a usable workflow group archive: {error}")
                return
            with open(os.path.join(dest, RECEIVED_MARKER), "w") as marker:
                marker.write("1")
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"received\n")
            done.set()

        def log_message(self, format, *args):
            logger.info("upload: " + format, *args)

    # All addresses: the CanyonOS API sends the upload from its own pod.
    server = HTTPServer(("0.0.0.0", port), Handler)
    server.timeout = 1
    logger.info("Waiting for the workflow group's upload on port %d", port)
    # A clock, not a count of requests: each rejected upload returns at once.
    deadline = time.monotonic() + timeout
    while not done.is_set() and time.monotonic() < deadline:
        server.handle_request()
    server.server_close()
    if done.is_set():
        logger.info("Workflow group received into %s", dest)
        return True
    logger.error("No upload within %d seconds", timeout)
    return False
