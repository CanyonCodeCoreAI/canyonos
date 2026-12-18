# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The codes a call CanyonOS failed itself carries as its `error_name`, by where it
fails. The CanyonOS API types them as FAILURE_CODES
(packages/api/src/modules/requests/requests.types.ts), and
`bun run copied-values:check` checks that list against `FAILURE_CODES` below."""

# Sending the call (controller/future.py).
SEND_FAILED = "SendFailed"

# Refused by governance (controller/governance.py).
POLICY_DENIED = "PolicyDenied"
DEPENDENCY_DOWN = "DependencyDown"
SPEND_LIMIT = "SpendLimit"

# Stopped by a workflow's `limits:` (controller/governance.py): an input over its size,
# which the CanyonOS API refuses too, or a request that ran or waited too long, which the
# Global Controller fails.
INPUT_TOO_LARGE = "InputTooLarge"
REQUEST_TIMED_OUT = "RequestTimedOut"

# A review gate's answer (controller/utils/human_input.py).
REVIEW_REJECTED = "review.rejected"
REVIEW_TIMED_OUT = "review.timed_out"

# Running the call on a replica (controller/local_controller.py), or losing it
# (controller/utils/request_end.py).
REQUEST_FINISHED = "RequestFinished"
MALFORMED_REQUEST = "MalformedRequest"
NO_RUNNING_REPLICA = "NoRunningReplica"
INVALID_ARGUMENT = "InvalidArgument"
NO_AGENT_LOADED = "NoAgentLoaded"
UNKNOWN_METHOD = "UnknownMethod"
RESULT_NOT_DELIVERED = "ResultNotDelivered"
REPLICA_REMOVED_ERROR = "ReplicaRemovedError"

FAILURE_CODES = (
    SEND_FAILED,
    POLICY_DENIED,
    DEPENDENCY_DOWN,
    SPEND_LIMIT,
    INPUT_TOO_LARGE,
    REQUEST_TIMED_OUT,
    REVIEW_REJECTED,
    REVIEW_TIMED_OUT,
    REQUEST_FINISHED,
    MALFORMED_REQUEST,
    NO_RUNNING_REPLICA,
    INVALID_ARGUMENT,
    NO_AGENT_LOADED,
    UNKNOWN_METHOD,
    RESULT_NOT_DELIVERED,
    REPLICA_REMOVED_ERROR,
)
