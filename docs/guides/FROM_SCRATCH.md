# Build a workflow from scratch

`canyonos new-app` writes a starter workflow: your agents' code in `agents/`, and how
they run in `config/`, with a template for every file. This guide fills it in, step by
step.

You need CanyonOS [installed](../INSTALLATION.md). By default the workflow runs
[without Docker](LOCAL.md#without-docker); [step 6](#6-choose-where-it-runs) has the other
places it can run.

## 1. Create the layout

```bash
mkdir my-workflow
cd my-workflow
canyonos new-app
```

`new-app` only works in an empty folder. It writes:

```text
my-workflow/
├── agents/
│   ├── my_agent.py
│   └── workflow.py
├── config/
│   ├── workflow_config.yaml
│   ├── llms.yaml
│   ├── policy.yaml
│   ├── prompts.yaml
│   └── scaling.yaml
├── .env.example
├── .gitignore
└── .python-version
```

| File                          | What it's for                                     | Step                                            |
| ----------------------------- | ------------------------------------------------- | ----------------------------------------------- |
| `agents/*.py`                 | Your agents, one class per file                   | [2](#2-write-your-agents)                       |
| `config/workflow_config.yaml` | The workflow config: your agents and how they run | [3](#3-list-your-agents-in-the-workflow-config) |
| The other files in `config/`  | Models, prompts, scaling and access; all optional | [4](#4-turn-on-what-you-need-optional)          |
| `.env.example`                | The names of the keys your agents need            | [5](#5-add-your-keys)                           |

The starter workflow runs as it is. To see it work before you change anything, go
straight to [7. Run it](#7-run-it), then come back to step 2.

## 2. Write your agents

Each agent is a class in its own file under `agents/`. The template's
`agents/my_agent.py` shows the shape:

```python
# The class name must match the agent's `name` in config/workflow_config.yaml.
class MyAgent:
    def run(self, query: str) -> str:
        return f"MyAgent got: {query}"
```

One agent receives the requests and calls the others. In the template that is
`agents/workflow.py`:

```python
# The agent the endpoint serves: `POST /<workflow_id>` runs `Workflow.main`.
from agents.my_agent import MyAgent


class Workflow:
    def main(self, query: str = "hello") -> dict:
        return {"answer": MyAgent().run(query=query)}
```

Replace these with your own agents in the same shape. To call another agent, import its
class and call its method with keyword arguments, then use what it returns as you would
any return value. Each call returns at once, so several calls run at the same time,
and CanyonOS waits for a result only at the first line that needs it; see
[Results of agent calls](RUNTIME_CONTRACT.md#results-of-agent-calls).

## 3. List your agents in the workflow config

Every agent needs an entry in `config/workflow_config.yaml`. This is the template's,
with one more agent added: `ResearchAgent`, in `agents/research_agent.py`, which needs
the `openai` package, two replicas and more memory. It is only an example: the template
has no such file, and [step 5](#5-add-your-keys) shows its code. Add an entry like it
for each agent you write:

```yaml
agents:
  - name: MyAgent
    entrypoint: agents/my_agent.py
    functions:
      - name: run
        arguments:
          - name: query
            type: str
        returns:
          type: str

  - name: ResearchAgent
    entrypoint: agents/research_agent.py
    requirements:
      - openai
    resources:
      cpu: 2
      memory: 1024
    functions:
      - name: research
        arguments:
          - name: topic
            type: str
        returns:
          type: str

  - name: Workflow
    entrypoint: agents/workflow.py
    functions:
      - name: main
        arguments:
          - name: query
            type: str
        returns:
          type: dict

endpoint:
  routes:
    - agent: Workflow
      method: main
```

What each setting does:

| Setting           | What it does                                                                                | Default          |
| ----------------- | ------------------------------------------------------------------------------------------- | ---------------- |
| `name`            | The agent's name; must equal the class name in its file                                     | required         |
| `entrypoint`      | The file that holds the class                                                               | required         |
| `functions`       | The methods others may call, with each argument's type                                      | none             |
| `requirements`    | The Python packages this agent needs, like `openai` or `pandas==2.2.3`                      | none             |
| `resources`       | `cpu` cores, `memory` in MB and `gpu` count for each copy                                   | `1`, `512`, none |
| `endpoint.routes` | The methods a request runs: `POST /<workflow_id>` runs `Workflow.main`                      | required         |

The keys can come in any order. Every other setting has a default that suits most
workflows; [Workflow config](WORKFLOW_CONFIG.md) lists them all. Each agent runs one
copy; to run more, set `min_replicas` in `scaling.yaml` (step 4).

## 4. Turn on what you need (optional)

`llms.yaml`, `prompts.yaml` and `scaling.yaml` hold commented examples: uncomment what
you want. `policy.yaml` starts by letting every request reach every agent; edit its rules
to restrict that. Some can also be changed on the [dashboard](DASHBOARD.md) while the
workflow runs:

| File           | Use it to                                                  | On the dashboard                                                              | Details                              |
| -------------- | ---------------------------------------------------------- | ----------------------------------------------------------------------------- | ------------------------------------ |
| `llms.yaml`    | Limit which models an agent may call and what a call costs | No                                                                            | [LLM Gateway](LLM_GATEWAY.md)        |
| `prompts.yaml` | Keep system prompts outside your code, with versions       | Edit them and make a new version live, once they're in the file               | [Prompt management](PROMPTS.md)      |
| `scaling.yaml` | Add and remove copies of each agent with its load          | Add or change the policy; the next deploy or sync replaces it with the file's | [Autoscaling](SCALING.md)            |
| `policy.yaml`  | Restrict which agents a request may reach                  | No                                                                            | [Policy](RUNTIME_CONTRACT.md#policy) |

The dashboard's **Governance** page also sets spend rules for each agent, such as
refusing calls or switching model above a cost, with no file needed.

## 5. Add your keys

```bash
cp .env.example .env
```

Put the keys your agents read in `.env`. Every agent gets them as environment
variables. An agent that calls no model needs none.

To call a model, use CanyonOS model access: the OpenAI SDK, with CanyonOS's model keys
instead of your own. `ResearchAgent` from step 3 would call it like this:

```python
import os
from openai import OpenAI


class ResearchAgent:
    def research(self, topic: str) -> str:
        client = OpenAI(
            base_url=os.environ["CANYONOS_MODEL_URL"],
            api_key=os.environ["CANYONOS_MODEL_KEY"],
        )
        reply = client.chat.completions.create(
            model=os.environ["CANYONOS_MODEL_ID"],
            messages=[{"role": "user", "content": f"Research {topic}."}],
        )
        return reply.choices[0].message.content
```

List the three variables in `.env.example`. Deployed through the CanyonOS platform,
they are then set for you. On your own machines, set them in `.env`, with a model key
from [CanyonOS model access](MODEL_ACCESS.md):

```bash
CANYONOS_MODEL_URL=https://app.canyonos.ai/gateway/v1
CANYONOS_MODEL_KEY=<your CanyonOS model key>
CANYONOS_MODEL_ID=<the model to call>
```

Your own OpenAI-compatible provider, Anthropic or Bedrock key also works, through the
[LLM Gateway](LLM_GATEWAY.md).

## 6. Choose where it runs

By default the workflow runs locally, without Docker: for that, go on to
[step 7](#7-run-it). To run it somewhere else, set that up first:

| Where                | What to do                                                                                                                             | Details                     |
| -------------------- | -------------------------------------------------------------------------------------------------------------------------------------- | --------------------------- |
| Locally, with Docker | Set `target: docker` in `workflow_group.yaml`                                                                                          | [Local](LOCAL.md)           |
| Locally, without Docker | Nothing; it's the default: no Docker, Postgres or Redis needed, the quickest way to try it | [Without Docker](LOCAL.md#without-docker) |
| EC2                  | Run `canyonos provision` to create a machine on AWS to deploy from, copy the workflow there, and set `provider` in `workflow_group.yaml`   | [EC2](EC2.md)               |
| Kubernetes           | Set `target: kubernetes` in `workflow_group.yaml` for your cluster; `canyonos provision local` makes a local one to try it                  | [Kubernetes](KUBERNETES.md) |

[Where a workflow deploys](LOCAL.md#where-a-workflow-deploys) explains the `target` and
`provider` settings behind these.

The next steps are for this machine and EC2. On Kubernetes, see
[Kubernetes](KUBERNETES.md); Kubernetes deploys don't support multi-folder workflow
groups yet.

## 7. Run it

```bash
canyonos validate                         # check the layout and the workflow config
canyonos deploy . --api-key <your api key>  # deploy and keep it running
canyonos query "your query"                # send one request
```

`<your api key>` is any string you choose. `--api-key` sets it as the key every request
must carry; later deploys reuse it (see [API key](AUTHORIZATION.md)).

On Docker and EC2, `canyonos deploy` first shows each agent's CPU, memory, GPU and
replicas. Choose **1. Deploy**, or **2. Configure an agent** to change them first. When
the terminal shows **Deploy is live**, the workflow is up. `canyonos query` then ends
with **Query answered** and the workflow's answer.

The deploy keeps the workflow group's `workflow_group.yaml` in its record,
`~/.canyonos/workflows/my-workflow-<id>/`, not in `my-workflow/`, and copies `config/`
there on the first deploy; from then on, edit the record's copy (see
[Configure your workflow](CONFIGURE.md)). What it deploys with, defaults included, is
saved in the record's workflow config.

To send a request yourself, use the key and the `workflow_id` the deploy prints and
keeps in the record's `workflow_group.yaml`:

```bash
curl -X POST http://127.0.0.1:8080/<workflow_id> \
  -H "Authorization: Bearer <your api key>" \
  -H "Content-Type: application/json" \
  -d '{"query": "your query"}'
```

It answers with a `request_id`. Get the result with:

```bash
curl -H "Authorization: Bearer <your api key>" http://127.0.0.1:8080/status/<request_id>
```

### Watch it on the dashboard

On Docker and EC2, the deploy starts the [dashboard](DASHBOARD.md) at
`http://127.0.0.1:8081`; [without Docker](LOCAL.md#without-docker) there is none. Open it
to see each request, the agents it reached, its model calls and their cost. If the
dashboard isn't running, start it on its own:

```bash
canyonos serve
```

## 8. Stop

```bash
canyonos stop     # stop the workflow group; on Docker, keep the images for a quick redeploy
canyonos clean    # on Docker, also remove the agents' images
```

## Estimated time

Most of the time goes into your agents' code. The CanyonOS part is short:

| Step                     | Your time                                  | Waiting                                                                                                 |
| ------------------------ | ------------------------------------------ | ------------------------------------------------------------------------------------------------------- |
| 1. Create the layout     | One command                                | None                                                                                                    |
| 3. List your agents      | One entry per agent in the workflow config | None                                                                                                    |
| 4. Turn on what you need | A few minutes per file                     | None                                                                                                    |
| 5. Add your keys         | About a minute                             | None                                                                                                    |
| 6. Choose where it runs  | Nothing for this machine, without Docker   | None                                                                                                    |
| 7. Run it                | Three commands                             | About 20 seconds for a small workflow, longer the first time; see [Local](LOCAL.md#check-it) for Docker |

## Next

- [Configure your workflow](CONFIGURE.md): change settings and apply them to a running
  deploy.
- [Dashboard](DASHBOARD.md): find a request and read what each page shows.
