# What CanyonOS offers

Running a multi-agent workflow in production usually takes several tools. CanyonOS
covers them in one install.

| Job                    | What you'd usually add                            | What CanyonOS does                                                                                                                                                       | What you do                                                                      |
| ---------------------- | ------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------- |
| Convert an existing app | Refactor the app into a service yourself          | [`canyonos convert`](CONVERT_WORKFLOW.md) does it with your coding agent and validates the result                                                                       | One command: around 10 to 20 minutes, longer for larger repos; none if already in CanyonOS format |
| Create cloud machines  | Terraform, networking and permissions             | [`canyonos provision`](EC2.md) creates an EC2 machine in your AWS account                                                                                                | One command: about 5 minutes                                                     |
| Run and scale agents   | Compose files or Kubernetes YAML                  | Builds an image per agent, runs its replicas on Docker, EC2 or Kubernetes, and [adds or removes replicas](SCALING.md) with load                                          | Run `canyonos deploy`. To autoscale, a five-line `scaling.yaml`, about 2 minutes |
| Run agents in parallel | A task queue or async code                        | A call to another agent returns a `Future` at once, so agents run in parallel without async code                                                                         | Nothing: call the other agent as a function                                      |
| Serve the workflow     | A web server and a job queue                      | An HTTP endpoint that answers with a `request_id` at once, and the result on `GET /status/<request_id>`                                                                  | Nothing: every deploy has it. `--api-key` on the deploy to require a key, about 1 minute; HTTPS built in (Enterprise)         |
| Human in the loop      | Code to pause a run, save its state and resume it | When an agent asks a question, such as with `input()` or LangGraph's `interrupt()`, the request pauses until the caller [answers](RUNTIME_CONTRACT.md#asking-the-person) | Nothing beyond the question in your code                                         |
| Control model calls    | An LLM proxy                                      | A [gateway](LLM_GATEWAY.md) in every replica: which agents may use a model, a cost cap per call and per request, spend rules that refuse, pause or switch model, and a [router](WORKFLOW_CONFIG.md#router) of yours that picks each call's model and provider | One `llms.yaml` entry per model, a few minutes                                   |
| Manage prompts         | A prompt registry                                 | [Prompt versions](PROMPTS.md) on the dashboard; agents switch to the live version within seconds, without a redeploy                                                     | One `prompts.yaml` entry per agent function, or edit it on the dashboard         |
| Observe                | A tracing tool                                    | Each request's traces, model calls, tokens, cost, logs and errors in the CanyonOS API, an optional [dashboard](DASHBOARD.md) to read them, and OpenTelemetry export      | Nothing: the deploy starts the dashboard                                         |

## Works with

| What                    | With                                                                                                                                                                   |
| ----------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Agent code              | Plain Python, LangGraph and the OpenAI Agents SDK, including their [human-in-the-loop](RUNTIME_CONTRACT.md#asking-the-person) calls                                    |
| Model providers         | Any OpenAI-format API, Anthropic and AWS Bedrock, through the [LLM Gateway](LLM_GATEWAY.md)                                                                            |
| Where it runs           | Docker on your machine ([Local](LOCAL.md)), [EC2](EC2.md), or a [Kubernetes](KUBERNETES.md) cluster                                                                    |
| Observability backends  | The CanyonOS API and its optional [dashboard](DASHBOARD.md), plus any [OpenTelemetry receiver](WORKFLOW_CONFIG.md#oteldestinations), such as Langfuse or Arize Phoenix |
| Coding agents (convert) | Claude Code, Codex, Gemini CLI, Cursor CLI and ten more, for [`canyonos convert`](CONVERT_WORKFLOW.md)                                                                 |

To try it, [start from scratch](FROM_SCRATCH.md), or check an existing app against
[What a workflow needs](WORKFLOW_REQUIREMENTS.md).
