# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

# Asks OpenRouter for a long text, from the model's fastest provider. The call leaves
# through the LLM gateway, which sends it to the E2E suite's stand-in for OpenRouter.

import httpx

MODEL = "stand-in/any-model"


class WriterAgent(object):
    def __init__(self):
        self.tools = [self.write]

    def write(self, topic: str) -> dict:
        """A long text about the topic, and the provider that wrote it."""
        response = httpx.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={"Authorization": "Bearer not-a-real-key"},
            json={
                "model": MODEL,
                "provider": {"sort": "throughput"},
                "messages": [
                    {
                        "role": "user",
                        "content": f"ESSAY: write at length about {topic}.",
                    }
                ],
            },
            timeout=120,
        )
        response.raise_for_status()
        reply = response.json()
        return {
            "text": reply["choices"][0]["message"]["content"],
            "provider": reply["provider"],
        }
