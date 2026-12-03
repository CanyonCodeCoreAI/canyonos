# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

# Faithfulness Agent
#
# Is the answer supported by the retrieved chunks? Two model calls in a row:
# the first breaks the answer into standalone statements, the second checks
# each statement against the chunks. The score is the share that hold.
#
# Both calls are made inside this one function, so the whole metric is one
# agent call. It writes the most and reads every chunk, so in nearly every
# request it is the last metric to finish: the one the request waits for.

from agents import llm

STATEMENTS = """FAITHFULNESS, STEP 1 OF 2: STATEMENTS.
Break the answer into simple statements that each stand on their own, with no
pronouns. Use only what the answer says.
Reply with JSON only: {"statements": ["...", "..."]}"""

VERDICTS = """FAITHFULNESS, STEP 2 OF 2: VERDICTS.
For each statement, decide whether it can be directly inferred from the context.
Give 1 if it can and 0 if it cannot, with a one-sentence reason.
Reply with JSON only:
{"verdicts": [{"statement": "...", "reason": "...", "verdict": 1}]}"""


class FaithfulnessAgent(object):
    def __init__(self):
        self.tools = [self.check]

    def check(self, question: str, answer: str, chunks: list) -> dict:
        """The share of the answer's statements that the chunks support."""
        written, first = llm.chat(
            STATEMENTS, f"Question: {question}\nAnswer: {answer}", max_tokens=800
        )
        statements = [str(item) for item in written.get("statements") or []]
        if not statements:
            return {"score": 0.0, "statements": 0, "steps": [first]}
        judged, second = llm.chat(
            VERDICTS,
            f"Context:\n{llm.numbered(chunks)}\n\nStatements:\n{llm.numbered(statements)}",
            max_tokens=1000,
        )
        verdicts = [
            llm.flag(item.get("verdict")) for item in judged.get("verdicts") or []
        ]
        score = sum(verdicts) / len(verdicts) if verdicts else 0.0
        return {"score": score, "statements": len(statements), "steps": [first, second]}
