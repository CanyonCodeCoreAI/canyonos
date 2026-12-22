# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Values the EC2 provider shares with `canyonos provision` and `canyonos deploy`."""

# The default AMI: Canyon Code's public Ubuntu with Docker and zstd, in its one region.
DEFAULT_AMI_ID = "ami-0101d5f2a2a9cd55c"
DEFAULT_AMI_REGION = "us-east-1"

# Agent machines are x86, so the images they run are built for this platform.
MACHINE_PLATFORM = "linux/amd64"

# The providers that run agents on EC2: a shared machine pool, or a machine per replica.
POOL_PROVIDER = "ec2-pool"
ASSIGN_PROVIDER = "ec2-assign"

# The EC2 provider's tags on the agent machines it launches, and its key pairs' prefix.
AGENT_CREATED_BY = "EC2 Fast Launch"
DEPLOYED_FROM_TAG = "canyonos-deployed-from"
AGENT_KEY_PAIR_PREFIX = "canyonos-ec2-"
