# CanyonOS model access

CanyonOS model access lets a workflow call models through CanyonOS's model gateway, an
OpenAI-compatible API at `https://app.canyonos.ai/gateway/v1`, with a CanyonOS model key
instead of a provider account and key of your own. Every call's tokens and cost are
recorded on its request, which the [dashboard](DASHBOARD.md) shows, and the model
gateway records the usage under the workflow group, workflow, agent, function and
request it came from.

**Estimated time:** a few minutes. On the CanyonOS platform, naming `CANYONOS_MODEL_KEY`
in `.env.example` is enough. Anywhere else, it is one model key and three lines in
`.env`.

## The three variables

A workflow reads three variables, and passes them to the OpenAI SDK:

| Variable             | What it holds                                                 |
| -------------------- | ------------------------------------------------------------- |
| `CANYONOS_MODEL_URL` | The model gateway's URL, `https://app.canyonos.ai/gateway/v1` |
| `CANYONOS_MODEL_KEY` | A CanyonOS model key, `sk-canyon-...`                         |
| `CANYONOS_MODEL_ID`  | The model to call, such as `deepseek-ai/DeepSeek-V4.1-Flash`  |

```python
import os

from openai import OpenAI

client = OpenAI(
    base_url=os.environ["CANYONOS_MODEL_URL"],
    api_key=os.environ["CANYONOS_MODEL_KEY"],
)
answer = client.chat.completions.create(
    model=os.environ["CANYONOS_MODEL_ID"],
    messages=[{"role": "user", "content": "Say hello in one short sentence."}],
)
```

The model gateway serves chat completions (`/chat/completions`, streamed or not) and the
model list (`/models`). Other OpenAI APIs, such as `/responses` and `/embeddings`, get a
`404`.

[`examples/model_access`](https://github.com/CanyonCodeCoreAI/canyonos/tree/main/examples/model_access)
is the smallest workflow that uses it: one agent, one call, and a `.env.example` with
the three variables.

## On the CanyonOS platform

When you deploy to Stage or Production on the CanyonOS platform (`canyonos-stage` and
`canyonos-prod`), from the web app at `app.canyonos.ai`, the desktop app or
`canyonos deploy` with that environment selected, the platform sets all three variables
for you. You make no key and fill in nothing.

What turns it on is the word `CANYONOS_MODEL_KEY` in a `.env` file of the workflow
folder, such as `.env.example`, in the commit you deploy. Only files directly in the
workflow folder whose name starts with `.env` count; the name in your code or in any
other file doesn't. The `.env.example` of the example has it:

```bash
CANYONOS_MODEL_URL=https://app.canyonos.ai/gateway/v1
CANYONOS_MODEL_KEY=
CANYONOS_MODEL_ID=
```

On each deploy of such a commit, the platform then:

- Sets `CANYONOS_MODEL_URL` to the model gateway, `CANYONOS_MODEL_ID` to the platform's
  default model, `deepseek-ai/DeepSeek-V4.1-Flash`, and `CANYONOS_MODEL_KEY` to a model
  key of your organization, in every environment of the workflow. Values you send
  under these names are dropped, and the Secrets step doesn't ask for them.
- Makes the key on the first deploy, named after the workflow, and reuses it on the
  next ones while it is usable. The key is never shown. It is revoked when the workflow
  is deleted.
- Refuses the deploy with a `403` unless you are an owner of the organization.

To call another model, name it in your code instead of reading `CANYONOS_MODEL_ID`; any
model on the [list](#models) works with the same key.

Only Stage and Production on the CanyonOS platform do this. Anywhere else, including an
environment you set up on your own machines, follow the next section.

## On your own machines

With only the open-source CLI, deploying locally with Docker, on EC2 or on Kubernetes,
you give the workflow the three variables yourself.

### 1. Get a model key

A model key belongs to an organization on the CanyonOS platform, so you need an account
at `app.canyonos.ai`, and only an owner of the organization can make one. Every account
has its own personal workspace, which it owns.

The web app's Models page lists and revokes keys, but doesn't make them yet. Make one
with the platform's API, with the access token of your `app.canyonos.ai` sign-in:

```bash
curl -X POST https://app.canyonos.ai/api/v1/model-keys/create \
  -H "Authorization: Bearer <access token>" \
  -H "Content-Type: application/json" \
  -d '{"name": "my-workflow"}'
```

| Field           | Required | What it does                                            |
| --------------- | -------- | ------------------------------------------------------- |
| `name`          | yes      | Your own label for the key, up to 60 characters         |
| `expiresInDays` | no       | `30`, `90` or `365`. Without it, the key never expires. |

The answer's `key` is the model key. It is shown only this once. Without an `X-Org-Id`
header the key belongs to your personal workspace; add `-H "X-Org-Id: <org id>"` for
another organization you own. Making keys is rate limited per organization.

### 2. Fill in `.env`

Put the three variables in the workflow's `.env`, next to its `.env.example`:

```bash
CANYONOS_MODEL_URL=https://app.canyonos.ai/gateway/v1
CANYONOS_MODEL_KEY=sk-canyon-...
CANYONOS_MODEL_ID=deepseek-ai/DeepSeek-V4.1-Flash
```

### 3. Deploy and send a request

Deploy as usual, for example `canyonos deploy <workflow folder>`, then send a request
with `canyonos query`. The model call shows on that request in the
[dashboard](DASHBOARD.md), with its tokens and cost.

CanyonOS passes `.env` to every replica. A change to `CANYONOS_MODEL_URL` takes a
redeploy.

Keep `.env` out of git. The same workflow folder, with `CANYONOS_MODEL_KEY` named in its
`.env.example`, also deploys to the CanyonOS platform unchanged: there the platform sets
the variables instead.

## Models

The models come from the model gateway's catalog. The web app's Models page lists them
with their prices in US dollars per million tokens, and marks two of them:

| Tier    | Model                             |
| ------- | --------------------------------- |
| Smarter | `moonshotai/Kimi-K3`              |
| Faster  | `deepseek-ai/DeepSeek-V4.1-Flash` |

Any model key can also list them, with the `id` to put in `CANYONOS_MODEL_ID`:

```bash
curl https://app.canyonos.ai/gateway/v1/models \
  -H "Authorization: Bearer $CANYONOS_MODEL_KEY"
```

## Where usage shows

| Where                          | What                                                                     |
| ------------------------------ | ------------------------------------------------------------------------ |
| The workflow group's dashboard | Each call's tokens and cost, on its request, like any other model call   |
| The web app's Models page      | The organization's model keys, and each call made with them and its cost |

The LLM Gateway in each agent's container catches the calls and adds the headers that
say where they come from; see
[LLM Gateway: CanyonOS model access](LLM_GATEWAY.md#canyonos-model-access). The limits
in `llms.yaml` apply to these calls like to any other.

## Errors your code may see

| What happened                                     | What your code gets                                |
| ------------------------------------------------- | -------------------------------------------------- |
| The key is missing, wrong, revoked or expired     | `401`, `"code": "invalid_api_key"`                 |
| The model isn't in the catalog                    | `404`, `The model <id> does not exist`             |
| Your organization has no credits left             | `429`, `"type": "insufficient_quota"`              |
| The model gateway or the model's provider is busy | `429` or `503`, with `retry-after` when it has one |
| The model's provider couldn't be reached          | `502`                                              |
