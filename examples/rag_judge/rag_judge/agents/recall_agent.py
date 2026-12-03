# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

# Recall Agent
#
# Did retrieval find what the reference answer needs? One model call goes
# through the reference answer sentence by sentence and says whether the
# chunks support each. The score is the share that are supported.
#
# It reads every chunk, like faithfulness, but makes one call, not two, so it
# has some spare time: less than a precision verdict, more than none.

from agents import llm

ATTRIBUTION = """CONTEXT RECALL: ATTRIBUTION.
Go through the reference answer sentence by sentence. For each sentence, decide
whether it can be attributed to the context. Give 1 if it can and 0 if it
cannot, with a one-sentence reason.
Reply with JSON only:
{"classifications": [{"statement": "...", "reason": "...", "attributed": 1}]}"""


class RecallAgent(object):
    def __init__(self):
        self.tools = [self.check]

    def check(self, reference: str, chunks: list) -> dict:
        """The share of the reference answer's sentences the chunks support."""
        judged, step = llm.chat(
            ATTRIBUTION,
            f"Context:\n{llm.numbered(chunks)}\n\nReference answer: {reference}",
            max_tokens=700,
        )
        attributed = [
            llm.flag(item.get("attributed"))
            for item in judged.get("classifications") or []
        ]
        score = sum(attributed) / len(attributed) if attributed else 0.0
        return {"score": score, "steps": [step]}
