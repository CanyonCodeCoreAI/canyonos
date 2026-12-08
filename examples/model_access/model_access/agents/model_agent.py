# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

# Calls a model through CanyonOS model access, with the OpenAI SDK and the three
# CANYONOS_MODEL_* variables. A failed call fails the request: there is no fallback.
# The class name must match the agent's 'name' in config/workflow_config.yaml.

import os

from openai import OpenAI


class ModelAgent(object):
    def __init__(self):
        self.tools = [self.ask]
        self.model_id = os.environ["CANYONOS_MODEL_ID"]
        self._client = OpenAI(
            base_url=os.environ["CANYONOS_MODEL_URL"],
            api_key=os.environ["CANYONOS_MODEL_KEY"],
        )

    def ask(self, query: str) -> str:
        """Send the query to the model and return its answer."""
        response = self._client.chat.completions.create(
            model=self.model_id,
            messages=[{"role": "user", "content": query}],
        )
        answer = response.choices[0].message.content
        if not answer:
            raise ValueError("ModelAgent: the model returned no answer.")
        return answer
