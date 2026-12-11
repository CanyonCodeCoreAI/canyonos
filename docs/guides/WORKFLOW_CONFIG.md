# Workflow config

The workflow config, `config/workflow_config.yaml`, describes your workflow: its
agents, what each one installs and runs on, and the methods the endpoint serves. Where
it runs, and the other settings every workflow of a workflow group shares, are in
`workflow_group.yaml`. `canyonos deploy` starts exactly what they describe. This page lists
every key each accepts.

## Where it lives

The file is `config/workflow_config.yaml` in the [workflow root](BUILD_ARTIFACT.md), or
`.canyon/config/workflow_config.yaml` after `canyonos convert`. `canyonos new-app` and
`canyonos convert` write it for you.

The first deploy of a workflow copies its `config/` into the workflow group's record,
`~/.canyonos/workflows/<workflow group>/<workflow>/config/`, where `<workflow>` is its
name under `workflows:` (below). From then on that copy is the one deployed, so edit
`workflow_config.yaml` there; the folder's `config/` is not read again, and may be
deleted. `deploy` and `sync` warn when it changed since that deploy. Until a deploy
of the workflow goes through, the copy is made again on each deploy. `canyonos validate`
still checks the folder's.

`workflow_group.yaml` is in the workflow group's record,
`~/.canyonos/workflows/<workflow group>/`, with the `.env` it reads. The first deploy
writes it, with the group's `workflow_group_id`, starting from the `workflow_group.yaml`
in the folder it runs from when there is one; after that, that folder's copy is not
read.

The deploy also gives each workflow folder a random `workflow_id` the first time it
deploys it, and keeps it in `workflows:`, keyed by the workflow's name in the group, its
folder's name and the start of its ID (`portfolio-3f9a2c1b`), with the folder's absolute
path. `workflows:` lists exactly the workflows deployed:

```yaml
workflows:
  portfolio-3f9a2c1b:
    path: /home/me/testing/portfolio
    workflow_id: 3f9a2c1b-...
```

A redeploy or sync of the folder keeps its ID; a copy of the folder gets its own. So two
folders of the same name, such as `~/testing/portfolio` and `~/production/portfolio`,
deploy into one group as two workflows. Agents are named `<name>.<agent>`, such as
`portfolio-3f9a2c1b.IntentAgent`.

- `canyonos config` views or edits `workflow_group.yaml` in the terminal and saves each
  change in place. It doesn't create the file or fill in defaults.
- After you edit either file in the record, `canyonos sync <workflow folder>...`
  applies it to the running workflow group.

With nothing deployed, changes apply on the next `canyonos deploy`.

## A small example

One agent that looks up stock prices, and the `Workflow` agent that takes each request
and calls it:

```yaml
agents:
  - name: PriceAgent
    entrypoint: agents/price_agent.py
    replicas: 2
    resources:
      cpu: 1
      memory: 256
    requirements: [yfinance]
    functions:
      - name: get_price
        arguments:
          - name: ticker
            type: str
        returns:
          type: dict

  - name: Workflow
    entrypoint: agents/workflow.py
    functions:
      - name: main
        arguments:
          - name: query
            type: str

endpoint:
  routes:
    - agent: Workflow
      method: main
```

CanyonOS runs two replicas of `PriceAgent`, the class of that name in
`agents/price_agent.py`, each with one CPU core and 256 MB of memory, and installs
`yfinance` into its image. Other agents call it through `get_price`. The CanyonOS API,
on port `8080`, runs `Workflow.main` for each `POST /<workflow_id>`, where
`<workflow_id>` is the ID the workflow group gave this folder; `canyonos deploy`
prints it.

The keys may come in any order.

## Agent entries

Everything CanyonOS runs is one entry under `agents:`. Its `type` picks the keys it
takes: `agent` (the default) is a Python class in your code, and `database` is a stock
database image, such as `postgres:16-alpine`.

Keys every entry takes:

