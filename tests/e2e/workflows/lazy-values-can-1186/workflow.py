# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

# Imports an agent, so this module is rewritten. Makes a namedtuple and functional
# Enums, one named from an agent call's result, and reports the module each class
# names and whether its values survive pickling and a process pool. Requests share one
# pool of spawned workers: a forked one can hang at exit on another request's pool.

import multiprocessing
import pickle
import threading
from collections import namedtuple
from concurrent.futures import ProcessPoolExecutor
from enum import Enum

from agents.label_agent import LabelAgent

Row = namedtuple("Row", "id text")
Color = Enum("Color", "RED GREEN")
Labels = None
# Every request sets its own Labels, and pickle looks the class up by name.
LABELS_LOCK = threading.Lock()
POOL = ProcessPoolExecutor(
    max_workers=2, mp_context=multiprocessing.get_context("spawn")
)


def score(row):
    return len(row.text)


def _error(error):
    return f"{type(error).__name__}: {error}"


def _round_trips(value):
    """True when `value` pickles and unpickles to itself, else the error."""
    try:
        return pickle.loads(pickle.dumps(value)) == value
    except Exception as error:
        return _error(error)


class Workflow(object):
    def main(self, query: str = "red green blue"):
        global Labels
        rows = [Row(i, t) for i, t in enumerate(query.split())]
        try:
            scores = list(POOL.map(score, rows, timeout=60))
        except Exception as error:
            scores = _error(error)

        try:
            enum = Enum("Labels", LabelAgent().labels(text=query))
            with LABELS_LOCK:
                Labels = enum
                round_trips = _round_trips(list(enum)[0])
            labels = {
                "names": [member.name for member in enum],
                "module": enum.__module__,
                "round_trips": round_trips,
            }
        except Exception as error:
            labels = {"error": _error(error)}

        return {
            "module": __name__,
            "row": {
                "module": Row.__module__,
                "round_trips": _round_trips(rows[0]),
                "scores": scores,
            },
            "color": {
                "module": Color.__module__,
                "round_trips": _round_trips(Color.RED),
            },
            "labels": labels,
        }
