# Examples

We have 5 example workflows listed below. All of these workflows would work immediately with canyonos, following our design philosophy.

Each example is a folder with a `workflow_group.yaml` and the workflow inside it, a folder of agent code named after the example. Deploy one from its folder, so the new workflow group starts from that `workflow_group.yaml`, for example:

```bash
cd examples/portfolio
canyonos deploy portfolio
```

Each workflow answers at `POST /<workflow_id>`, the ID `canyonos deploy` prints and keeps in the workflow group's record, `~/.canyonos/workflows/<workflow group>/`. The first deploy copies the example's `workflow_group.yaml` and each workflow's `config/` there, and later deploys read only the record's copies: edit those. To redeploy from anywhere else, name the workflow group: `canyonos deploy --workflow-group <workflow group>`; `canyonos list` shows its name.

Helloworld: No LLM involved, merely returns Hello World. The first step in building a workflow! Runs on this machine.

Helloworld-ec2-assign: Helloworld set up to run each replica on an EC2 machine of its own (`provider: ec2-assign`). See [EC2 workflow group](../docs/guides/EC2.md#quick-start).

Portfolio: Manages your portfolio for you. You can state some holdings in plain English, and it will fetch each stock's price history, compute its returns and risk, roll that up into a risk profile for the whole portfolio, and write you a short briefing on it. 

PR review: Reviews a pull request with three agents: one runs the tests, one reviews the change with an LLM, one merges it. Its `pr_review/config/governance.yaml` refuses the merge while the test runner is down and moves the review to a cheaper model once it has spent more than $5.

Model access: One agent that calls a model through CanyonOS model access, with the OpenAI SDK and the `CANYONOS_MODEL_URL`, `CANYONOS_MODEL_KEY` and `CANYONOS_MODEL_ID` variables. Needs a CanyonOS model key.

All of them can be deployed on the same machine at once: each deploy picks free ports for its endpoint and Redis, and `canyonos deploy` prints the address to call.