| Key                | Default  | What it does                                                                                                                                              |
| ------------------ | -------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `name`             | required | The agent's name. Names are lowercased into the image tag, so `MapAgent` and `mapagent` in one file are rejected. Deployed as `<workflow>.<name>`.        |
| `type`             | `agent`  | `agent` or `database`                                                                                                                                     |
| `replicas`         | `1`      | How many replicas run at once, at least 1. A database runs exactly 1.                                                                                     |
| `resources.cpu`    | `1`      | CPU cores per replica, passed to `docker run --cpus`                                                                                                      |
| `resources.memory` | `512`    | Memory per replica in MB, passed to `--memory`                                                                                                            |
| `resources.gpu`    | none     | GPUs per replica, passed to `--gpus`. `0` means none.                                                                                                     |
| `stateful`         | `false`  | Send every call within one request to the same replica, for an agent that keeps state in memory between calls                                             |
| `env`              | `{}`     | Extra environment variables. On Docker and EC2 only database entries get them; on Kubernetes every entry does.                                            |

A `.` is written `--` in Docker names, so two database entries named `a.b` and `a--b`
are rejected too.

`canyonos deploy` writes the default `resources` into every entry, databases included,
so a database gets 1 CPU and 512 MB unless you set more.

Keys of `type: agent`:

