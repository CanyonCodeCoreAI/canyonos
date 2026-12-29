# LLM Gateway

The LLM Gateway is a process inside every agent replica that sits between the agent code and the model providers.

The agent code doesn't know it is there. The replica's environment points the SDKs at it, so CanyonOS sees and controls every model call without a change to the agent. For each call, it:

1. Intercepts the agent's OpenAI-format, Anthropic and Bedrock calls.
2. Applies the live prompt, any model switch from a spend rule, and the `llms.yaml` allow-list and cost cap.
3. Forwards the call to the provider, streaming included.
4. Records the call's model and tokens on the future that made it.

What a user configures is in [LLM Gateway](../guides/LLM_GATEWAY.md). This page is how it is built.

## Code

All under `packages/core/canyonos_core/llm_gateway/`:

| Module                          | Role                                                              |
| ------------------------------- | ----------------------------------------------------------------- |
| `__main__.py`, `config.py`      | Entry point, and settings from the environment                    |
| `app.py`                        | The Flask app: `GET /healthz` and `/<provider>/<path>`            |
| `core.py`                       | `proxy_request`, the per-call path                                |
| `providers/`                    | One forwarder per API: OpenAI-format, Anthropic, Bedrock          |
| `routing.py`                    | The 5-second config refresh, workflow ids included, and the allow-list and cap decision |
| `llms.py`                       | Loads `llms:config`                                               |
| `pricing.py`, `llm_prices.json` | `LLM_HOSTS`, `CANYONOS_MODEL_URL`'s host, prices and call cost    |
| `prompts.py`                    | The live prompt version per `<workflow>.<agent>.<function>`       |
| `hooks.py`                      | Usage extraction, and the telemetry each response writes to Redis |
| `budget.py`                     | Each request's budget: reserving a call's worst case, settling it |
| `ledger.py`                     | Writes kept while Redis is out, and counts of calls with missing cost |
| `proxy.py`                      | The mitmproxy addon on `127.0.0.1:8082` that catches LLM calls    |

Pieces that live elsewhere, under `packages/core/canyonos_core/` unless noted:

| Path                                                   | Role                                                             |
| ------------------------------------------------------ | ---------------------------------------------------------------- |
| `controller/local_controller.py`                       | Starts the gateway, waits for `/healthz`, restarts it            |
| `controller/gateway_headers.py`                        | Adds the future and function headers in the agent's process      |
| `controller/governance.py`                             | The spend rule's model switch                                    |
| `reconciler/providers/shared_utils/llm_gateway_env.py` | The environment that routes the container's calls to the gateway |
| `packages/operator/internal/builders/agent.go`         | The same environment, for Kubernetes                             |
| `agent_base/Dockerfile`                                | The gateway's own venv, in the base of every agent image         |
| `controller/utils/otel_writer.py`                      | Prices calls for the CanyonOS API's database                     |

## Where it runs

```mermaid
flowchart LR
    subgraph Replica["agent replica container"]
        Agent["agent code"]
        LC["Local Controller"]
        GW["LLM Gateway :8081"]
        Proxy["proxy :8082"]
    end
    Redis["machine Redis"]
    Providers["model providers"]
    LC -->|starts| GW
    Agent -->|Bedrock calls| GW
    Agent -->|other HTTP calls| Proxy
    Proxy -->|LLM calls| GW
    GW -->|tokens, config| Redis
    GW -->|the real call| Providers
```

- The Local Controller starts the gateway before it loads the agent, and waits up to 60 seconds for `/healthz`.
- The gateway has its own venv, `/opt/canyonos-gateway`, so the agent's dependencies stay untouched.
- Every supported call goes through it, with no fallback to a direct call.
- If it exits, the Local Controller restarts it. After 3 restarts in a row it fails the replica, which is replaced. A gateway that ran 10 minutes before exiting starts the count over.

### How calls reach it

The agent is never told about the gateway. The container's environment sends its calls there:

