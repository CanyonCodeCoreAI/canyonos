# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

# Sends a long OpenRouter call and a short one together and waits for both, so the
# short one has spare time. tests/e2e/workflows/openrouter-providers lays it over
# helloworld; check.py says what the result must hold.

from agents.label_agent import LabelAgent
from agents.writer_agent import WriterAgent


class Workflow(object):
    def main(self, query: str = "tides"):
        # Both calls are sent before either result is used, so they run in parallel.
        essay = WriterAgent().write(topic=query)
        label = LabelAgent().label(topic=query)
        return {"essay": essay, "label": label}
