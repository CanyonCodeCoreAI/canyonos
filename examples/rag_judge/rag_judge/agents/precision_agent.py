# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

# Precision Agent
#
# Was a retrieved chunk any use? One short verdict per chunk: the workflow
# sends one call for each chunk at once and turns the verdicts, in retrieval
# order, into context precision.
#
# Each call reads one chunk and writes one line, so it is done long before
# faithfulness is. These are the calls with the most spare time.

from agents import llm

VERDICT = """CONTEXT PRECISION: VERDICT.
Decide whether the context was useful in arriving at the reference answer to
the question. Give 1 if it was and 0 if it was not, with a one-sentence reason.
Reply with JSON only: {"reason": "...", "verdict": 1}"""


class PrecisionAgent(object):
    def __init__(self):
        self.tools = [self.check]

    def check(self, question: str, chunk: str, reference: str) -> dict:
        """Whether one retrieved chunk helps reach the reference answer."""
        judged, step = llm.chat(
            VERDICT,
            f"Question: {question}\nContext: {chunk}\nReference answer: {reference}",
            max_tokens=200,
        )
        return {"verdict": llm.flag(judged.get("verdict")), "steps": [step]}
