# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

# RAG judge: the agent the endpoint serves.
#
# Scores one RAG answer on the four RAGAS-style metrics. Every metric call is
# sent at once, and the request waits for all of them:
#
#   FaithfulnessAgent.check    two model calls in a row      the slow one
#   RelevancyAgent.check       one model call
#   PrecisionAgent.check       one model call per chunk      FAN-OUT
#   RecallAgent.check          one model call
#   ------------------------------------------------- barrier
#   the four scores
#
# The request takes as long as its slowest metric, which is faithfulness in
# nearly every request. Every other call finishes early, for the same reason
# each time: it writes less. That spare time is what CanyonOS spends on
# cheaper, slower OpenRouter providers when the provider router runs.
#
# `query` names what to judge: the index of a sample in samples.py ("0"), or a
# JSON object with `question`, `chunks`, `answer` and `reference`.
#
# The reply carries the scores, what the request cost by OpenRouter's own
# figures, and one entry per model call: its function, provider, seconds, cost.

import json

from agents.faithfulness_agent import FaithfulnessAgent
from agents.precision_agent import PrecisionAgent
from agents.recall_agent import RecallAgent
from agents.relevancy_agent import RelevancyAgent
from agents.samples import SAMPLES


class Workflow(object):
    def __init__(self):
        self.tools = [self.main]

    def main(self, query: str = "0"):
        sample = _sample(query)
        question, chunks = sample["question"], sample["chunks"]
        answer, reference = sample["answer"], sample["reference"]

        # Every call is sent before any result is read, so they all run at once.
        faithfulness = FaithfulnessAgent().check(
            question=question, answer=answer, chunks=chunks
        )
        relevancy = RelevancyAgent().check(question=question, answer=answer)
        precision = [
            PrecisionAgent().check(question=question, chunk=chunk, reference=reference)
            for chunk in chunks
        ]
        recall = RecallAgent().check(reference=reference, chunks=chunks)

        # Reading a result waits for it; reading them all waits for the slowest.
        verdicts = [judged["verdict"] for judged in precision]
        calls = (
            _calls("FaithfulnessAgent.check", faithfulness["steps"])
            + _calls("RelevancyAgent.check", relevancy["steps"])
            + [
                call
                for judged in precision
                for call in _calls("PrecisionAgent.check", judged["steps"])
            ]
            + _calls("RecallAgent.check", recall["steps"])
        )
        return {
            "scores": {
                "faithfulness": faithfulness["score"],
                "answer_relevancy": relevancy["score"],
                "context_precision": _average_precision(verdicts),
                "context_recall": recall["score"],
            },
            "cost": sum(call["cost"] for call in calls),
            "calls": calls,
        }


def _sample(query):
    """What to judge: a built-in sample by index, or the caller's own as JSON."""
    text = str(query).strip()
    if text.isdigit():
        return SAMPLES[int(text) % len(SAMPLES)]
    try:
        sample = json.loads(text)
    except ValueError:
        raise ValueError(
            "query must be a sample index such as 0, or a JSON object with "
            "question, chunks, answer and reference"
        ) from None
    missing = [
        key
        for key in ("question", "chunks", "answer", "reference")
        if not isinstance(sample, dict) or not sample.get(key)
    ]
    if missing:
        raise ValueError(f"the sample to judge has no {', '.join(missing)}")
    return sample


def _calls(function, steps):
    return [{"function": function, **step} for step in steps]


def _average_precision(verdicts):
    """Context precision: the mean of precision@k over the useful chunks, in
    retrieval order, so useful chunks ranked first score higher."""
    useful, total = 0, 0.0
    for position, verdict in enumerate(verdicts, 1):
        if verdict:
            useful += 1
            total += useful / position
    return total / useful if useful else 0.0
