<p align="center">
  <img src="https://raw.githubusercontent.com/CanyonCodeCoreAI/canyonos/main/.github/canyonos-banner.gif" alt="CanyonOS" width="720" height="123">
</p>

<p align="center">
  <a href="https://github.com/CanyonCodeCoreAI/canyonos/actions/workflows/ci.yml"><img src="https://github.com/CanyonCodeCoreAI/canyonos/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
  <a href="https://github.com/CanyonCodeCoreAI/canyonos/releases"><img src="https://img.shields.io/github/v/release/CanyonCodeCoreAI/canyonos?filter=v0.2.*&sort=semver&label=release" alt="Latest release"></a>
  <a href="https://github.com/CanyonCodeCoreAI/canyonos/actions/workflows/e2e.yml"><img src="https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12%20%7C%203.13%20%7C%203.14%20%7C%203.15-blue" alt="Python 3.10 to 3.15"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0-blue" alt="License: AGPL-3.0"></a>
</p>

[CanyonOS](https://canyonos.ai) is an open source platform that deploys, observes and scales a multi-agent application written in plain Python, with no SDK, no decorators and no tracing code, locally or on your own infrastructure.

Maintained by [Canyon Code](https://canyoncode.ai/).

## Core Features

- **Easy deployment**: Developers write agents in Python locally without any special features. CanyonOS instruments the code to simplify and automate the deploy.
- **Complete Observability**: All metrics, logs, and traces from your runtime are collected and displayed, with OTel compatibility allowing connection to any OTel-compatible frontend. The CanyonOS API keeps them in its database, and an optional dashboard shows them.
- **Fully Asynchronous**: Asynchronous execution for scale is built in, without modifying your workflow.
- **Non-invasive**: None of your existing code is changed. A new `.canyon` folder is created when building on top of an existing workflow.

## Why CanyonOS is Better

|                    | _Without_ CanyonOS                                           | _With_ CanyonOS                                                                                                                                                      | What you do with CanyonOS                                                                                                                                                                                         |
| ------------------ | ------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Existing workflows | Refactor the app into a service yourself                     | `canyonos convert` does this with your coding agent                                                                                                                  | Run one command and review: **around 10 to 20 minutes**, longer for larger repos; **none** if already in CanyonOS format ([Convert](docs/guides/CONVERT_WORKFLOW.md))                                             |
| Cloud machines     | Set up EC2 or ECS with Terraform, networking and permissions | `canyonos provision` creates an EC2 machine in your AWS account                                                                                                      | Run one command: **about 5 minutes** ([EC2](docs/guides/EC2.md))                                                                                                                                                  |
| Orchestration      | Set up Kubernetes or other infrastructure                    | `canyonos deploy` does this automatically                                                                                                                            | Run one command: **about 20 seconds** for a small workflow on your machine. On Docker or EC2, **around 2 to 5 minutes** first time, **about 1 minute** to redeploy; longer for more agents or larger dependencies |
| Security           | Build API-key auth and set up HTTPS                          | Built in: HTTPS (Enterprise), and an API key on the CanyonOS API ([API key](docs/guides/AUTHORIZATION.md))                                                           | Add `--api-key`: **about 1 minute**. HTTPS: **nothing to set up**                                                                                                                                                 |
| Testing            | Write tests and check the app handles load                   | `canyonos query` sends a request; CanyonOS is load tested, so a deploy handles concurrent requests without extra setup; the dashboard shows queues and replicas live | Run one command: **the workflow's own run time**                                                                                                                                                                  |
| Observability      | Add Langfuse or other observability platforms                | Built in, exports OTel anywhere                                                                                                                                      | Nothing: every deploy records it. To see it on the dashboard, deploy with `target: docker`                                                                                                                        |
| Async Execution    | Add Ray or other scaling frameworks                          | Built in, no code changes                                                                                                                                            | Nothing for parallel calls. To autoscale, a five-line `scaling.yaml`, **about 2 minutes** ([Scaling](docs/guides/SCALING.md))                                                                                     |
| Cost Transparency  | Difficult calculations and spreadsheets                      | Out of the box insights per workflow and per agent                                                                                                                   | Nothing to see cost. To cap it, one `llms.yaml` entry per model, **a few minutes**                                                                                                                                |

## Requirements

- Python 3.10+
- Agents run on Python 3.13 by default. For another one (3.10 to 3.15), add a `.python-version` file with that version, such as `3.12`, to your workflow folder. `canyonos new-app` and `canyonos quickstart` write one.
- _Optional_: A coding agent of your choice to convert an existing workflow

## Our Principles

### A workflow is a program that delivers an outcome, and each agent is a specialist it trusts with one step.

> > A **workflow** can be defined as a map or graph of **agents**. You can think of these as a group of distributed programs that accomplish a more complex task through coordinated effort. In CanyonOS, your workflow is represented by your workflow folder.

Your code says what the application does, and the config says how it runs: how many replicas, what resources, which models.

Each agent completes a specialized job. On Docker or Kubernetes, it runs and scales in its own containers. A few well-chosen agents are easier to run than many small ones. See our docs on [workflow design](docs/guides/WORKFLOW_DESIGN.md) for more information.

## Get started

### 1. Install CanyonOS

```bash
uv tool install canyonos
```

No uv? `pip install canyonos` works too. [Installation](docs/INSTALLATION.md#install)
also has Homebrew and an install script.

### 2. Run the guided first deploy

```bash
canyonos quickstart
```

It picks a sample workflow, deploys it on your machine and sends it a first request. On
macOS and Linux it needs nothing installed but CanyonOS, not even Docker; on Windows it
needs Docker. Its first workflow, Hello World, needs no key.

## Build a new workflow

Create a new directory and run `canyonos new-app`.

```bash
mkdir my-workflow
cd my-workflow
canyonos new-app
```

Each agent is a class in its own file under `agents/`.

> `agents/my_agent.py`

```python
class MyAgent:
    def run(self, query: str) -> str:
        return f"MyAgent got: {query}"
```

A workflow is also an agent. It receives the requests and calls the others.

> `agents/workflow.py`:

```python
from agents.my_agent import MyAgent

class Workflow:
    def main(self, query: str = "hello") -> dict:
        return {"answer": MyAgent().run(query=query)}
```

Deploy it from its folder:

```bash
canyonos deploy .
```

When the terminal shows **Deploy is live**, send it a request:

```bash
canyonos query "hello"
```

It ends with **Query answered** and the workflow's answer.

**Estimated time:** a small workflow is live in about 20 seconds. The first deploy on a
machine also waits for its downloads.

By default the workflow runs as a process on your machine,
[without Docker](docs/guides/LOCAL.md#without-docker): there is nothing to install but
CanyonOS, and no dashboard. With `target: docker`, which Windows needs, each agent runs
in its own container and the deploy starts the dashboard. That takes Docker, and a few
minutes the first time while Docker downloads the CanyonOS images. To use it, run
`canyonos stop` if the workflow is already up, then `canyonos deploy . --target docker`,
and choose **1. Deploy** when it shows each agent's resources.

### Call a model

Use the OpenAI SDK with CanyonOS model access, so your agents call models with
CanyonOS's model keys instead of your own:

```python
import os
from openai import OpenAI

client = OpenAI(
    base_url=os.environ["CANYONOS_MODEL_URL"],
    api_key=os.environ["CANYONOS_MODEL_KEY"],
)
client.chat.completions.create(model=os.environ["CANYONOS_MODEL_ID"], messages=[...])
```

List the three variables in the workflow's `.env.example`. Deployed through the
CanyonOS platform, they are set for you. On your own machines, put them in `.env`;
[CanyonOS model access](docs/guides/MODEL_ACCESS.md) says how to get a model key. Your own OpenAI-compatible provider, Anthropic or Bedrock
key also works, through the [LLM Gateway](docs/guides/LLM_GATEWAY.md).

For details on new workflows, read: [building a new workflow](docs/guides/FROM_SCRATCH.md).

For configuration, read: [workflow configuration](docs/guides/WORKFLOW_CONFIG.md).

## Convert an existing workflow

For an existing non-CanyonOS workflow, run `canyonos convert` in its folder, then deploy it and test it.
Converting needs a coding agent in your terminal, such as Claude Code, Codex, Gemini CLI
or Cursor CLI; [Convert an existing workflow](docs/guides/CONVERT_WORKFLOW.md) lists them
all.

```bash
cd your-workflow
canyonos convert
canyonos deploy . --api-key <your api key>
canyonos query "your query"
```

**Estimated time:** around 10 to 20 minutes to convert, longer for larger repos. For
example, in a measured run, converting the Agentless workflow (about 8,600 lines) took
about 9 minutes, and about 20 minutes of work in total from convert to its first result
on EC2, with no manual fixes. Then deploy and test as above.

The CanyonOS API, which your app and the dashboard call, answers only requests that
carry that key, as `Authorization: Bearer <your api key>`; see [API key](docs/guides/AUTHORIZATION.md).

The complete path, including credentials, requests, and cleanup, is in the
[CanyonOS documentation](https://canyonos.readthedocs.io/en/latest/). Start with
[Installation](docs/INSTALLATION.md) or [Start from scratch](docs/guides/FROM_SCRATCH.md).

## Commands

| Command    | What it does                                                                                                                 |
| ---------- | ---------------------------------------------------------------------------------------------------------------------------- |
| `deploy`   | Launch the workflow and start the CanyonOS API; with `target: docker`, also build an image per agent and start the dashboard |
| `stop`     | Stop the workflow group                                                                                                      |
| `serve`    | Open the dashboard on Docker or Kubernetes, signed in with this workflow group's API key                                     |
| `convert`  | Optional: convert an existing workflow to CanyonOS format using your coding agent                                            |
| `feedback` | Send feedback to developers                                                                                                  |

By default, `deploy` runs the workflow
[without Docker](docs/guides/LOCAL.md#without-docker). See the
[full list of CLI commands](docs/guides/CLI.md).

## Documentation

- [How it works](docs/HOW_IT_WORKS.md)
- [All guides](docs/guides/README.md)
- [Architecture](docs/architecture/README.md)
- [Contributing](CONTRIBUTING.md)

## Security and License

Report security issues as described in [SECURITY.md](SECURITY.md).

CanyonOS is licensed under the [GNU Affero General Public License v3.0](LICENSE).

## Citation

If you find CanyonOS useful for your research, please cite our related paper (Nalar):

```bibtex
@misc{laju2026nalar,
      title={Nalar: An agent serving framework},
      author={Marco Laju and Donghyun Son and Saurabh Agarwal and Nitin Kedia and Myungjin Lee and Jayanth Srinivasa and Aditya Akella},
      year={2026},
      eprint={2601.05109},
      archivePrefix={arXiv},
      primaryClass={cs.DC},
      url={https://arxiv.org/abs/2601.05109},
}
```
