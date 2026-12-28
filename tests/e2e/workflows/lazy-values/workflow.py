# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

# Uses agent call results without `.value()` where the rewrite has more to do than
# wrap a use: unpacking, `await`, a Future on a workflow object that a library
# reads, the Future's own `.id`, results handed to a workflow module that calls
# no agent and so is not rewritten, and an agent's result as an Enum's names. Also
# makes classes with the factories that name a class after the module calling them,
# through the rewrite's own call like every call here. tests/e2e/workflows/lazy-values
# lays it over helloworld; check.py says what each entry must be.

import asyncio
import collections
import dataclasses
import enum
import pickle
import typing

from agents.hello_agent import HelloAgent
from agents.helpers import Box, shout
from agents.pair_agent import PairAgent

# Each must be named after this module, or pickling one, as a process pool does, fails.
Row = collections.namedtuple("Row", "id text")
Color = enum.Enum("Color", "RED GREEN")
Pair = typing.NamedTuple("Pair", [("name", str), ("size", int)])
Movie = typing.TypedDict("Movie", {"title": str})
Kind = type("Kind", (), {})


@dataclasses.dataclass
class Holder:
    greeting: object = None


async def _awaited(query):
    one = await HelloAgent().hello(name=query)
    both = await asyncio.gather(
        HelloAgent().hello(name=query), PairAgent().split(name=query)
    )
    return [one, *both]


class Workflow(object):
    def main(self, query: str = "World"):
        name, size = PairAgent().split(name=query)
        first, *rest = PairAgent().split(name=query)
        index, (nested_name, nested_size) = 0, PairAgent().split(name=query)
        looped = [f"{n}:{s}" for n, s in [PairAgent().split(name=query)]]

        holder = Holder()
        holder.greeting = HelloAgent().hello(name=query)

        box = Box()
        box.greeting = HelloAgent().hello(name=query)

        greeting = HelloAgent().hello(name=query)
        labels = enum.Enum("Labels", greeting)
        row = Row(1, greeting)

        call = HelloAgent().hello(name=query)
        return {
            "helper": shout(HelloAgent().hello(name=query)),
            "helper_object": dataclasses.asdict(box),
            "unpacked": [name, size],
            "starred": [first, rest],
            "nested": [index, nested_name, nested_size],
            "looped": looped,
            "awaited": asyncio.run(_awaited(query)),
            "holder": dataclasses.asdict(holder),
            "future_id": isinstance(call.id, str) and len(call.id) == 16,
            "labels": [label.name for label in labels],
            "pickled": [
                list(pickle.loads(pickle.dumps(row))),
                pickle.loads(pickle.dumps(Color.GREEN)).name,
            ],
            "module": __name__,
            "modules": {
                kind.__name__: kind.__module__
                for kind in (Row, Color, Pair, Movie, Kind, labels)
            },
        }
