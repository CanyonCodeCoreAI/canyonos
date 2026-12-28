# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Name the agents that are slow to start, in the output of `canyonos deploy`."""

import logging
import time

from canyonos_core.deploy_progress import SLOW_STARTED, STILL_STARTING

logger = logging.getLogger(__name__)

SLOW_START_SECONDS = 10


class SlowStarts:
    """The agents still starting after SLOW_START_SECONDS, in one wait of the Global
    Controller for its replicas. Logs each one when it gets that slow and when it has
    started."""

    def __init__(self):
        self.agents = set()
        # What each replica loads, and since when.
        self._loading = {}

    def update(self, loading):
        """`loading` maps the ID of each replica to the agent it loads now, or to None
        once it is up. A replica that failed or is gone is left out: it started nothing."""
        now = time.monotonic()
        previous, self._loading = self._loading, {}
        for replica_id, agent in loading.items():
            loaded, since = previous.get(replica_id, (agent, now))
            if loaded != agent:
                if loaded in self.agents and loaded not in loading.values():
                    self.agents.remove(loaded)
                    logger.warning(SLOW_STARTED, loaded, now - since)
                since = now
            self._loading[replica_id] = (agent, since)
            if agent and agent not in self.agents and now - since >= SLOW_START_SECONDS:
                self.agents.add(agent)
                logger.warning(STILL_STARTING, agent, now - since)