1. Whatever launches the replica sets the variables: `llm_gateway_env.py` on Docker, EC2 and venv, `agent.go` in the operator.
2. `AWS_ENDPOINT_URL_BEDROCK_RUNTIME` points at `http://127.0.0.1:8081/bedrock`, so boto3 sends Bedrock calls straight to the gateway.
3. `HTTP_PROXY` and `HTTPS_PROXY` point at `http://127.0.0.1:8082`, so every other HTTP(S) call goes to the proxy. They are uppercase only, so gRPC between controllers skips it.
4. `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE` and `AWS_CA_BUNDLE` point at a bundle the proxy writes: certifi's roots, the certificates in the PEM file `CANYONOS_CA_FILE` names, if any, those of the app's own CA bundles, and its own CA. Clients then trust the proxy's certificates. A value the workflow's `.env` gives one of the three reaches the replica as `CANYONOS_APP_<name>`, and the proxy adds that file's certificates to the bundle (`app_certificates` in `proxy.py`), leaving out a file or certificate it can't read with a warning naming the file. The proxy checks the hosts it decrypts against the same roots, without its own CA (`roots.pem` beside the bundle).
5. The proxy decrypts only hosts in `LLM_HOSTS`, which includes the host of `CANYONOS_MODEL_URL` when the container sets it. A `POST` to an OpenAI-format or Anthropic path with a string `model` in its JSON body goes to the gateway. Everything else goes to its host unchanged.
6. `NO_PROXY` keeps localhost and the cloud metadata addresses direct, so boto3 still gets its credentials.
7. None of the proxy variables (`HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY`, `ALL_PROXY`, in any case) reaches a replica from `.env`: `env_file.workflow_env_file_args` hands Docker and EC2 a copy without them, and venv and the Kubernetes Secret leave them out (`env_file.is_proxy_variable`). Most clients read the lowercase ones before the uppercase ones CanyonOS sets.

### Through a company proxy

`CANYONOS_UPSTREAM_PROXY`, from the workflow's `.env`, names a proxy the gateway's traffic leaves through:

- The gateway sets `HTTP_PROXY` and `HTTPS_PROXY` in its own process to it, before it makes its provider clients, so its calls to providers, Bedrock and the workflow's router go through it. The Local Controller removed the ones naming the gateway's own proxy from the gateway's environment.
- mitmproxy runs in `upstream:` mode, so every connection it makes goes through it: a `CONNECT` for HTTPS, absolute-form for plain HTTP. Credentials in the URL become `upstream_auth`.
- A call the proxy hands the gateway gets a new, direct connection to `127.0.0.1:8081`, in origin form and without `Proxy-Authorization`; the client's next call on the same connection still goes upstream.

Agents never see the upstream proxy in their proxy variables, so every call still passes the gateway first. There is no list of hosts that skip it.

