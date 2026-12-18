# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Names for the workflow group's endpoint, the routes the CanyonOS API serves for it,
that the Global Controller, the replicas and their LLM gateway share."""

# The Global Controller writes the workflow group's id and its workflows here.
IDENTITY_KEY = "controller:identity"

# The name a question to the person who made the request is sent to, as if to an agent.
# Agents are named `<workflow>.<agent>`, so none can take it. The Local Controller of the
# replica that asks keeps the question itself, and no governance rule applies to it.
PERSON_AGENT_NAME = "person"
