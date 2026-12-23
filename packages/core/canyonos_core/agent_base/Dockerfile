# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

# The base every agent image starts from: the agent's Python plus the LLM gateway's own venv.
# Agent images name it by a hash of this file; .github/workflows/agent-base.yml publishes each one.
ARG PYTHON_VERSION

# canyonos_shared's UV_IMAGE, which `bun run copied-values:check` checks this against.
FROM ghcr.io/astral-sh/uv:0.13.8@sha256:5cc1805e2426484abca4ad46ea783bab281fdb225fd82d8ce6d66a81254bac85 AS uv

FROM python:${PYTHON_VERSION}-slim

# Shared libraries that common wheels load at import and slim leaves out: libGL, X11 and
# GLib for opencv-python, libpq for psycopg. No compilers, so a package with no wheel for
# this Python still fails to install.
# libGL is glvnd's alone, unpacked with each package's copyright file from libglvnd0, libgl1
# and libglx0 rather than installed: installed, libglx0 pulls in Mesa's drivers and LLVM,
# about 275 MB that only an OpenGL context loads, and that needs a display agents don't have.
# dpkg doesn't list the unpacked files, so a later apt-get install libgl1 still works.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libglib2.0-0 libpq5 libx11-6 \
 && cd /tmp && apt-get download libglvnd0 libgl1 libglx0 \
 && for deb in *.deb; do dpkg-deb --fsys-tarfile "$deb" | tar -x -C / ./usr/lib "./usr/share/doc/${deb%%_*}/copyright" || exit 1; done \
 && ldconfig \
 && rm -rf /tmp/*.deb /var/lib/apt/lists/*

# Under /opt, not /root, so an agent run as another user (Kubernetes' restricted profile, OpenShift) can start the gateway.
ENV UV_COMPILE_BYTECODE=1 UV_PYTHON_INSTALL_DIR=/opt/canyonos-python

# The gateway runs from its own Python 3.12 venv (mitmproxy 12 needs it), so these exact pins never meet the app's.
RUN --mount=type=cache,target=/root/.cache/uv --mount=from=uv,source=/uv,target=/bin/uv uv venv --python 3.12 /opt/canyonos-gateway \
 && uv pip install --python /opt/canyonos-gateway/bin/python flask==3.1.3 requests==2.34.2 redis==8.1.0 mitmproxy==12.2.3
