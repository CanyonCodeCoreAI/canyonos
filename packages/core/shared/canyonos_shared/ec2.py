# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Values the EC2 provider and the CLI (`canyonos provision`, `canyonos deploy`) both
use."""

# The AMI EC2 machines start from unless the config sets `ami_id`: a public AMI Canyon
# Code made of Ubuntu with Docker and zstd, in the one region it exists in.
DEFAULT_AMI_ID = "ami-0101d5f2a2a9cd55c"
DEFAULT_AMI_REGION = "us-east-1"

# Agent machines are x86, so the images they run are built for this platform.
MACHINE_PLATFORM = "linux/amd64"

# The providers that run agents on EC2 machines, each set in workflow_group.yaml by a
# section of its name: ec2-pool starts the machines its section lists, which every
# replica shares; ec2-assign gives each replica a machine of its own.
POOL_PROVIDER = "ec2-pool"
ASSIGN_PROVIDER = "ec2-assign"

# How the EC2 provider tags the agent machines it launches: its `CreatedBy`, and the
# EC2 id of the machine that deployed them, so tearing that machine down (`canyonos
# provision`) finds its agent machines too. The key pair it imports for them gets that
# id too, and its name starts with AGENT_KEY_PAIR_PREFIX.
AGENT_CREATED_BY = "EC2 Fast Launch"
DEPLOYED_FROM_TAG = "canyonos-deployed-from"
AGENT_KEY_PAIR_PREFIX = "canyonos-ec2-"
