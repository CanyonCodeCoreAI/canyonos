# Runtime contract

The rules CanyonOS applies to your code once it runs: how it loads each agent, how
agents call each other, what the endpoint accepts and answers, and which calls policy
refuses. Read it when you write agent code by hand, or when a deploy comes up but
behaves differently from your app.

## Discovery

`canyonos deploy` reads everything from each workflow's [root](BUILD_ARTIFACT.md), but
`config/`, which after the first deploy comes from the workflow group's record (see
[Configure your workflow](CONFIGURE.md)):

| Input            | Where it comes from                                             |
| ---------------- | --------------------------------------------------------------- |
| Workflow config  | `config/workflow_config.yaml`                                   |
| Agent class      | `entrypoint` on an agent entry, relative to the workflow root   |
| Agent functions  | `functions` on an agent entry                                   |
| Endpoint         | The `endpoint:` block, naming the agent methods served on HTTP  |
| Policy           | `config/policy.yaml`                                            |
| Governance rules | `config/governance.yaml`                                        |
| Model limits     | `config/llms.yaml`; see [LLM Gateway](LLM_GATEWAY.md)           |
| Prompts          | `config/prompts.yaml`; see [Prompt management](PROMPTS.md)      |
| Scaling policy   | `config/scaling.yaml`; see [Autoscaling](SCALING.md)            |
| Model router     | The `router:` block; see [Router](WORKFLOW_CONFIG.md#router)    |

An agent entry's `name` must equal the name of a module-level class in its
`entrypoint` file. `canyonos deploy` runs the [`canyonos validate`
checks](IMAGES_AND_DEPENDENCIES.md#what-canyonos-validate-checks) first, so a missing
entrypoint, a schema error or a class it can't find stops the deploy before anything
is built.

The build writes `stubs/`, `grpc_stubs/` and `docker_container/` inside the deploy, not
in your folder. Folders of yours with those names at the workflow root aren't copied into
images.

## Agent class

In effect, the agent's container does this at start and on each call:

```python
module = load(entrypoint)
agent = getattr(module, configured_name)()
result = getattr(agent, method_name)(**args)
```

| Rule              | What it means for your code                                                                                                                                                                                                                                                                              |
| ----------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Construction      | The class takes no constructor arguments (`CANYON-ADAPTER-INIT`)                                                                                                                                                                                                                                         |
| Arguments         | Keyword arguments named as in `functions`, sent as JSON, so an `int` stays an `int`. An argument's declared `type` converts nothing. A `Future` argument, alone or inside a `dict`, `list` or `tuple`, arrives as its result: the type the called function declares under `returns`, or text without one |
| Synchronous calls | Methods are called synchronously. An `async def` is not awaited, and its coroutine's `repr` becomes the result (`CANYON-ADAPTER-ASYNC`)                                                                                                                                                                  |
| Concurrency       | Calls run on up to 512 threads against one instance (`CANYONOS_MAX_WORKERS`), fewer when the replica's memory fits fewer calls or its CPU is full, and wait in line when all are busy. Keep state on `self` safe for that, or give the workflow no scaling policy, so the agent runs one replica, and use `stateful: true`                      |
| Results           | A `dict` or `list` result is JSON-encoded. Anything else becomes `str(result)`                                                                                                                                                                                                                           |
| Module loading    | The entrypoint is loaded as a top-level module from `/app/<file name>`, or from `/app/canyonos_agent_<name>.py` when [its stub has no copy there](#agent-functions-and-stubs), so its module-level code runs at container start, before any request                                                                                                                                                           |
| Relative imports  | A relative import in the entrypoint fails with `attempted relative import with no known parent package`. Modules it imports absolutely keep theirs                                                                                                                                                       |
| File names        | A segment that isn't a Python identifier, such as `06_agent.py`, loads, but a caller's `from steps.06_agent import X` is a `SyntaxError`                                                                                                                                                                 |

Methods run in threads, so they can't set a signal handler (`signal.signal`). The import
and the constructor run in the main thread, so they can.

Readiness is published only after the agent has loaded. If the import or the
constructor raises or calls `sys.exit`, the replica reports `failed`, stops serving and
exits. `canyonos deploy` then prints the last lines of the container's log between
`--- begin container log` and `--- end container log`, and fails with the agent, its
error and the line of your code it came from as the `Root Cause`.

## Agent functions and stubs

Agents call each other through stubs. Each agent entry produces one Python stub: a
class with the entry's name and one method per entry in its `functions`. A stub method
takes the declared arguments, with no defaults, and returns a `Future` right away, which
your code uses as the result; see [Results of agent calls](#results-of-agent-calls).
The stub imports nothing from your code, so argument and return types are limited to
builtins; see [Agent functions](WORKFLOW_CONFIG.md#agent-functions).

Every image gets every agent's stub at two paths: the agent's `entrypoint` path, and the
image root under that path's file name. The agent's own image then copies the real
module to the root. For `entrypoint: pkg/agent.py`:

| Image             | `/app/pkg/agent.py` | `/app/agent.py` |
| ----------------- | ------------------- | --------------- |
| Any other agent's | stub                | stub            |
| The agent's own   | stub                | real module     |

The agent's container loads `/app/agent.py`; anything else in its image that imports
`pkg.agent` gets the stub. An entrypoint at the workflow root has only one copy, and
the real module wins there.

Entrypoints in different folders may share a file name, such as `research/agent.py`
and `writing/agent.py`. The root name then goes to the entrypoint at the workflow root,
if one has that name, and to none of the others. Those get their stub only at their
own path, so callers import them by it (`from research.agent import Researcher`), and
each loads its real module from `/app/canyonos_agent_<name>.py`, `<name>` being the
agent's `name`.

The stub replaces one module. Everything around it is real:

| Situation                                                           | Result                                                                                              |
| ------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------- |
| The package `__init__.py` re-exports a name from the stubbed module | Every other agent's image raises `ImportError` at start (`CANYON-PACKAGE-REEXPORT`)                 |
| A sibling module imports a package                                  | Only this entry's `requirements` are installed; add the package to the entry that ships the sibling |
| Code uses a constant, helper or other class from the stubbed module | It doesn't exist in other agents' images: the stub defines only the declared class                  |
| Two agents share an entrypoint                                      | The second stub overwrites the first. Nothing checks this up front                                  |

The stubs and `ask_human` are the only parts of CanyonOS your code imports. The
`canyonos_core` package in an image holds only the LLM Gateway, so importing anything
else from it raises `ImportError` at start.

### Results of agent calls

Agent code uses another agent's result as if the call had returned it. CanyonOS waits
for the result only at the line that first needs it:

```python
draft = Writer().run(query=query)       # sent, nothing waits
stats = Counter().count(text=draft)     # passed on: Counter's replica waits for it
if stats["words"] > 100:                # waits here, and stats is a dict
    draft = Writer().run(query=f"Shorten: {draft}")
return {"draft": draft, "stats": stats} # passed on: CanyonOS waits for it
```

The Local Controller rewrites the workflow's modules that call an agent as it loads
them: those that import an agent's class, directly or through another of the
workflow's modules. Every other module, such as a helper module or an agent that calls
no other, loads as written and runs at full speed. So do the standard library,
installed packages and the stubs. In the rewritten code:

| Code                                                                                                                        | What it gets                                                                                                                                                            |
| --------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A line that uses the value: an operator, a comparison, `if`, `for`, an index, a method or attribute, an f-string, unpacking | The result, as the type the function declares under `returns`, or the stored text without one                                                                           |
| `await a`                                                                                                                   | The result, without blocking the event loop. `asyncio.gather` and `asyncio.wait_for` take a `Future` like any awaitable                                                 |
| A line that only passes the value on: assigning it, putting it in a list or dict, returning it                              | The `Future`, so nothing waits                                                                                                                                          |
| A call to another agent, or to a function, method or class of a rewritten module                                            | The `Future`                                                                                                                                                            |
| Any other call: a library, `print`, `json.dumps`, a module loaded as written                                                | The results, also inside dicts, lists, tuples, sets and generators, and in the attributes of the workflow's own objects                                                 |
| `.value()`                                                                                                                  | Waits and returns the stored text, so code written that way keeps working. `.value`, `.resolved` and `.is_available` are always read on the `Future`, not on its result |

A call that fails raises at the line that uses its result. Calls run at the same time
until something uses their results, so a list built in a comprehension or with
`.append` sends every call before the first wait:

```python
results = [agent.work(item=item) for item in items]   # all sent at once
done = [r for r in results if r["ok"]]                # waits here
```

A generator, such as `sum(agent.count(x=x) for x in items)`, waits for each result
before it sends the next call.

These load as written, so their code gets the `Future` itself. Call `.resolved()` on it,
or `await` it, for the result as its declared type; `.value()` gives the stored text:

- A module that imports no agent but calls one it is handed, such as
  `def run(agent): return agent.ask(q=q).upper()`.
- A file with a `# canyonos: no-rewrite` line.
- Every agent's modules, when `.env` sets `CANYONOS_LAZY_VALUES=0`.

## Endpoint

The endpoint serves an agent method over HTTP, the route in the `endpoint:` block of
its workflow's config. The CanyonOS API serves it at `POST /<workflow_id>`, on the API's
port (`8080` by default); you write no server code. A typical target is an agent that
takes the request and calls the others:

```python
from pkg.agent import Agent


class Workflow:
    def main(self, query: str):
        agent = Agent()
        results = [agent.work(item=item) for item in query.split(",")]
        return [r for r in results if r["ok"]]
```

```yaml
endpoint:
  routes:
    - agent: Workflow
      method: main
```

List `main` in `Workflow`'s `functions`, with its arguments. Webhooks and the other
endpoint settings are in [Workflow config](WORKFLOW_CONFIG.md#endpoint).
[Request lifecycle](../architecture/CONTROLLER.md#request-lifecycle) shows how a request
travels. The API sends each call straight to a replica of the route's agent.

### Requests

| Request                    | Body                                       | Answer                                                                                                                           |
| -------------------------- | ------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------- |
| `POST /<workflow_id>`      | A JSON object with every declared argument | `202` with `{"request_id"}`; `403` if [policy](#policy) refuses it; `400` for a bad body; `409` `requests.finishing` while the workflow group is [finishing](#finishing-a-workflow-group); `503` while the workflow group is down |
| `GET /status/<request_id>` | None                                       | `200` with the status below; `404` for an unknown request                                                                       |
| `POST <answers>`           | A JSON object with the answer's keys       | `202` once passed on; `409` `requests.not_waiting` when nothing is waiting; `400` for a bad body; `503` when the replica that asked can't be reached |
| `GET <questions>`          | None                                       | `200` with `{"questions": [...]}`; see [Asking the person](#asking-the-person) |
| `POST <webhook>`           | The outside service's webhook              | Queues a call; see [Webhooks](WORKFLOW_CONFIG.md#webhooks) |

`<answers>` is
`/v1/workflow-groups/<workflow_group_id>/workflows/<workflow_id>/requests/<request_id>/answers`,
on the same API. `<questions>` is
`/v1/workflow-groups/<workflow_group_id>/workflows/<workflow_id>/questions`.
`<webhook>` is
`/v1/workflow-groups/<workflow_group_id>/workflows/<workflow_id>/webhooks/<provider>`.

When the workflow group has an API key, every request but a webhook needs it, sent as
`Authorization: Bearer <your api key>`. Without it the request is refused before its
body is read; see [API key](AUTHORIZATION.md#refusals).

In `POST /<workflow_id>`, each key becomes a keyword argument. `_context`
is taken out first and used for [policy](#policy); it must be a JSON object. Its
`max_cost`, a positive number of US dollars (anything else is a `400`), caps what the request's model calls cost: a call
that might take them past it asks the person whether to go on before it is sent, counting
calls still running at their most and 100,000 output tokens for a call nothing bounds, and
each yes lets it spend the max cost again past what it has cost so far plus the most
that call can cost. Without one, the request gets its workflow's default, set by
`max_cost_per_request` in `llms.yaml` or on the dashboard's Budget page. The workflow's
`on_max_cost`, set in the same places, can set a different amount for each yes, or instead stop the call or switch the request's
calls to another model. The max cost is a safety net against runaway spending, not a hard
limit: it checks calls made with httpx (the OpenAI and Anthropic SDKs) and boto3, and the
gateway counts but doesn't check calls made any other way. An agent's own code can get
around it. A bad body
is one that isn't valid JSON or a JSON object, or that lacks a declared argument, so an
empty body works only for a method with no arguments. `canyonos query`, the `curl`
example `canyonos deploy` prints, and the dashboard take the argument names from the
method's `functions` entry, not from its signature.

`GET /status/<request_id>` answers with a `status`:

| `status`         | Meaning                                     | Other fields                                            |
| ---------------- | ------------------------------------------- | ------------------------------------------------------- |
| `pending`        | Still running                               | None                                                    |
| `done`           | Finished                                    | `result`                                                |
| `error`          | Failed or refused                           | `error`                                                 |
| `input_required` | An agent is waiting for the person's answer | `question`; see [Asking the person](#asking-the-person) |
| `waiting_for_approval` | The request is asking the person whether to go past its max cost or a spend cap | `question`; answered like `input_required` |

### Finishing a workflow group

A newer version of a workflow can take its new calls while the version that runs now
finishes the requests it has. `PUT /v1/workflow-groups/<workflow_group_id>/finishing` with
`{"finishing": true}` starts this for the older version's workflow group:

- `POST /<workflow_id>` answers `409` `requests.finishing`. Send the call to the newer version.
- `POST <webhook>` answers `503` `webhooks.finishing` and keeps nothing of the event. A
  provider that retries sends it again.
- Status, questions, answers and logs of the requests it has keep working. Nothing restarts,
  so calls already running finish, and questions keep waiting for their answers.

`{"finishing": false}` ends it, and so does a deploy that changes the workflow group's files or
its API key. A restart of the Global Controller keeps it, and a deploy that changes nothing never
reaches the Global Controller, so it ends nothing. `GET` on the same path returns
`{"finishing", "since"}`. It takes the caller
[`/v1/workflow-groups`](AUTHORIZATION.md) takes. A platform that serves both versions behind
one address sends new calls to the newer one and stops the older one once it has no open
request.

### Results

- The method's result is sent as JSON. A result that isn't a `dict` is wrapped as
  `{"value": result}`. One that can't be converted fails the request with
  `its return value can't be converted to JSON`.
- A `Future` left in the result, at any depth of a `dict`, `list` or `tuple`, is
  replaced by its result, as the type its function declares under `returns`.
- CanyonOS waits for a `Future` passed as an argument or left in the result up to the
  workflow's max running time plus 5 minutes, 65 minutes by default, and fails the call
  if no result comes by then. Time the request spends waiting on a person does not
  count. See [Request limits](#request-limits).
- Each request runs at most once, on the replica that accepts it. It is not retried
  elsewhere: if that replica dies mid-run, the call fails with `ReplicaRemovedError`.

### Asking the person

Agent code asks the person who sent the request a question with the calls it already
uses, unchanged. During a request, each of these waits for the person's answer:

| Code                                                                                                                                                              | `input_schema`                                                            | What it gets back                                                                                                                                                                                    |
| ----------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `input(prompt)`                                                                                                                                                   | `{"input": "str"}`                                                        | The answer's `input`, as JSON text when it isn't a string                                                                                                                                            |
| LangGraph `interrupt(value)`                                                                                                                                      | `{"input": "any"}`                                                        | The answer's `input`; no checkpointer or `Command(resume=...)` needed                                                                                                                                |
| LangGraph `interrupt(value, response_schema=bool)`, or any other type that isn't a model                                                                          | `{"input": "bool"}`                                                       | The answer's `input`, checked as that type                                                                                                                                                           |
| LangGraph `interrupt(value, response_schema=Review)` with a pydantic model, TypedDict or dataclass, and LangChain's human-in-the-loop middleware (`HITLResponse`) | Each field's type, such as `{"approved": "bool", "draft": "str \| None"}` | The answer built into the model                                                                                                                                                                      |
| OpenAI Agents SDK 0.12.1 or later: `Runner.run` / `Runner.run_sync` with tools that need approval                                                                 | `{"approve": "bool", "message": "str \| None"}`                           | A finished run. Each pending tool call is asked about: `{"approve": true}` approves it, and `{"approve": false}` rejects it with the answer's `message`, or the SDK's own message when there is none |
| `ask_human(question, input_schema)` from `human_input`                                                                                                            | `input_schema`                                                            | The whole answer as a dict, unchecked                                                                                                                                                                |

Outside a request, `input()`, `interrupt()` and `Runner` behave as they normally do,
and `ask_human` raises `RuntimeError`.

While an agent waits, `GET /status/<request_id>` answers `input_required`, with
`{"question": ..., "input_schema": ...}` in its `question` field: the oldest question,
and each key the answer takes with its type. For an Agents SDK approval, the question is
`{"agent", "tool", "arguments"}`. The person answers with a JSON object of those keys at
`POST <answers>` (see [Requests](#requests)), such as `{"input": "1042"}`, and the
request carries on.
When the oldest question asks to go past the request's max cost or a spend cap, the status is `waiting_for_approval` instead, with the same fields and answer.

A request can wait on several questions at once, such as two agents asking in
parallel. `questions` in the same `/status` lists every one, oldest first, as
`{"id", "question", "input_schema", "asked_at", "expires_at", "agent"}` (`agent`: the
agent that asked, when known), times in epoch
milliseconds. `POST <answers>?question=<id>` answers that one, and answers `409` when
it isn't waiting.
`GET <questions>` lists the waiting questions of every request of the workflow, each
with its `request_id`, for a tool that answers them. It answers `{"questions": [...]}`
with the oldest 1,000 questions, oldest first.

When a budget question arrives, the API also sends
`{"request_id", "status": "waiting_for_approval", "question"}` as a Server-Sent Event at
`GET /v1/workflow-groups/<workflow_group_id>/events`. `question` is shaped like an entry
of `questions`. Events are not replayed.

How the controllers keep and answer a question is in
[Answering a question](../architecture/CONTROLLER.md#answering-a-question).

| Rule                | Detail                                                                                                                                                 |
| ------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Checking the answer | Each of these except `ask_human` asks again when the answer lacks a key or has a value of the wrong type                                               |
| Types shown         | Written the way a Python developer writes them. Unions, `Literal`s and nested models can show less precisely, and the answer is still checked          |
| JSON Schema         | A JSON Schema `response_schema` shows its `properties`, or `input` when it has none, and the answer isn't checked against it                           |
| TypedDict           | On Python 3.10 or 3.11, use `typing_extensions.TypedDict`, as LangGraph itself requires                                                                |
| Order               | Without `?question=<id>`, questions waiting in one request are answered oldest first                                                                   |
| Request ends first  | If the request finishes or fails before a question is answered, the waiting call raises                                                                |
| No answer           | After the workflow's [`max_question_seconds`](#request-limits), 1 hour by default, the waiting call raises `TimeoutError`                               |
| Long waits          | Time waiting on a person does not count toward the request's max running time, or toward a caller's wait for a `Future`. All waits together may last the workflow's max waiting time, 7 days by default; then the request fails. See [Request limits](#request-limits) |
| Slots               | The asking agent, and every call waiting on it, keep their thread slots until the answer comes                                                         |
| Replica loss        | If the asking replica dies while it waits, its call fails with `ReplicaRemovedError` and an answer sent afterwards is lost                             |
| Scale-down          | A scale-down that drains the asking replica fails the request once the drain's 180-second limit passes                                                 |
| Given up            | A question whose asker stopped waiting, past its `expires_at`, is no longer listed or answered                                                         |

#### Review gates

A `review` rule in an agent's [governance rules](#governance-rules) puts a person's
approval in front of every call to that agent, with no change to the code. During a
request, the replica that runs the call resolves its `Future` arguments and then,
before the method runs, asks the person who sent the request, like `ask_human`:

```json
{
  "question": {
    "kind": "review",
    "agent": "helloworld.HelloAgent",
    "method": "hello",
    "arguments": { "name": "Ada" },
    "reviewers": "greeters"
  },
  "input_schema": { "approve": "bool", "message": "str | None" }
}
```

| Answer or event                           | What the call does                                                                                              |
| ----------------------------------------- | --------------------------------------------------------------------------------------------------------------- |
| `{"approve": true}`                       | Runs as usual                                                                                                   |
| `{"approve": false, "message": "..."}`    | Fails without running: `error_name` `review.rejected`, `Rejected by a reviewer: <message or 'no reason given'>` |
| An `approve` that isn't `true` or `false` | Is asked again, as a new question, within the same time                                                         |
| No answer within `timeout_seconds`        | Fails without running: `review.timed_out`, `No reviewer in <reviewers> answered within <n> seconds`             |
| The question fails first                  | Fails with its code: `RequestFinished` when the request ends first, `SendFailed` or `NoRunningReplica`          |

- `agent` is the name governance uses, `<workflow>.<agent>`. Each argument shows as JSON;
  a value JSON can't hold shows as its `repr`, and one longer than 10,000 characters
  is cut.
- `reviewers` names the group that should decide. CanyonOS passes it on and does not
  check who answers: anyone with the API key can.
- Questions to the person and calls made outside a request are never gated.
- The calling agent gets the failure at the line that uses the call's result, with the
  text above; `/status` of a request that fails on it reports that text.
- The review is a call to `person` under the gated call, in traces and on the
  dashboard. While it waits, the gated call keeps its thread slot, and its time counts
  as the call's.
- The 65-minute wait for a `Future` still applies: a review that takes most of the
  hour leaves the method a few minutes before its caller gives up.

### Where callers find it

`GET /v1/workflow-groups/<workflow_group_id>` reports the workflow group's routes and
webhooks as `endpoint`, each with its URL, plus `status_url`. Every URL starts with the
API's own public URL, `API_URL`. On Docker, that is
`http://<this machine's public IP or 127.0.0.1>:<API port>`. The CLI uses them for
`canyonos query`, `canyonos status` and the deploy summary. The dashboard reads them at
`GET /v1/workflow-groups/:workflow_group_id/workflows/:workflow_id/monitoring/endpoint`.

The API reads them from the workflow group's Redis
(`packages/api/src/modules/runtime/runtime.endpoint.ts`). The keys are in
[Redis keys](../architecture/CONTROLLER.md#redis-keys).

## Environment variables

On Docker, each agent replica gets its workflow's `.env` with `--env-file`. An unreadable `.env` fails the deploy.
[What `.env` is for](BUILD_ARTIFACT.md#what-env-is-for) says where the file lives and
what else reads it. On Kubernetes, the workflow's `.env`, on top of the workflow group's,
becomes a Secret; see [Kubernetes workflow group](KUBERNETES.md).

CanyonOS also sets these on each replica with `-e`, and they win over `.env`:

| Variable                                               | What it is                                                 |
| ------------------------------------------------------ | ---------------------------------------------------------- |
| `CANYONOS_REDIS_HOST`, `CANYONOS_REDIS_PORT`           | The workflow group's Redis                                     |
| `CANYONOS_REDIS_PASSWORD`                              | The password the workflow group's Redis requires               |
| `CANYONOS_REDIS_USERNAME`                              | The Redis user to sign in as: `agent`                          |
| `CANYONOS_BUDGET_REDIS`                                | On EC2, `host:port` of the deploying machine's Redis, which holds each request's max cost and cost |
| `CANYONOS_TLS_CA_CERT`, `CANYONOS_TLS_CERT`, `CANYONOS_TLS_KEY` | The workflow group CA's certificate and this replica's own certificate and key, base64 PEM |
| `CANYONOS_AGENT_HOST`, `CANYONOS_AGENT_PORT`           | Where this replica serves calls                            |
| `CANYONOS_REPLICA_AGENT`, `CANYONOS_REPLICA_UID`       | This replica's agent and UID; its ID is `<agent>-<first 8 hex digits of the UID>` |
| `CANYONOS_POLL_INTERVAL`                               | `poll_interval` from `workflow_group.yaml`                     |
| `CANYONOS_LOGS_ENABLED`                                | `logs` from `workflow_group.yaml`                              |
| `CANYONOS_SHUTDOWN_GRACE_SECONDS`                      | How long a draining replica has to finish                  |
| `HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY`                | Send model calls through the [LLM Gateway](LLM_GATEWAY.md) |
| `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `AWS_CA_BUNDLE` | Trust the gateway's certificates, and those of the file `.env` gave each |
| `CANYONOS_APP_SSL_CERT_FILE`, `CANYONOS_APP_REQUESTS_CA_BUNDLE`, `CANYONOS_APP_AWS_CA_BUNDLE` | The value `.env` gave each of those three, when it gave one |
| `AWS_ENDPOINT_URL_BEDROCK_RUNTIME`                     | Send boto3 Bedrock calls to the gateway                    |

The lowercase `http_proxy`, `https_proxy` and `no_proxy`, and `ALL_PROXY` in any case,
never reach a replica from `.env`, as most clients would read them first. A company
proxy and its certificate authority go in `CANYONOS_UPSTREAM_PROXY` and
`CANYONOS_CA_FILE`; see [Behind a company network](LLM_GATEWAY.md#behind-a-company-network).

A Redis client in your code that defaults to `localhost` reaches the container's own
loopback, not the workflow group's Redis. Build it from `CANYONOS_REDIS_HOST`,
`CANYONOS_REDIS_PORT`, `CANYONOS_REDIS_USERNAME` (redis-py's `username`) and
`CANYONOS_REDIS_PASSWORD`. The `agent` user writes only requests' keys and replicas'
status and metrics, and reads only those and the configuration agents act on. It can't
run scripts (`EVAL`, `SCRIPT LOAD`, `FUNCTION LOAD`). Keep your own data elsewhere; see
[The agent user](../architecture/CONTROLLER.md#the-agent-user). That Redis takes
only TLS with a client certificate (except a Kubernetes project's external Redis, which
takes what you configured): before your code loads, the controller writes this replica's certificate to
files and sets `CANYONOS_REDIS_TLS=true`, `CANYONOS_REDIS_CA_FILE`,
`CANYONOS_REDIS_CERT_FILE` and `CANYONOS_REDIS_KEY_FILE`. With redis-py, pass them as
`ssl=True`, `ssl_ca_certs`, `ssl_certfile` and `ssl_keyfile`.

## Policy

`config/policy.yaml` decides which agents a request may reach, from the `_context`
object in the request body, such as `{"query": "...", "_context": {"tenant": "acme"}}`:

```yaml
rules:
  - match: {tenant: acme}
    access: [Workflow, PriceAgent]
  - match: {}
    access: all
```

| Rule             | Detail                                                                                                                           |
| ---------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| No file          | Every request may reach every agent. So may an empty `rules: []`                                                                 |
| Rule order       | Rules with more `match` keys are tried first; the first rule whose keys all equal the request's `_context` decides               |
| `access`         | `all` allows every agent; otherwise the agent must be listed                                                                     |
| No matching rule | The call is denied                                                                                                               |
| Questions        | Calls to `person`, which asking the person makes, are always allowed                                                             |
| Bad file         | An empty file, `rules` that isn't a list of mappings, or a bad [`limits:`](#request-limits) setting fails the deploy with an error naming the file. Nothing else is checked |

### Request limits

The `limits:` of `config/policy.yaml` bound each request of the workflow, so a workflow
group's Redis never fills up:

```yaml
rules: []
limits:
  max_input_mb: 20
  max_running_seconds: 3600
  max_waiting_seconds: 604800
  max_question_seconds: 3600
```

| Setting               | What it does                                                                                                                                  | Default          |
| --------------------- | --------------------------------------------------------------------------------------------------------------------------------------------- | ---------------- |
| `max_input_mb`        | The largest input a call to the workflow's route or webhook takes, in MB (1,048,576 bytes), counting its JSON arguments and `_context`. At most 50 | 20               |
| `max_running_seconds` | How long a request may run. Time while a question waits on a person does not count: `input()`, a review gate, or a budget approval           | 3600 (1 hour)    |
| `max_waiting_seconds` | How long all of a request's waits on a person may add up to. Each question also waits at most `max_question_seconds`                         | 604800 (7 days)  |
| `max_question_seconds` | How long one question waits for the person's answer: `input()`, `interrupt()`, an Agents SDK approval, `ask_human` or a budget approval. Then the waiting call raises `TimeoutError`. At most `max_waiting_seconds`. A review gate keeps its own `timeout_seconds` | 3600 (1 hour) |
| `max_reruns`          | How many times a call runs again on another replica when its replica stops first. Not set: the call fails                                    | not set (off)    |

- An input over `max_input_mb` is answered `413` with `{"request_id", "error",
  "error_name": "InputTooLarge"}`. The call never runs. Its request id, size, time and
  reason are kept, without the input, so `GET /status/<request_id>` and the dashboard
  show it.
- A request past `max_running_seconds` or `max_waiting_seconds` fails with
  `error_name` `RequestTimedOut` and an error such as `Request ran over 1 hour` or
  `Request waited for an answer for over 7 days`. Its waiting questions are closed, and
  each waiting call raises.
- Each setting is a positive number, and `max_reruns` a whole number. Another key under
  `limits:`, or a `max_question_seconds` over `max_waiting_seconds` (7 days when that
  isn't set), fails the deploy.
- A request's outcome stays in Redis for an hour after it finishes. After that, and for
  a result over 1 MB, `GET /status/<request_id>` reads it from the CanyonOS API's database.

#### Running a call again

A replica can stop while it runs a call: a crash, a restart after a key change or a
certificate renewal, a scale-down, or a spot machine taken back (on several EC2
machines, see the limit below). Without `max_reruns`,
the call fails with `error_name` `ReplicaRemovedError`. With it, the call is sent to
another replica of its agent and runs again from the start, up to `max_reruns` times.

- Calls to other agents that the earlier run made return their recorded result. They
  are not called again.
- Model calls that the earlier run made return the same response. They are not paid for
  again. A call keeps at most `max_input_mb` of responses. They are deleted when the call
  finishes or its request is cleaned up, or when Redis is nearly full.
- A call the earlier run made that is still running on a replica that is up keeps
  running there. It is not run a second time.
- A question the earlier run asked stays listed, with the same id and the same wait
  limit. The person's answer goes to the new replica.
- Anything else the code does runs again, such as sending an email or writing to a
  database. Turn reruns on only when that is safe for the workflow.
- A run must make the same calls in the same order to reuse them. Code that depends on
  the time or on random values may make new calls instead.
- Stateful agents keep state in the replica's memory, which a rerun does not have. Their
  calls are not run again.
- On a workflow group with several EC2 machines, a rerun on another machine does not
  find the earlier run's calls and model responses. It runs them all again and pays for
  them again. Kubernetes and a single machine are not affected.
- A promote deploys new code. It does not run open requests again. A platform that
  promotes with a new workflow group lets the old one [finish](#finishing-a-workflow-group)
  its requests instead.

### Governance rules

`config/governance.yaml` adds three rules per agent. You can change `requires` and
`spend` on the dashboard's **Governance** page; `review` is set through the CanyonOS
API, and the page keeps it when it saves:

```yaml
agents:
  PriceAgent:
    requires: [MarketData]
    spend:
      since: '2026-11-01T00:00:00Z'
      rules:
        - above_usd: 5
          action: {kind: switch_model, model: us.anthropic.claude-haiku-4-5-20251001-v1:0}
        - above_usd: 20
          action: {kind: deny}
    review:
      reviewers: pricing-leads
      timeout_seconds: 900
```

| Key                      | What it does                                                                                                          |
| ------------------------ | --------------------------------------------------------------------------------------------------------------------- |
| `requires`               | Refuse calls to the agent while one of these agents has no healthy replica                                            |
| `spend.since`            | Count the agent's spend from this time. Default: when the file is first published                                     |
| `spend.rules`            | Thresholds in US dollars, each above 0. The highest one the spend has passed decides                                  |
| `action.kind`            | `deny` refuses calls; `switch_model` sends the agent's model calls to `action.model`; `pause` asks the person who sent the request, at its first model call past the cap, whether to go on, and fails the call on a no |
| `review.reviewers`       | Hold each call for a person in this reviewer group to approve, 1 to 100 characters; see [Review gates](#review-gates) |
| `review.timeout_seconds` | How long a reviewer has, 60 to 3600 seconds. Default: 3600                                                            |

In the CanyonOS API, `PUT /v1/workflow-groups/<workflow_group_id>/workflows/<workflow_id>/governance/agents/<agent_id>`
replaces an agent's rules. Its body's `review` sets the gate, `null` removes it, and a
body without `review` keeps the stored one. `GET .../governance` reports each agent's
`review`, with its `timeout_seconds`, or `null`.

The file only adds rules for agents that have none stored yet, so changes made on the
dashboard or through the API are kept when the file is published again. An invalid file fails the deploy.
[Switching model on spend](LLM_GATEWAY.md#switching-model-on-spend) covers which
models a switch can reach.

### Refusals

| `error_name`     | Cause                                                     |
| ---------------- | --------------------------------------------------------- |
| `PolicyDenied`   | No rule in `policy.yaml` allows the call for this request |
| `DependencyDown` | An agent in `requires` has no healthy replica             |
| `SpendLimit`     | The agent's spend passed a `deny` threshold               |

The controller on the machine that makes a call decides, from rules it reloads each
poll. A refused call never runs or queues. Its error text starts with its `error_name`:

```text
PolicyDenied: Policy denied the call to portfolio.PriceAgent.get_price: no rule in policy.yaml allows it for this request.
```

The calling agent gets that error at the line that uses the call's result. A refused
request is answered `403` with `{"request_id", "error", "error_name"}`, and its
`GET /status` reports the same error.

## Deploy and stop

`canyonos deploy` follows the controller's log until the workflow is up, prints the
summary, and stops following. While it follows the log, Ctrl+C only stops the output,
and `canyonos logs` follows the log again. Ctrl+C before the Global Controller is up,
or a deploy that fails before the workflow is up, takes the deploy down.

`canyonos stop` asks the controller to remove every replica it recorded. A hard kill of
the controller can leave containers behind. The next `canyonos deploy` removes stopped
Redis and metrics containers and recreates leftover agent containers. A port you set
that is still in use stops the deploy; see
[Ports a deploy opens](WORKFLOW_CONFIG.md#ports-a-deploy-opens). [CLI](CLI.md#stop-and-clean-up) lists what `stop` and `clean` remove.
