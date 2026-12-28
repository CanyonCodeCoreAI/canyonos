# How it works

A map of CanyonOS: the parts, what each one does, and where to read more. For how each
part works inside, see [Architecture](architecture/README.md).

## The big picture

You run `canyonos deploy <workflow folder>...` from any folder. It starts the CanyonOS
API, on port `8080`, its database and, on Docker, the dashboard. The API starts the
Global Controller, and the Global Controller starts everything else: your agents and
Redis to keep track of them. A request comes in through the API, which sends it to a
replica of the agent that serves it. Your agents call each other to answer it, and every
step is recorded in the API's database. The dashboard is optional: a web app that reads
the API, as your own app or a script can. On Kubernetes, the CanyonOS operator in the
cluster starts these parts instead; see [Where it runs](#where-it-runs).

The CLI and the API call what one `canyonos deploy` starts a *workflow group*: one
Global Controller and Redis for every workflow folder it names. Its ID is the
`workflow_group_id` the first deploy writes into its `workflow_group.yaml`, which the
CLI keeps in the workflow group's record, `~/.canyonos/workflows/<workflow group>/`.
One CanyonOS API serves every workflow group on the machine.

![canyonos deploy starts the Global Controller, which builds and starts your workflow's agent replicas, sends telemetry to the CanyonOS API and keeps shared state in Redis. Your app sends a request to the Endpoint, which routes it to Agent A; Agent A calls Agent B, and each agent's LLM Gateway sends its model calls to the model providers.](images/how-it-works.svg)

## The parts

| Part                  | What it does                                                                                                      | Read more                                                          |
| --------------------- | ----------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------ |
| CLI                   | The `canyonos` commands you run: deploy, test, stop, logs and the rest                                            | [CLI reference](guides/CLI.md)                                     |
| Workflow config       | Lists a workflow's agents, what each one installs and runs on, and the methods the endpoint serves                | [Configure your workflow](guides/CONFIGURE.md)                     |
| Workflow group config | `workflow_group.yaml`: where the workflow group runs, and the settings all its workflows share                    | [Configure your workflow](guides/CONFIGURE.md)                     |
| Global Controller     | Starts the agents, on Docker from an image it builds for each, and replaces any that fail                         | [Controller](architecture/CONTROLLER.md)                           |
| Agents and replicas   | A replica is one copy of an agent, in a container of its own; without Docker, a workflow's agents share a process | [Autoscaling](guides/SCALING.md)                                   |
| CanyonOS API          | Takes requests on port `8080` that carry the workflow group's API key, and keeps every workflow's data            | [API key](guides/AUTHORIZATION.md)                                 |
| Endpoint              | The routes the API serves for each workflow; the API sends each request to the agent that serves it               | [Endpoint](guides/RUNTIME_CONTRACT.md#endpoint)                    |
| Local Controller      | Runs in every replica and carries calls between agents                                                            | [Controller](architecture/CONTROLLER.md)                           |
| LLM Gateway           | Runs in every replica, takes every model call, records tokens and cost, and applies your limits                   | [LLM Gateway](guides/LLM_GATEWAY.md)                               |
| Model access          | CanyonOS's model gateway: agents call models with its keys, through the OpenAI SDK                                | [Model access](guides/MODEL_ACCESS.md)                             |
| Redis                 | Keeps track of the running replicas and the requests in flight                                                    | [Controller](architecture/CONTROLLER.md)                           |
| Database              | The CanyonOS API's Postgres: workflow groups, requests, traces, logs, metrics and prompts                         | [Use your own Postgres](guides/DASHBOARD.md#use-your-own-postgres) |
| Dashboard             | Optional web app on the API: shows requests, traces, logs, metrics, prompts and spend                             | [Dashboard](guides/DASHBOARD.md)                                   |

## Where it runs

| Where                                | What runs there                                                                               | Read more                                        |
| ------------------------------------ | --------------------------------------------------------------------------------------------- | ------------------------------------------------ |
| Locally, without Docker, the default | Everything but the dashboard; each workflow's agents share one process, and no image is built | [Without Docker](guides/LOCAL.md#without-docker) |
| Locally, with Docker                 | Everything                                                                                    | [Local](guides/LOCAL.md)                         |
| EC2                                  | Your agents, on EC2 machines; the rest stays on the machine that runs the deploy              | [EC2](guides/EC2.md)                             |
| Kubernetes                           | Everything, in a namespace it may share, run by the CanyonOS operator                         | [Kubernetes](guides/KUBERNETES.md)               |

## Next

- Build a workflow [from scratch](guides/FROM_SCRATCH.md), or
  [convert an existing one](guides/CONVERT_WORKFLOW.md).
- See [What CanyonOS offers](guides/COMPARISONS.md) for what it covers and works with.
