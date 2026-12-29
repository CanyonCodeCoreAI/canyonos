# RAG judge

Scores one RAG answer on four RAGAS-style metrics, with every model call served
through OpenRouter. It is the test case for CanyonOS choosing OpenRouter providers:
most of its calls finish long before the slowest one, so they can go to cheaper,
slower providers without the request taking longer.

## How it works

```
POST /<workflow_id>  {"query": "0"}

  FaithfulnessAgent.check   two model calls in a row     the slow one ──┐
  RelevancyAgent.check      one model call                              │
  PrecisionAgent.check      one model call per chunk  ── FAN-OUT ───────┤
  RecallAgent.check         one model call                              │
            └──────────────────────── barrier ─────────────────────────┘
  the four scores, the request's cost, and who served each call
```

`Workflow.main` sends every metric call at once and waits for all of them, so a
request takes as long as its slowest metric. That is faithfulness in nearly every
request: it makes two calls and writes the most. A precision verdict is one short
line and is done in a quarter of the time.

Every call asks OpenRouter for the model's fastest provider (`provider.sort:
throughput`). That is the baseline. With the provider router running, CanyonOS
watches which calls finish early and has the LLM gateway send those to the
cheapest provider that still finishes before faithfulness does.
Nothing in the judge's code changes or knows.

`query` is the index of a built-in sample (`0`, `1`, `2`), or a JSON object with
`question`, `chunks`, `answer` and `reference`.

## What's in it

| File                                     | What it does                                              |
| ---------------------------------------- | --------------------------------------------------------- |
| `rag_judge/agents/workflow.py`           | `Workflow.main(query)`: the fan-out, the scores, the cost |
| `rag_judge/agents/faithfulness_agent.py` | Statements, then verdicts: two model calls                |
| `rag_judge/agents/relevancy_agent.py`    | The questions the answer would answer                     |
| `rag_judge/agents/precision_agent.py`    | One verdict per retrieved chunk                           |
| `rag_judge/agents/recall_agent.py`       | Which reference sentences the chunks support              |
| `rag_judge/agents/llm.py`                | The one OpenRouter call: provider, seconds, cost          |
| `rag_judge/agents/samples.py`            | Three answers to judge                                    |
| `rag_judge/config/workflow_config.yaml`  | The agents and the endpoint                               |

Answer relevancy compares the generated questions with the real one by word
overlap. RAGAS uses embeddings for that step; it is not a chat call, so it has no
part in which provider serves what.

## Run the demo without an OpenRouter key

The judge's OpenRouter calls can go to a stand-in that plays five providers of
DeepSeek V4 Pro, each with a price and a speed. CanyonOS itself runs for real:
replicas, the LLM gateway, the Global Controller.

It needs a CanyonOS build that chooses OpenRouter providers (the
`canyonos-provider-router` branch of canyonos-internal), and Docker.

1. Start the stand-in, from the canyonos-internal checkout:

   ```bash
   python3 tests/e2e/fake_openrouter.py --port 8900 --jitter 0.1 \
     --providers ~/Work/workflows/provider-routing/demo/providers.json \
     --replies ~/Work/workflows/provider-routing/demo/replies.json
   ```

2. Point the judge at it, in `rag_judge/rag_judge/.env`:

   ```
   OPENROUTER_API_KEY=not-needed
   LLM_UPSTREAM_OVERRIDES=openrouter.ai=http://host.docker.internal:8900
   ```

   and at the provider router, in `rag_judge/rag_judge/config/workflow_config.yaml`,
   at an address both this machine and the judge's containers reach, such as its
   network address:

   ```yaml
   router: http://<this machine's address>:8090
   ```

3. Start the provider router against the stand-in, from the canyonos-internal
   checkout. It runs as a process here, so it reaches the CanyonOS API on 127.0.0.1:

   ```bash
   OPENROUTER_URL=http://127.0.0.1:8900 python3 packages/provider-router/router.py
   ```

4. Deploy the judge. It registers with the router, and prints the endpoint's
   address and the workflow's ID:

   ```bash
   canyonos deploy rag_judge
   ```

5. Run the demo with what the deploy printed:

   ```bash
   python3 provider-routing/demo.py --endpoint http://127.0.0.1:8080 \
     --workflow-id <workflow_id> --api-key <your api key>
   ```

The demo sends 20 requests before anything is chosen, waits for the router to
choose, sends 30 more, and prints both: p50 and p90 latency, cost, and who served
each metric's calls. It takes about ten minutes, since a request takes about seven
seconds. The router starts choosing after its 20th finished request, so restart it
before each demo.

### Where the stand-in's numbers come from

`provider-routing/demo/providers.json` holds five providers of
`deepseek/deepseek-v4-pro`. Prices are from OpenRouter's endpoint list on
2026-11-20. Speeds are Artificial Analysis measurements for 1,000-token prompts
(`provider-routing/data/aa_provider_speeds_2026-11-15.csv`); Azure's is from its
entry for the model's earlier version. The demo shows what the choice does if the
providers perform as listed. What they do on a given day needs a run with a key.

## Run it against OpenRouter

Leave `LLM_UPSTREAM_OVERRIDES` out of `.env` and put in a real
`OPENROUTER_API_KEY`. The judge then runs for real, with every call on the fastest
provider. The provider choice stays off in practice: it reads each provider's
speed from OpenRouter's endpoint list, and OpenRouter left those fields empty for
every provider when checked on 2026-11-20.
