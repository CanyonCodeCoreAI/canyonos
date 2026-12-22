# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""What `workflow_config.yaml` may set in its `ec2-pool:` section. `region`, `subnet_id`
and `security_group_ids` default to the deploying EC2 machine's own."""

from canyonos_shared.ec2 import POOL_PROVIDER

SECTION = POOL_PROVIDER
SECTION_KEYS = {
    "region": (str, False),
    "machine_type": (dict, True),
    "market_type": (str, False),
    "ami_id": (str, False),
    "subnet_id": (str, False),
    "ssh_user": (str, False),
    "security_group_ids": (list, False),
    "iam_profile_name": (str, False),
    "public_ip_timeout": (int, False),
    "controller_health_timeout": (int, False),
}
# Keys from older configs, each with the message saying what to use instead.
RETIRED_KEYS = {
    "ssh_private_key_path": "moved to the top-level ssh_private_key_path",
}
# The key mapping each machine type to how many to start; each type becomes a `machine_spec`.
MACHINE_TYPES = "machine_type"
# Section keys every machine shares, added to each type's `machine_spec`.
MACHINE_KEYS = ("market_type",)
# The machines are the pool above, not one per replica.
MACHINE_PER_REPLICA = None
