# Configure your workflow

Your code says what the workflow does, and the files in its `config` folder say how it
runs. `canyonos new-app` creates it with `workflow_config.yaml`; `llms.yaml`,
`prompts.yaml` and `scaling.yaml` with their examples commented out; and a
`policy.yaml` that lets every request reach every agent. After `canyonos convert`, the
folder is `.canyon/config`.

The first `canyonos deploy` of a workflow copies that folder into its workflow group's
record, `~/.canyonos/workflows/<workflow group>/<workflow>/config/`, and that copy is
the one deployed from then on: edit it there. The CLI reads the folder's `config/` no
more, and warns on `deploy` and `sync` when it changed since. `<workflow>` is the workflow's
name under `workflows:` in the record's `workflow_group.yaml`; the deploy prints the
path.

| File                                                            | What it sets                                                                                         | Details                                                  |
| --------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------- | -------------------------------------------------------- |
| `workflow_config.yaml`                                          | The agents, their functions and packages, CPU, memory and GPU, and the endpoint's routes             | [Workflow config](WORKFLOW_CONFIG.md)                    |
| `llms.yaml`                                                     | Which models each agent may call, and the most one call may cost                                     | [LLM Gateway](LLM_GATEWAY.md)                            |
| `prompts.yaml`                                                  | The system prompt of each agent function, with versions                                              | [Prompt management](PROMPTS.md)                          |
| `scaling.yaml`                                                  | How many replicas each agent starts with, and when to add and remove replicas                        | [Autoscaling](SCALING.md)                                |
| `policy.yaml`                                                   | Which agents a request may reach                                                                     | [Policy](RUNTIME_CONTRACT.md#policy)                     |
| `governance.yaml`                                               | Per agent: refuse calls while an agent it needs is down, switch model or refuse past a spend, and hold calls for a reviewer | [Governance rules](RUNTIME_CONTRACT.md#governance-rules) |
| `.env`, in the workflow folder (beside `.canyon` after convert)  | Keys and other secrets, such as the [CanyonOS model access](MODEL_ACCESS.md) variables               | [What `.env` is for](BUILD_ARTIFACT.md#what-env-is-for)  |
| `workflow_group.yaml`, in the workflow group's record, `~/.canyonos/workflows/<workflow group>/` | Where every workflow's agents run, the ports, Redis and telemetry, for the whole workflow group           | [Top-level keys](WORKFLOW_CONFIG.md#top-level-keys)      |

## Apply a change

| You changed                      | Run                                                          |
| -------------------------------- | ------------------------------------------------------------ |
| Settings, in the terminal        | `canyonos config`, then `canyonos sync <workflow folder>...` |
| A file in the record's `config/` | `canyonos sync <workflow folder>...`                         |
| Your code or `.env`              | `canyonos deploy <workflow folder>...`                       |

**Estimated time:** each change on this page is one file edit and one command, a few
minutes at most.

`canyonos config` and `canyonos sync` apply to a deploy on Docker; on Kubernetes, run
`canyonos deploy` again. With nothing deployed, every change applies on the next
`canyonos deploy`. Prompts, scaling and spend rules can also be changed on the
[dashboard](DASHBOARD.md) while the workflow runs.

## Give an agent more

More CPU and memory make each copy faster. In the agent's entry in the workflow config:

```yaml
  - name: MyAgent
    entrypoint: agents/my_agent.py
    resources:
      cpu: 2          # cores, default 1
      memory: 1024    # MB, default 512
```

Add `gpu: 1` under `resources` for an agent that needs a GPU.

On Docker, `canyonos deploy` also shows these per agent before it starts, so you can
change them there.

More copies handle more requests at once. Each agent starts at its workflow's
`min_replicas` (see [Scale with load](#scale-with-load)), or one copy without a policy.

## Limit what a model call costs

In `llms.yaml`, list a model and the agents that may call it, each with the most one
call may cost in US dollars:

```yaml
haiku:
  model_id: us.anthropic.claude-haiku-4-5-20251001-v1:0
  max_tokens: 1024
  agents:
    MyAgent: 0.01
```

Once a model is listed with `agents`, only those agents may call it. A model that isn't
listed stays open to every agent. See [LLM Gateway](LLM_GATEWAY.md).

## Scale with load

In `scaling.yaml`:

```yaml
scaling:
  min_replicas: 1
  max_replicas: 4
  metric: requests_per_minute_per_replica
  scale_up_above: 10
  scale_down_below: 1
```

Each agent is measured on its own load. See [Autoscaling](SCALING.md).

## Run it somewhere else

By default, the workflow group runs on this machine
[without Docker](LOCAL.md#without-docker), with `target: venv` in `workflow_group.yaml`.
`target: docker` runs each agent in its own container and starts the dashboard. With it,
`provider` decides where the agents run: `local` (this machine, the default), or
`ec2-pool` and `ec2-assign` for EC2 machines.
`target: kubernetes` moves the whole workflow group to a Kubernetes cluster; Kubernetes
deploys don't support multi-folder workflow groups yet. See
[Local](LOCAL.md), [EC2](EC2.md) and [Kubernetes](KUBERNETES.md).
