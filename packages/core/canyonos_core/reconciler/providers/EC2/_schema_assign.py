# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""What `workflow_config.yaml` may set for ec2-assign: ec2-pool's keys, but each
replica gets its own EC2 machine, of the type `machine_type` maps its agent to."""

from canyonos_core.reconciler.providers.EC2 import _schema_pool as _pool
from canyonos_shared.ec2 import ASSIGN_PROVIDER

SECTION = ASSIGN_PROVIDER
SECTION_KEYS = {
    **_pool.SECTION_KEYS,
    # Agent names to machine types, such as `{HelloAgent: t3.micro}`.
    "machine_type": ("agents", True),
}
RETIRED_KEYS = _pool.RETIRED_KEYS
MACHINE_TYPES = None
MACHINE_KEYS = ("market_type",)
MACHINE_PER_REPLICA = "machine_type"