| Key            | Default  | What it does                                                                                                                                             |
| -------------- | -------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `entrypoint`   | required | The `.py` file that holds the class named `name`, relative to the workflow root, with no `..`. `name` must be that class's name and a Python identifier. |
| `requirements` | `[]`     | The packages this agent's image installs, one PEP 508 requirement per item. See [Per-image requirements](#per-image-requirements).                       |
| `functions`    | `[]`     | The methods other agents and the endpoint can call; an agent without any cannot be called. See [Agent functions](#agent-functions).                      |

Keys of `type: database`:

| Key           | Default  | What it does                                                                                                                        |
| ------------- | -------- | ----------------------------------------------------------------------------------------------------------------------------------- |
| `image`       | required | The Docker image to pull. Nothing is built for a database.                                                                          |
| `db_port`     | `5432`   | On Docker, the host port, mapped to `5432` inside, so the image must listen on `5432`. On Kubernetes, the port the image listens on |
| `volume_path` | none     | A folder inside it whose data survives a redeploy. Required on Kubernetes.                                                          |

On Docker, `volume_path` is kept on the volume
`canyonos-<folder>-<id>-<workflow>--<name>-data`: the name the workflow group is named
after, the first 8 characters of `workflow_group_id`, the workflow folder's name, and
the entry's name in lowercase.

A database needs no code. Other agents find it in the routing table, the Redis hash
`routing_table:addresses`, which maps the entry's name, `<workflow>.<name>`, to a JSON list of `host:port`
strings. Every container reaches that Redis at `CANYONOS_REDIS_HOST` and
`CANYONOS_REDIS_PORT`, with the password in `CANYONOS_REDIS_PASSWORD`.

Use a database for state that must outlive a process, such as a framework's
checkpointer or memory store. Point that client at the database's address instead of
an in-process store, and the agent no longer needs `replicas: 1` to keep its state
consistent.

## Agent functions

`functions` lists the methods of the agent's stub, the class other agents call it
through. An agent that declares none gets a stub with nothing to call. How stubs are
built and used is in [Runtime contract](RUNTIME_CONTRACT.md#agent-functions-and-stubs).

```yaml
agents:
  - name: MetricsAgent
    entrypoint: agents/metrics_agent.py
    functions:
      - name: compute
        arguments:
          - name: ticker
            type: str
          - name: lookback_days
            type: int
        returns:
          type: dict
```

| Key                | Required | What it does                               |
| ------------------ | -------- | ------------------------------------------ |
| `name`             | yes      | The method's name                          |
| `arguments[].name` | yes      | An argument's name                         |
| `arguments[].type` | no       | The argument's type, written into the stub |
| `returns.type`     | no       | The type callers receive the result as     |

Every name is written into the stub as Python source, so it must be a Python identifier
that is not a keyword. Some names are also rejected:

| Name     | Also rejected                                                                                                                                          |
| -------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Agent    | `Future`, `inspect` and `isinstance`, which the stub uses itself                                                                                       |
| Function | A builtin type name such as `list` or `str` (it would shadow the type inside the class), a dunder such as `__init__`, or one already on the same agent |
| Argument | `self`, another argument's name, and `Future`, `inspect` and `isinstance`                                                                              |

A `type` becomes an annotation in a stub that imports nothing, so it must be built from
builtins: `bool`, `bytearray`, `bytes`, `complex`, `dict`, `float`, `frozenset`, `int`,
`list`, `object`, `set`, `str`, `tuple`, `None`, and compositions like `list[str]`,
`dict[str, int]`, `tuple[int, ...]` or `int | None`. `List[str]` or `Optional[str]` is
rejected. Stubs have no defaults, so every declared argument is required at the call
site.

`returns.type` decides what callers get. The result travels as text: a `dict` or `list`
JSON-encoded, anything else as a string. Callers get it back as the declared type: `dict`
and `list` from JSON, numbers and `bool` from their text. Without `returns.type`, callers
get the text; see [Results of agent calls](RUNTIME_CONTRACT.md#results-of-agent-calls).

## Per-image requirements

Each agent's image installs the platform's base list plus that entry's
`requirements`, and nothing else. Your application's `requirements.txt` and
`pyproject.toml` are not installed, and no image runs `pip install -e .`.

| Base package | Floor      | Cap  |
| ------------ | ---------- | ---- |
| `grpcio`     | `>=1.76.0` | `<2` |
| `protobuf`   | `>=6.31.1` | `<7` |
| `redis`      | `>=3.5`    | `<9` |

The cap is the next major version after the one the build has tested. Your list can ask
for a newer one, which only warns. A pin below the floor, such as `protobuf<5`, fails
the build before Docker runs. The LLM Gateway has its own virtualenv in the image, so
its pins never meet yours.

Declare every runtime distribution per entry, by the name PyPI installs, not the name
Python imports: `import yaml` installs as `PyYAML`, `import cv2` as `opencv-python`, and
`import speech_recognition` as `SpeechRecognition`. A wrong name passes the schema and
fails in the image build. Which versions to pin is in
[What a workflow needs](WORKFLOW_REQUIREMENTS.md#4-dependencies-declared-in-the-workflow-config).

To build an entry's list, follow module-level imports out of its entrypoint into the
copy. A package `__init__.py` on the way is real and runs first, so its imports count
too. Stop at another agent's `entrypoint`: that module is a stub in this image, so
nothing behind it runs here.

`requirements: []` on the endpoint's agent means that its module, and everything it
imports at module level, needs nothing beyond the base list. Every request starts in
that agent, so if it fails at import, the workflow cannot answer any request.

## Endpoint

`endpoint` is required. Its `routes` name the agent method the CanyonOS API serves over
HTTP:

```yaml
endpoint:
  routes:
    - agent: Workflow
      method: main
```

| Key               | Default  | What it does                                                                   |
| ----------------- | -------- | ------------------------------------------------------------------------------ |
| `routes[].agent`  | required | An entry of `type: agent`                                                      |
| `routes[].method` | required | One of that agent's `functions`, served at `POST /<workflow_id>` |

A folder is one workflow, so `routes` lists one route. It is served at
`POST /<workflow_id>` on the CanyonOS API, on its port (`8080` by default; see
[Ports a deploy opens](#ports-a-deploy-opens)).

What a request looks like and what it returns is in
[Runtime contract](RUNTIME_CONTRACT.md#endpoint).

### Webhooks

`webhooks` lets an outside service start the workflow by sending its webhook to the
CanyonOS API, at
`POST /v1/workflow-groups/<workflow_group_id>/workflows/<workflow_id>/webhooks/<provider>`:

```yaml
endpoint:
  routes: [...]
  webhooks:
    github: Workflow.on_github
    stripe:
```

Each key is a provider: `attio`, `calendly`, `clerk`, `discord`, `elevenlabs`,
`firecrawl`, `github`, `gitlab`, `linear`, `openai`, `resend`, `shopify`, `slack`,
`square`, `standard` (Standard Webhooks), `stripe`, `tailscale` or `vercel`. Its value is
the `<agent>.<method>` the webhook calls: a method of a `type: agent` entry, with one
argument, `event`. Left empty, as for `stripe` above, the webhook calls the route's
method, which then must take `event`. The service's signing secret (see
[Providers](#providers)) goes in the workflow's `.env`, or the workflow group's, as
`<PROVIDER>_WEBHOOK_SECRET`, such as `GITHUB_WEBHOOK_SECRET`.

For more settings, give a mapping instead:

```yaml
    github:
      method: Workflow.on_github
      events: [pull_request.labeled]
```

| Key      | Default                         | What it does                                                                                     |
| -------- | ------------------------------- | ------------------------------------------------------------------------------------------------ |
| `method` | the route's                     | The `<agent>.<method>` the webhook calls                                                         |
| `secret` | `${<PROVIDER>_WEBHOOK_SECRET}`  | The signing secret                                                                               |
| `events` | all                             | Event types to pass on, such as `pull_request.labeled`; others get a 200 and are dropped         |
| `url`    | optional                        | The URL you gave the service, when it differs from the one `canyonos deploy` prints (behind a tunnel or load balancer); Square signs it |

Webhook paths need no API key: the signature is checked instead, and a bad one gets a
401. An event the service sends again within 7 days is queued only once, and a body over
25 MiB gets a 413. The method gets one argument, `event`, where `data` is the service's
JSON body:

```python
{"provider": "github", "type": "pull_request.labeled", "id": "<delivery id>", "data": {...}}
```

`canyonos deploy` prints each webhook's URL; paste it into the service's webhook
settings. The URL starts with the CanyonOS API's address, so the service must be able to
reach it. On Kubernetes with `kubernetes.env_secret`, the upload can't read your Secret,
so the check that the secret is set runs in the cluster's build instead.

#### Providers

What to put in `<PROVIDER>_WEBHOOK_SECRET`, and what an event's `type` looks like, which
is what `events` matches:

| Provider     | Secret                                                         | Example `type`                                   |
| ------------ | -------------------------------------------------------------- | ------------------------------------------------ |
| `attio`      | The webhook's `secret`, returned when you create it            | `record.created`                                 |
| `calendly`   | The `signing_key` you set when you create the subscription     | `invitee.created`                                |
| `clerk`      | The endpoint's signing secret, `whsec_...`                     | `user.created`                                   |
| `discord`    | The application's public key                                   | `APPLICATION_COMMAND`, `APPLICATION_AUTHORIZED`  |
| `elevenlabs` | The webhook's secret, shown when you create it                 | `post_call_transcription`                        |
| `firecrawl`  | The account's webhook secret                                   | `crawl.page`                                     |
| `github`     | The secret you type when you add the webhook                   | `pull_request.labeled`: the event, then `action` |
| `gitlab`     | The secret token you type when you add the webhook             | `merge_request`                                  |
| `linear`     | The webhook's signing secret                                   | `Issue.create`: the resource, then `action`      |
| `openai`     | The webhook's signing secret, `whsec_...`                      | `response.completed`                             |
| `resend`     | The webhook's signing secret, `whsec_...`                      | `email.sent`                                     |
| `shopify`    | The app's client secret                                        | `orders/create`                                  |
| `slack`      | The app's signing secret, not a bot token                      | `app_mention`: the inner event's type            |
| `square`     | The subscription's signature key; also set `url` behind a tunnel or load balancer, since Square signs the URL | `payment.updated` |
| `standard`   | The `whsec_...` secret                                         | The body's `type`                                |
| `stripe`     | The endpoint's signing secret, `whsec_...`                     | `payment_intent.succeeded`                       |
| `tailscale`  | The webhook's secret, shown when you create it                 | `nodeCreated`                                    |
| `vercel`     | The webhook's secret, shown when you create it                 | `deployment.succeeded`                           |

## Router

`router` names a service that picks the model and provider of each model call the
workflow's agents make. Leave it out and every call goes out as your code wrote it.

```yaml
router:
  url: http://router.internal:9000
  picks: [provider]
```

| Key     | Default             | What it does                                       |
| ------- | ------------------- | -------------------------------------------------- |
| `url`   | required            | The router's base URL                              |
| `picks` | `[provider, model]` | What the router may pick: `provider`, `model`, or both |

Before each model call, the [LLM Gateway](LLM_GATEWAY.md) in the calling replica sends
`POST <url>/route` with the workflow group's `workflow_group_id`, `picks`, the calling
function as `<workflow>.<agent>.<function>`, the call's `model` and JSON `body`, and its
`request_id` and `future_id`. The router answers with a JSON object of `model`,
`provider`, or neither, and the gateway applies only the `picks` you listed:

- `model` sends the call to that model, as a
  [`switch_model` rule](LLM_GATEWAY.md#switching-model-on-spend) does: same provider and
  keys, and checked against `llms.yaml`. A model the request's max cost or a spend rule
  switched it to wins over the router's. A call the router's model refuses with a `4xx`
  is sent again on its own model.
- `provider` replaces the `provider` field of a call to OpenRouter.

A router that doesn't answer within 5 seconds, or answers with an error, leaves the call
as written. Every replica must reach `url`.

`canyonos deploy` registers the workflow group with each router its workflows name:
`POST <url>/register` with its `workflow_group_id`, its API key and `api_url`, where the
router reaches the CanyonOS API. With them, the router can read the workflow's finished
calls at
`GET /v1/workflow-groups/<workflow_group_id>/workflows/<workflow_id>/futures?finished_after=<epoch ms>`:
each call's function, parent, times, model, tokens, cached input tokens, the provider
that answered and its cost in US dollars. `canyonos stop` and `canyonos clean` send
`POST <url>/unregister` first. A router that doesn't answer either one only gets a
warning.

## Top-level keys

Every key at the top of either file. The workflow config takes only `agents`,
`endpoint` and `router`; the rest go in `workflow_group.yaml`, and in the workflow
config they are rejected. Any other key is rejected.

Where it runs, in `workflow_group.yaml`:

| Key                    | Default               | What it does                                                                                                                                                                    |
| ---------------------- | --------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `target`               | `docker`              | Who runs the workflow group: `docker` on the machine that runs `canyonos deploy`, or `kubernetes` with the `kubernetes:` block.                                                     |
| `kubernetes`           | none                  | Namespace, registry and other cluster settings; see [Kubernetes workflow group](KUBERNETES.md#configuration)                                                                        |
| `provider`             | `local`               | Where the agents run with `target: docker`: `local` (this machine), `ec2-pool` or `ec2-assign`, in any casing. See [Run it somewhere else](CONFIGURE.md#run-it-somewhere-else). |
| `deploy_mode`          | `distributed`         | `distributed` gives each agent its own container; `toy` puts a workflow's agents in one, deploying faster but with less granular scaling. On `target: docker`, toy needs `provider: local`. |
| `ec2-pool`             | none                  | The EC2 machines for `provider: ec2-pool`; see [EC2 workflow group](EC2.md#configuration)                                                                                           |
| `ec2-assign`           | none                  | Each agent's EC2 machine type for `provider: ec2-assign`; see [EC2 workflow group](EC2.md#configuration)                                                                            |
| `ssh_private_key_path` | `~/.ssh/canyonos_ec2` | The key for SSH to EC2 machines; see [EC2 workflow group](EC2.md#configuration)                                                                                                     |

What it runs, in the workflow config:

| Key        | Default  | What it does                                            |
| ---------- | -------- | ------------------------------------------------------- |
| `agents`   | required | The [agent entries](#agent-entries)                     |
| `endpoint` | required | The methods served over HTTP; see [Endpoint](#endpoint) |
| `router`   | none     | Picks each model call's model and provider; see [Router](#router) |

The rest, in `workflow_group.yaml`, have defaults that suit most workflow groups, so the file
`canyonos deploy` writes and the examples leave them out:

| Key                 | Default                        | What it does                                                                                                                                                                                                        |
| ------------------- | ------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `otel.destinations` | none                           | Other places telemetry is also sent; see [`otel.destinations`](#oteldestinations)                                                                                                                                   |
| `logs`              | `true`                         | Capture each agent's log lines with the call that wrote them. `false` keeps only errors.                                                                                                                            |
| `dashboard_port`    | `8081`, else the next free one | The local dashboard's port                                                                                                                                                                                          |
| `https`             | `false`                        | Serve the workflow calls over HTTPS on `443` too, with a public IP; needs an API key. See [Call it from a public site](EC2.md#call-it-from-a-public-site)                                                           |
| `redis.host`        | `localhost`                    | The Global Controller's Redis. It requires a password, which the Global Controller makes and keeps in the Redis container's environment; `canyonos stop` removes that container, and the next deploy makes a new one. |
| `redis.port`        | `6379`, else the next free one | Its port                                                                                                                                                                                                            |
| `redis.db`          | `0`                            | Its database number                                                                                                                                                                                                 |
| `poll_interval`     | `5`                            | Seconds between the Global Controller's checks that everything runs. Replicas get it as `CANYONOS_POLL_INTERVAL`.                                                                                                   |
| `cleanup_interval`  | `10`                           | Most seconds between passes that clear finished requests                                                                                                                                                            |
| `workflow_group_id`     | written by the first deploy    | Identifies the workflow group in its telemetry and its Docker names. Leave it out of a new workflow group, and don't change it.                                                                                            |

Leave `redis.port` and `dashboard_port` unset unless something needs a fixed port: a port you set is never moved, so a taken one stops the deploy.

### `otel.destinations`

Telemetry always goes to the local dashboard. List a destination here to also send it
to any other OpenTelemetry receiver.

```yaml
otel:
  destinations:
    - name: my-receiver
      protocol: http
      endpoint: https://otel.example.com
      headers: {}
```

| Key        | Default  | What it does                                                                    |
| ---------- | -------- | ------------------------------------------------------------------------------- |
| `name`     | required | A name unique in the list                                                       |
| `protocol` | required | `grpc`, `http` or `http/protobuf`                                               |
| `endpoint` | required | Where to send it. For `http`, the base URL; gRPC endpoints are used as written. |
| `headers`  | none     | Headers to send, such as an API key, as a mapping of strings                    |
| `insecure` | none     | `true` for a gRPC endpoint without TLS. HTTP destinations ignore it.            |
| `timeout`  | none     | Seconds to wait for each export                                                 |

For `http`, `/v1/traces`, `/v1/metrics` and `/v1/logs` are appended for you. An
endpoint that already ends in `/v1/traces` passes validation and then posts to
`/v1/traces/v1/traces`.

Only the Global Controller exports telemetry, so a destination only needs to be
reachable from it: on Docker, from the machine that runs `canyonos deploy`. It runs an
OpenTelemetry Collector for the destinations, and sends each request's traces and logs
when the request completes.

A destination on the local dashboard (`http://canyonos-dashboard-api:8080`) is ignored,
since the dashboard already gets everything. On Kubernetes, a destination on
`host.docker.internal` is skipped, and telemetry also goes to the
cluster's dashboard when it has one.

## Environment variables

Any string value can come from an environment variable, written as `${NAME}`:

```yaml
ec2-pool:
  region: ${EC2_REGION}
```

- The value comes from the workflow's `.env`, in its workflow folder (beside `.canyon`
  after `canyonos convert`), never in the record. In
  `workflow_group.yaml`, it comes from the `.env` beside it in the workflow group's
  record. A variable already set in the environment the config is read in keeps its own
  value.
- Numbers, such as `replicas` and ports, and booleans can't use a variable.
- A variable that isn't set stays as written, which is an error in a required key.

## Ports a deploy opens

With `target: docker`, a deploy opens these ports on the machine that runs
`canyonos deploy`, and no others:

| What                                                        | Setting          | Default                        | Open on         |
| ----------------------------------------------------------- | ---------------- | ------------------------------ | --------------- |
| The CanyonOS API, which serves every workflow's calls       | none             | `8080`, else the next free one | every interface |
| Redis                                                       | `redis.port`     | `6379`, else the next free one | `127.0.0.1`     |
| Each database                                               | its `db_port`    | `5432`                         | every interface |
| Dashboard, shared by every workflow                         | `dashboard_port` | `8081`, else the next free one | every interface |

The CanyonOS API and the dashboard are shared by every workflow group on the machine.
Agents open no port: the Global Controller reaches them over the workflow group's private
Docker network. Nor does the Global Controller, or the endpoint: the CLI and every
workflow call reach them through the CanyonOS API, which every Docker deploy starts. The
dashboard's own database opens none either: workflows reach it by name on their Docker
network, so a database of yours can keep `5432`.

With `provider: ec2-pool` or `ec2-assign`, each machine also opens `50051` and up for
its agents, on its private IP only; see [EC2 workflow group](EC2.md).

Every port is picked by these rules:

- **A port you set is never moved.** A taken `db_port` or `redis.port` stops the
  deploy with a message that names the setting; a taken `dashboard_port` stops only the
  dashboard. A `redis.port` held by this workflow group's own Redis, left by a
  deploy that crashed, is reused.
- **A port you didn't set** starts at the one it had last deploy, or its default. It
  moves to the next one that is free and that nothing else of CanyonOS on this machine
  holds or has picked: another workflow group's Redis, a Kubernetes port-forward, or the
  ports of the dashboard and the CanyonOS API. `canyonos deploy` says when Redis or the
  CanyonOS API moved.
- **Deploys started at the same moment** pick their ports one at a time, so each gets
  its own.
- **A port taken after it was picked**, by something outside CanyonOS, moves the
  dashboard or the CanyonOS API on to the next one by the same rules. Redis stops the
  deploy instead; deploying again picks another.
- **A dashboard already running** is reused on its own port. `canyonos deploy` warns
  when that isn't this workflow group's `dashboard_port`.

## Errors

`canyonos deploy` checks both files before it starts anything, and
`canyonos validate` runs the same check. A misspelled key, a value of the wrong type, or
an `entrypoint` that doesn't exist stops the deploy. Every problem is listed at once, as
`file:line: key: message`, so you can fix them all in one pass. A misspelled key names
the closest valid one. A workflow group setting in the workflow config is rejected with
`is a workflow group setting, shared by every workflow: set it in workflow_group.yaml`.

`canyonos sync` and `canyonos config` check the edited file too. When it has a problem,
a running workflow group keeps its current config.

Some keys are retired, and the error says what to do instead:

| Key                                                       | What to do                                                    |
| --------------------------------------------------------- | ------------------------------------------------------------- |
| `database`                                                | Remove it; telemetry is set under `otel:`                     |
| `project_id`                                              | Remove it; the workflow group's id is `workflow_group_id`             |
| `deployment_id`                                           | Rename it to `workflow_group_id`                              |
| `endpoint.api_port`                                       | Remove it; each workflow is called through the CanyonOS API at `/<workflow_id>` |
| `env_file`                                                | Remove it; the workflow's `.env` reaches the agents by itself |
| `ec2`                                                     | Rename it to `ec2-pool`                                       |
| `provider: EC2`                                           | Use `provider: ec2-pool`                                      |
| `ssh_private_key_path` under `ec2-pool:` or `ec2-assign:` | Move it to the top level                                      |
