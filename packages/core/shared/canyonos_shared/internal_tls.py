# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The variables that hand a container the workflow group's internal TLS credentials,
each base64 of the PEM: `canyonos deploy` gives the Global Controller container the CA,
which signs a certificate for every container it starts (core's
controller/utils/internal_ca.py), and each container reads its own
(controller/utils/internal_tls.py)."""

CA_CERT_ENV = "CANYONOS_TLS_CA_CERT"
CA_KEY_ENV = "CANYONOS_TLS_CA_KEY"
CERT_ENV = "CANYONOS_TLS_CERT"
KEY_ENV = "CANYONOS_TLS_KEY"
