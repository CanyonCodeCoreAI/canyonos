# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Entry point: ``python -m canyonos_core.endpoint``, the workflow group's agentless
Local Controller, run as any replica's is."""

from canyonos_core.controller.local_controller import main


if __name__ == "__main__":
    main()
