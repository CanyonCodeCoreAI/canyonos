# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The variables that hand a container the workflow group's internal TLS credentials,
each base64 of the PEM: the CA for the Global Controller container, which signs a
certificate for every container it starts, and each container's own."""

CA_CERT_ENV = "CANYONOS_TLS_CA_CERT"
CA_KEY_ENV = "CANYONOS_TLS_CA_KEY"
CERT_ENV = "CANYONOS_TLS_CERT"
KEY_ENV = "CANYONOS_TLS_KEY"
