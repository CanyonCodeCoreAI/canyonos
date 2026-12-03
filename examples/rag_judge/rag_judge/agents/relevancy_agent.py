# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

# Relevancy Agent
#
# Does the answer address the question? One model call writes the questions
# this answer would be a full answer to; the closer they are to the real
# question, the more relevant the answer. An answer that dodges scores zero.
#
# RAGAS compares the questions with embeddings. Here a word-overlap score
# stands in for that step: it is not a chat call, so it has no part in which
# provider serves what, and it keeps the judge to one credential.

from agents import llm

QUESTIONS = """ANSWER RELEVANCY: QUESTIONS.
Write three questions that the given answer would be a complete answer to.
Also say whether the answer is noncommittal: 1 if it is evasive or vague
("I don't know", "it depends"), 0 if it commits to an answer.
Reply with JSON only: {"questions": ["...", "...", "..."], "noncommittal": 0}"""


class RelevancyAgent(object):
    def __init__(self):
        self.tools = [self.check]

    def check(self, question: str, answer: str) -> dict:
        """How close the questions this answer answers are to the one asked."""
        written, step = llm.chat(QUESTIONS, f"Answer: {answer}", max_tokens=300)
        questions = [str(item) for item in written.get("questions") or []]
        if not questions or llm.flag(written.get("noncommittal")):
            return {"score": 0.0, "steps": [step]}
        score = sum(_overlap(question, item) for item in questions) / len(questions)
        return {"score": score, "steps": [step]}


def _overlap(first, second):
    """The share of the two texts' distinct words that both hold."""
    one, two = _words(first), _words(second)
    return len(one & two) / len(one | two) if one | two else 0.0


def _words(text):
    return {word.strip(".,;:!?\"'()").lower() for word in text.split()} - {""}
