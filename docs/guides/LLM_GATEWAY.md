# LLM Gateway

Every model call an agent makes goes through the LLM Gateway inside the agent's
container. With no setup, every agent can call every model, and the gateway records each
call's tokens and cost on its request, which the [dashboard](DASHBOARD.md) shows. That
record needs calls sent with httpx, as the OpenAI and Anthropic SDKs do, or boto3; see
[Code that bypasses the gateway](#code-that-bypasses-the-gateway). How the gateway is
built is in [LLM Gateway architecture](../architecture/LLM_GATEWAY.md).

**Estimated time:** a few minutes. Allowing or capping a model is one entry in
`llms.yaml` and one `canyonos sync`; see
[Change the limits while the workflow runs](#change-the-limits-while-the-workflow-runs).

On each call, the gateway also applies these settings:

| Set in                | What the gateway does                                                        | See                                                   |
| --------------------- | ---------------------------------------------------------------------------- | ----------------------------------------------------- |
| `llms.yaml`           | Refuses the call when the file doesn't allow it                              | [What gets refused](#what-gets-refused)               |
| `prompts.yaml`        | Puts in the live system prompt, when the file has one for the agent function | [Prompt management](PROMPTS.md)                       |
| A `switch_model` rule | Sends the call to another model once the agent's spend passes the rule       | [Switching model on spend](#switching-model-on-spend) |
| `router:`             | Asks your router for the call's model and, for OpenRouter, its provider      | [Router](WORKFLOW_CONFIG.md#router)                   |

## Define the limits in a file

Create `llms.yaml` in the workflow's `config` folder, or in its copy in the workflow
group's record once the workflow is deployed (see [Configure](CONFIGURE.md)). Each
entry names a model and the agents allowed to use it:

```yaml
haiku:
  model_id: us.anthropic.claude-haiku-4-5-20251001-v1:0
  max_tokens: 1024
  agents:
    IntentAgent: 0.01
    AdvisorAgent:
```

| Key          | Required                | What it does                                                                                                                                                                                                                             |
| ------------ | ----------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| entry name   | yes                     | Your own label for the model, such as `haiku`. It shows in refusal messages.                                                                                                                                                             |
| `model_id`   | yes                     | The model ID your code sends to the provider. An entry without one is ignored.                                                                                                                                                           |
| `max_tokens` | when an agent is capped | The output tokens to assume when a call doesn't set its own limit                                                                                                                                                                        |
| `agents`     | no                      | The agents allowed to call this model, each with the most one call may cost, in US dollars. An empty value, like `AdvisorAgent` above, means no cap. Leave `agents` out to let every agent of this workflow call the model; an empty `agents:` lets none. |
| `max_cost_per_request` | no | A top-level key, not an entry: the default `_context.max_cost` of a request to this workflow, in US dollars ([Runtime contract](RUNTIME_CONTRACT.md)). A deploy sets it only when the dashboard's Budget page has none for the workflow. |
| `on_max_cost` | no | A top-level key, not an entry: what a request does before an LLM call that might take it past its max cost: `stop` refuses the call, `ask` (the default) asks the person who sent it, where each yes lets it spend its own max cost again past its cost so far plus the most that call can cost, `{ask: <USD>}` asks the same with that amount instead, and `{switch_model: <model id>}` sends that call and the ones after it to that model with no further cap. A deploy sets it only when the Budget page has none for the workflow, and fails on any other value. |

`model_id` is matched without a Bedrock region prefix (`us.`, `eu.`, `apac.` and the
like) or an ARN around it, so `us.anthropic.claude-haiku-4-5-20251001-v1:0` also matches
calls to `anthropic.claude-haiku-4-5-20251001-v1:0`.

`canyonos deploy` fails when `llms.yaml` isn't valid YAML, when `agents` isn't a
mapping, when an entry with a cap has no positive `max_tokens` or a cap that isn't a
number, or when `max_cost_per_request` isn't a positive number. It also fails when two workflows of a workflow group set an entry of the same name
differently, or give one model two entry names. A typo in a `model_id` is not caught:
real calls don't match the entry, so they run with no cap.

### What gets refused

For each call, the gateway looks up the model by its `model_id`:

| Case                                                                                      | Result  |
| ----------------------------------------------------------------------------------------- | ------- |
| The model isn't in `llms.yaml`, or this workflow's entry has no `agents`                  | Allowed |
| The agent isn't in the model's `agents`                                                   | Refused |
| The agent has no cap on the model                                                         | Allowed |
| The call could cost more than the agent's cap                                             | Refused |
| The agent has a cap, and there is no price for the model at the provider serving the call | Refused |
| The agent has a cap, and the request body isn't a JSON object                             | Refused |

A refused call never reaches the provider. The agent gets a `403` with the reason, which
the OpenAI, Anthropic and AWS clients all show as an error. Until the gateway has read
`llms.yaml` once after it starts, it refuses every call.

### How cost is checked

The gateway checks a call's cost before sending it, so it uses the most the call could
cost. A call is refused when that cost is over the cap, even if the real answer would
have been shorter.

| Part   | Tokens counted                                                                                                                                                                                                                                                 |
| ------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Input  | The size of the request, at 4 bytes per token                                                                                                                                                                                                                  |
| Output | The output-token limit the call sets (`max_tokens`, `max_completion_tokens`, `max_output_tokens`, or Bedrock Converse's `inferenceConfig.maxTokens`), or the entry's `max_tokens` if it sets none. A call that asks for several answers (`n`) counts each one. |

## Change the limits while the workflow runs

Edit `llms.yaml` in the workflow group's record and run
`canyonos sync <workflow folder>...` (on Kubernetes, `canyonos deploy`). Each gateway picks up the changed file within 5 seconds.

## Model prices

Prices come from CanyonOS's own price list, used both to check caps and to report spend
on the dashboard. A model with no price shows as costing $0 on the dashboard, and a
capped call to it is refused.

When the Global Controller starts, it downloads LiteLLM's current prices once, and
OpenRouter's price for each model and for each provider OpenRouter sends it to (waiting
at most 15 seconds for the provider lists). It adds them to its copy of the list; where
both list a model, LiteLLM's price wins. It publishes them to each machine's Redis, and
each replica adds them to its copy as soon as they are there, within a few seconds when
it started first, as it can on Kubernetes. If the download fails, everything uses
CanyonOS's list alone.

Hosted models that several providers serve, such as Llama or GLM, have a different price
at each provider. A call to a known provider host uses that provider's price; a call to
any other host uses the model's plain price. The known hosts are OpenAI, Anthropic,
OpenRouter, Azure OpenAI (any `*.openai.azure.com`), Together, Fireworks, Baseten, xAI,
Moonshot, DeepInfra, Groq, Mistral, Cerebras, DeepSeek, Gemini, Vercel AI Gateway,
Perplexity, SambaNova, Hyperbolic, Z.ai and Lambda. The current list is `LLM_HOSTS` in
[`pricing.py`](https://github.com/CanyonCodeCoreAI/canyonos/blob/main/packages/core/canyonos_core/llm_gateway/pricing.py).
An OpenRouter call is priced at what the provider that answered it charges, as
OpenRouter's reply names it, else at OpenRouter's price for the model. A cap is checked
before the call, at OpenRouter's price.

The host of `CANYONOS_MODEL_URL` is one more, priced as Baseten; see
[CanyonOS model access](#canyonos-model-access).

## Switching model on spend

When an agent's spend passes a `switch_model` rule (see
[Policy](RUNTIME_CONTRACT.md#policy)), the gateway sends each of that agent's calls to
the rule's model instead, within a few seconds. A `deny` rule is not applied here: the
Local Controller refuses those calls before they run.

The gateway rewrites the model the call names and nothing else, so:

- The new model must be served by the same provider: the call still goes to the same
  host with the same keys.
- On Bedrock, `converse` and `converse-stream` work with any model, while `invoke` and
  `invoke-with-response-stream` only switch within a model family, because each family
  has its own request body.

The switched call is then checked against `llms.yaml` like any other, so the new model
must be allowed for the agent.

A workflow's [router](WORKFLOW_CONFIG.md#router) switches models the same way, with the
same limits. A model a max cost or spend rule switched the call to wins over the
router's.

## CanyonOS model access

A workflow can call models through CanyonOS's model gateway, with a CanyonOS model key
and the `CANYONOS_MODEL_URL`, `CANYONOS_MODEL_KEY` and `CANYONOS_MODEL_ID` variables,
instead of a provider of its own. How to set it up, on the CanyonOS platform or
anywhere else, is in [CanyonOS model access](MODEL_ACCESS.md). This section covers what
the LLM Gateway does with those calls.

The gateway reads `CANYONOS_MODEL_URL` when it starts. Its host is then read like a
known LLM host, and a model call under the URL's path, such as
`/gateway/v1/chat/completions`, has its tokens and cost recorded on its request,
priced as Baseten's, which serves the model gateway's models. A call to the same host
outside that path, such as `/api/v1/chat/completions`, is another API: it goes to the
host unchanged, unrecorded and without the headers below. A URL with no path counts
every path of its host. A change to the variable takes a redeploy.

Calls under that path also carry where in the workflow group they come from, so the
model gateway can record the usage under them. The gateway sets these headers on them,
over any the agent's code sent:

| Header                      | Value                                    |
| --------------------------- | ---------------------------------------- |
| `x-canyonos-workflow-group` | The workflow group's `workflow_group_id` |
| `x-canyonos-workflow`       | The calling workflow's `workflow_id`     |
| `x-canyonos-agent`          | The calling agent, `<workflow>.<agent>`  |
| `x-canyonos-function`       | The agent function making the call       |
| `x-canyonos-request-id`     | The request the call belongs to          |

A header is left out when the gateway doesn't know its value, for example the workflow
ids before the Global Controller has published them. The agent named is always one the
replica runs, whatever the agent's code sends. No other host gets the workflow group
or workflow headers. Without `CANYONOS_MODEL_URL`, nothing changes: a call to the
model gateway is an HTTPS call to an unknown host, and passes through still encrypted
and unrecorded.

## Which calls go through it

The gateway runs in every replica, on `127.0.0.1:8081`, with a proxy on
`127.0.0.1:8082`, the same on Docker, EC2 and Kubernetes. There is no gateway on your
machine and none shared between containers. On the host, `8081` is the local dashboard
by default, so pointing an SDK at `host.docker.internal:8081` reaches the dashboard, not
a gateway.

**OpenAI-format and Anthropic calls** need no setup. CanyonOS sets `HTTP_PROXY` and
`HTTPS_PROXY` on every container, so every HTTP(S) call, from any process, leaves
through the gateway's proxy. The proxy hands the gateway any `POST` whose JSON body
names a `model` and whose path ends in `/chat/completions`, `/completions`,
`/embeddings`, `/responses`, `/responses/input_tokens`, `/messages` or
`/messages/count_tokens`, whatever host and base URL your code set. Every other call
passes through untouched.

That covers OpenAI, Azure OpenAI, Gemini, Groq, Together, Fireworks, OpenRouter,
Baseten, vLLM, Ollama, any other OpenAI-compatible API and Anthropic, through any client
that reads the proxy variables. Plain HTTP is always read. HTTPS is read only to the
known hosts listed under [Model prices](#model-prices) and the host of
`CANYONOS_MODEL_URL`; to any other host it passes through still encrypted.

For those known hosts, the proxy answers with its own certificates, signed by a
certificate authority it creates when the container starts. `SSL_CERT_FILE`,
`REQUESTS_CA_BUNDLE` and `AWS_CA_BUNDLE` point clients at a file that trusts it, the
public certificate authorities and any `CANYONOS_CA_FILE` names; see
[Behind a company network](#behind-a-company-network).

Your own CA still counts: when your `.env` sets one of those variables, for a service
signed by your company's CA, the proxy adds that file's certificates to its file instead
of dropping them. Keep the file in the workflow folder and give its path from there, such
as `certs/company-ca.pem`; in a container, `/app/certs/company-ca.pem` works too. A missing
file, or a certificate in it that can't be read, is left out, and the replica's log names
the file.

**Bedrock calls** reach the gateway through `AWS_ENDPOINT_URL_BEDROCK_RUNTIME`, which
CanyonOS sets to `http://127.0.0.1:8081/bedrock` on every container. boto3 reads it, and
a value in your `.env` can't override it. The gateway supports `invoke`, `converse`,
`invoke-with-response-stream` and `converse-stream`. Bedrock is available only in an
image that can import `boto3`, so the entry's `requirements` must list `boto3`, or a
package the check knows installs it, such as `langchain-aws`. `canyonos validate` and
`canyonos deploy` refuse an agent that calls Bedrock without one
([`CANYON-REQUIREMENT-BEDROCK`](IMAGES_AND_DEPENDENCIES.md#what-canyonos-validate-checks)).

The gateway does not convert between providers: the request body, model ID and response
parsing stay as your code wrote them. Streamed responses are relayed chunk by chunk as
they arrive.

## What goes in `.env`

| Calls                       | Credentials                                                                                                                                                                                                                                                                                                       |
| --------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| OpenAI-format and Anthropic | Your code's own key. The gateway passes `Authorization` and `x-api-key` through unchanged, so put the provider's key (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `BASETEN_API_KEY`, ...) wherever your code reads it from.                                                                                            |
| Bedrock                     | The gateway's: it uses the usual AWS credentials from the container environment, which reach the container through the workflow's `.env`. `botocore` signs requests even when the endpoint is overridden, so a caller may need placeholder AWS credentials; the gateway re-issues the call upstream with its own.  |

## Behind a company network

Two lines in the workflow's `.env` let its agents work on a network that inspects TLS
or lets traffic out only through a company proxy:

```bash
CANYONOS_CA_FILE=certs/company-ca.pem
CANYONOS_UPSTREAM_PROXY=http://user:password@proxy.example.com:3128
```

| Variable                  | What it does                                                                                                                                                                                                                                                                                                                                                                  |
| ------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `CANYONOS_CA_FILE`        | A PEM file of one or more certificate authorities, such as the one your company's proxy signs with. A relative path is from the workflow root, so put the file in the workflow, outside its root `config/` folder and any hidden folder, and it reaches the image. Its certificates are added to the bundle the gateway writes, beside the public ones and the gateway's own. |
| `CANYONOS_UPSTREAM_PROXY` | An `http://` or `https://` proxy, with `user:password@` when it needs them. The gateway sends its own calls through it, and its proxy every call it passes on. With `deploy_mode: toy` on Docker, the replica's package install goes through it too.                                                                                                                          |

The certificates in `CANYONOS_CA_FILE` are trusted by the agent's clients, through
`SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE` and `AWS_CA_BUNDLE`, by the gateway's own calls
and by its proxy. They never replace the gateway's certificate authority, so model calls
are still caught. A file that is missing or holds no PEM certificate stops the replica,
with the reason in its log.

With `CANYONOS_UPSTREAM_PROXY` set, the gateway stays the only way out: agents still
send their calls to the gateway's proxy, and only the gateway talks to yours. Every
call it sends leaves through your proxy, calls to internal hosts and to the workflow's
[router](WORKFLOW_CONFIG.md#router) included; only `127.0.0.1`, `localhost` and the
cloud metadata addresses are reached directly. Calls between agents and to the
workflow group's Redis don't use HTTP proxies.

Don't set `HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY` or `ALL_PROXY`, in any case, in
`.env`: CanyonOS leaves them out of what it hands the replicas, as they would send calls
around the gateway. On Kubernetes, that is true of the Secret CanyonOS makes from
`.env`; a Secret you name yourself with `envSecret` reaches the agents as it is, so
leave them out of it.

Both lines are read when a replica starts, so a change takes a redeploy.

## Code that bypasses the gateway

A client that ignores the proxy variables, such as an `aiohttp.ClientSession` without
`trust_env=True`, goes straight to the provider. Grep for `aiohttp` in the source to
find those. In the code under the workflow folder, the fix for aiohttp is to let it read
them:

```python
aiohttp.ClientSession(trust_env=True)
```

That call then goes through the gateway and its limits in `llms.yaml`, but its tokens
and cost aren't recorded on the request, and it gets no prompt from `prompts.yaml`. Only
calls sent with httpx (the OpenAI and Anthropic SDKs) or with boto3's default session,
such as `boto3.client("bedrock-runtime")`, carry what ties them to a request. A client
made from your own `boto3.Session()` doesn't.

A client that pins certificates, sends a client certificate (mTLS) or uses its own CA
bundle for an LLM host fails instead, since the proxy answers with its own certificate.

## Confirm the route

A replica's boot log prints `Started LLM gateway on 127.0.0.1:8081 (PID: n)`. The
gateway then logs every call it forwards, with the logger name `llm_gateway`, an arrow,
the provider, the method and path, and the model:

```bash
docker logs <container> 2>&1 | grep 'llm_gateway: [→←]'
```

A completed request with no such line went to the provider directly.

`curl http://127.0.0.1:8081/healthz` from inside the container returns the registered
providers. It says nothing about whether the upstream key is valid.

## Errors your code may see

| What happened                                                          | What your code gets                                                                 |
| ---------------------------------------------------------------------- | ----------------------------------------------------------------------------------- |
| `llms.yaml` refused the call                                           | `403` with the reason                                                               |
| The provider answered with an error                                    | Its status and body, unchanged. A Bedrock error is rebuilt as JSON with its status. |
| The provider didn't connect within 10 seconds, or sent nothing for 600 | `504`, with `"type": "gateway_error"`                                               |
| The provider couldn't be reached, or the gateway failed                | `502`, with `"type": "gateway_error"`                                               |
| A Bedrock request body that isn't valid JSON                           | `400`                                                                               |
| The provider failed in the middle of a stream                          | The connection is closed, so your client sees an error, not a truncated answer      |
| A background-mode Responses call (`GET .../responses/{id}`)            | The provider's answer, but no tokens are recorded                                   |

## Network limits

Every HTTP(S) call from an agent container, except to `127.0.0.1`, `localhost` and the
cloud metadata addresses, goes through the gateway's proxy on `127.0.0.1:8082`. That
means:

- A company proxy goes in `CANYONOS_UPSTREAM_PROXY`, not in the proxy variables; see
  [Behind a company network](#behind-a-company-network). With it set, every call the
  gateway sends goes through that proxy, internal hosts included: there is no list of
  hosts to reach directly.
- Clients that skip the proxy or pin certificates aren't recorded or fail; see
  [Code that bypasses the gateway](#code-that-bypasses-the-gateway).
- HTTPS LLM calls to a host the proxy doesn't know, such as a self-hosted vLLM behind
  HTTPS, aren't caught. Plain-HTTP servers are.
- The app can't listen on ports `8081` and `8082`: the gateway and its proxy use them.
- A stopped gateway makes all outbound calls fail, not just LLM calls.
- Large downloads go through the same proxy as LLM calls, so they can slow each other
  down.
- Some OpenAI-compatible APIs reject streamed calls. The gateway adds `stream_options`
  to every streamed completion to read token usage (except to Mistral, which sends it
  anyway), and strict APIs refuse it, for example Azure OpenAI before api-version
  `2024-09-01-preview`. When your call didn't ask for usage, the gateway removes the
  usage chunk, so your code sees the stream it would without the gateway.
- Building an agent image needs network access, to download Python 3.12 and mitmproxy
  for the gateway.