Calls that miss all of this reach the provider directly. The user guide lists them in [Code that bypasses the gateway](../guides/LLM_GATEWAY.md#code-that-bypasses-the-gateway).

The gateway speaks three provider APIs: OpenAI-format (any host in `LLM_HOSTS`), Anthropic, and Bedrock (when boto3 is installed).

### CanyonOS model access

How a workflow sets it up is in [CanyonOS model access](../guides/MODEL_ACCESS.md).

`pricing.py` reads `CANYONOS_MODEL_URL` from the container's environment once, at import: its host into `MODEL_ACCESS_HOST`, which it adds to `LLM_HOSTS` with the `baseten` price prefix, and its path, without a trailing `/`, into `MODEL_ACCESS_PATH`. With the variable unset, `LLM_HOSTS` is unchanged.

The host serves other APIs too (`app.canyonos.ai` serves `/api/*` and `/guard/*`), so the proxy decrypts every call to it but hands the gateway only those under `MODEL_ACCESS_PATH` (`pricing.is_model_access`). mitmproxy sends any other call to the host itself, unchanged: the gateway never records, prices or attributes it. An empty path counts every path.

`core.proxy_request` adds five headers to a call forwarded to that host under that path, and to no other, over the caller's own of the same names:

| Header                      | Source                                                                     |
| --------------------------- | -------------------------------------------------------------------------- |
| `x-canyonos-workflow-group` | `workflow_group_id` in `controller:identity`                               |
| `x-canyonos-workflow`       | The `workflow_id` `controller:identity` gives the calling agent's workflow |
| `x-canyonos-agent`          | The calling agent as the gateway resolved it: one the replica runs         |
| `x-canyonos-function`       | The caller's `x-canyonos-function`                                         |
| `x-canyonos-request-id`     | The caller's `x-canyonos-request-id`                                       |

The Global Controller writes `controller:identity` to every machine Redis on each deploy. `routing.refresh` reads it with the rest of the config, every 5 seconds. A header whose value is unknown is left out. Bedrock calls never get them: the gateway re-issues those through its own boto3 client.

## Request path

```mermaid
flowchart TB
    SDK["agent SDK call"] -->|Bedrock endpoint var| GW
    SDK -->|HTTPS_PROXY| Proxy["proxy"]
    Proxy -->|LLM call| GW["gateway app"]
    Proxy -->|anything else| Host["its host"]
    GW --> Switch["switch model"]
    Switch --> Prompt["apply prompt"]
    Prompt --> Route{"allowed and under cap?"}
    Route -->|no| Deny["403"]
    Route -->|yes| Provider["forward to provider"]
    Provider --> Hooks["record usage"]
    Hooks --> Back["response to agent"]
```

- A refused call gets a `403` that the OpenAI, Anthropic and boto3 clients all surface with the reason.
- A provider timeout answers `504`. Any other failure answers `502`.
- Streams are relayed chunk by chunk. Usage is recorded when the stream ends.

## Policy and prices

The Global Controller publishes `config/llms.yaml` to `llms:config` in every machine Redis. Every 5 seconds the gateway reloads it, and keeps the last good copy if a load fails.

The policy is an allow-list of agents per model, plus an optional cost cap. A capped call is refused when its worst-case cost is over the cap. Prices come from `llm_prices.json` plus LiteLLM's and OpenRouter's current prices, which the Global Controller publishes to `llm_prices:models`. An OpenRouter call is priced at what the provider that answered charges, else at OpenRouter's price for the model. The rules a user writes are in [LLM Gateway](../guides/LLM_GATEWAY.md).

Spend rules can switch a model. The gateway evaluates them itself (`governance.model_for`) and rewrites the call's model before the policy check, so the switched model is the one checked and recorded.

## Prompts

A prompt is a live version per `<workflow>.<agent>.<function>`. The gateway swaps the system prompt in flight, so agent code never holds it.

- The source is each workflow's `config/prompts.yaml`. The Global Controller stores them as `prompts:yaml`, each prompt keyed `<workflow>.<agent>.<function>`, and seeds `prompts:config` from it only when that key is empty.
- The CanyonOS API stores versions and the live flag in Postgres, and writes each prompt's live version to `prompts:config`.
- On each poll, the Global Controller copies `prompts:config` to the other machines' Redis.
- The gateway reloads `prompts:config` every 5 seconds.
- The Local Controller sets the current agent and function before running it, so `gateway_headers` adds `x-canyonos-agent` and `x-canyonos-function` to the call. The gateway looks up `<workflow>.<agent>.<function>` and puts the live text where that provider takes its system prompt.

The rules a user sees are in [Prompt management](../guides/PROMPTS.md).

## Telemetry

The gateway ties each call to the future that made it:

- At startup the Local Controller installs `gateway_headers`. It adds `x-canyonos-future-id`, `x-canyonos-agent`, `x-canyonos-function` and `x-canyonos-request-id` to every LLM call from the agent's process. The gateway passes them on to the provider with the caller's other headers.
- The gateway takes the calling agent from `x-canyonos-agent` only when the replica runs that agent, which is how a toy bundle's agents keep their own rules and prompts. Any other name, or none, counts as the replica's own agent.
- After each response, the gateway adds the call to `future:<future_id>` in the machine Redis. A future that makes several calls sums them.
- It records `gen_ai.request.model` and `price_prefix`, and `prompt_name` and `prompt_version` when a prompt was applied.
- It records `gen_ai.provider.name`, the provider that answered, when an LLM marketplace such as OpenRouter names one in its reply or stream chunks.
- It counts `error_count`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `token_count`, and the cache read and write tokens. Input counts include cache tokens.
- A call without a future id is on no future. Its cost still goes to its request when it names one. A caller that disconnects mid-stream records no usage.
- A call that ends after cleanup has locked its request (`request:<request_id>:locked`, kept an hour) records nothing on the request. Its cost goes to the late cost instead. See [Missing cost](#missing-cost).
- On each poll, the Global Controller scans `future:*` and sends the rows to the CanyonOS API's database; `otel_writer.py` prices them. See [Controller](CONTROLLER.md).

## Missing cost

Every model call's cost is either recorded or counted as missing. `ledger.py` counts the missing ones per workflow in `request:cost_gaps:<workflow>`, in the main machine's Redis. The keys are under `request:` because the `agent` Redis user may write there. The CanyonOS API returns them as `cost_gaps` in the workflow's budget, and the dashboard's Budget page lists them.

| Field                                 | What it counts                                                                    |
| ------------------------------------- | --------------------------------------------------------------------------------- |
| `no_usage`                            | Calls whose `200` response had no token usage. They are recorded with 0 tokens.   |
| `no_price`                            | Calls to a model with no price. They cost $0 in every total.                      |
| `no_future_id`, `no_future_id_cost`   | Calls without `x-canyonos-future-id`, and their cost.                             |
| `late_calls`, `late_cost`             | Calls that ended after cleanup locked their request, and their cost.              |
| `lost_writes`, `lost_cost`            | Cost and token writes the gateway dropped, and the cost they carried.             |
| `unknown_host`                        | TLS connections to hosts the proxy does not decrypt. `:hosts` counts them by host. |

The gateway adds the counts up in memory and sends them every 2 seconds. A host the proxy does not decrypt may carry no model call at all, so `unknown_host` counts connections, not calls. Only the host name is seen.

### Writes while Redis is out

The gateway's Redis clients retry twice. When a cost or token write still fails because Redis is down, slow, loading, full or read-only, the gateway keeps it in memory. It sends kept writes again every 2 seconds, oldest first, for up to 5 minutes. While any write waits, new ones wait behind it. This covers the machine's Redis and, on EC2, the main machine's Redis for the budget.

- At most 10,000 writes wait. Past that, the oldest is dropped.
- A write dropped after 5 minutes, past 10,000, or because Redis refused it is logged and counted in `lost_writes`.
- Kept writes live only in the gateway's memory. They are lost if the gateway exits, and are not counted in `lost_writes`.
- The counts of missing cost carry a key of their own too, so a send whose reply was lost is not counted twice.
- Each write carries a key of its own (`request:written:<id>`, kept 15 minutes). A write that reached Redis but lost its reply is not applied twice when sent again.

### Reservations

The Local Controller reserves a call's worst case in `request:<request_id>:reserved` before it sends the call. The gateway settles it when the call ends. Two things free a reservation that never settles:

- Each reservation expires after 15 minutes (`budget.RESERVATION_SECONDS`). The next reservation on the request deletes expired ones and does not count them. The hash itself expires with its newest reservation.
- The gateway writes one empty file per reservation it holds in `/tmp/canyonos-gateway/reservations`, and deletes it once the call settles. When the gateway starts again after an exit, it frees every reservation still listed there.

A stream that runs longer than 15 minutes stops holding its reservation early. Its cost is still added when it ends.

## Changing it

- The end-to-end workflows with model calls, and the governance scenario, cover the gateway. The model access scenario runs the gateway alone in an agent base image, against stand-ins for the CanyonOS model gateway, OpenRouter and Anthropic. See [Testing](../contributing/TESTING.md#end-to-end-tests).
- A new dependency goes into `agent_base/Dockerfile`, not the agent's requirements.
- A new provider needs an entry in the provider registry, its paths in `hooks.LLM_PATHS`, its hosts in `LLM_HOSTS`, and a usage parser in `hooks.py`.
- `llm_gateway/README.md` covers running the gateway on its own. Its environment settings are in `config.py`.
