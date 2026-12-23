# Model access

The smallest workflow that calls a model through CanyonOS model access: one agent,
`ModelAgent`, makes one chat completion with the OpenAI SDK, using only the three
`CANYONOS_MODEL_*` variables. There is no fallback, so a failed model call fails the
request.

```python
OpenAI(
    base_url=os.environ["CANYONOS_MODEL_URL"],
    api_key=os.environ["CANYONOS_MODEL_KEY"],
).chat.completions.create(model=os.environ["CANYONOS_MODEL_ID"], messages=[...])
```

The LLM gateway in the agent's container catches the call like any other model call:
its tokens and cost are recorded on the request, and the passthrough is told which
workflow group, workflow, agent, function and request the call comes from. See
[CanyonOS model access](../../docs/guides/LLM_GATEWAY.md#canyonos-model-access).

## What's in it

| File                                       | What it does                                                            |
| ------------------------------------------ | ----------------------------------------------------------------------- |
| `workflow_group.yaml`                      | Where the workflow group runs: on this machine.                         |
| `model_access/agents/model_agent.py`       | `ModelAgent.ask(query)`: sends `query` to the model, returns its answer |
| `model_access/config/workflow_config.yaml` | The agent, and the `endpoint` route that serves `ModelAgent.ask`        |
| `model_access/.env.example`                | The three variables the agent reads                                     |

## Run it

From this folder, copy `model_access/.env.example` to `model_access/.env` and fill
in the key and the model, then deploy and test:

```bash
canyonos deploy model_access --api-key <your api key>
canyonos query "Say hello in one short sentence."
```

The answer is the model's. The request's tokens and cost show in the
[dashboard](../../docs/guides/DASHBOARD.md).
