# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

import asyncio

from agents.hello_agent import HelloAgent


async def _awaited(future):
    return await future


class Workflow(object):
    def main(self, query: str = "World"):
        first = HelloAgent().hello(name=query)
        second = HelloAgent().hello(name=first)
        third = HelloAgent().hello(name=query)
        third.value()
        third.value()
        fourth = HelloAgent().hello(name=query)
        asyncio.run(_awaited(fourth))
        return {"second": second, "third": third.value()}
