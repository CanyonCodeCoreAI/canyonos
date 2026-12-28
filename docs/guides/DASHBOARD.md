# Dashboard

The dashboard shows what your deployed workflows are doing: each request with its
traces, model calls and cost, and the logs, errors and resource use behind them. You can
also change prompts, scaling and spend rules while a workflow runs. This page covers the
dashboard a Docker deploy starts on your machine; for the one on a cluster, see
[Kubernetes workflow group](KUBERNETES.md#dashboard).

The dashboard is optional. It is a web app on the CanyonOS API, which keeps all of this
in its database and serves it to any client: your own app, a script or a bot can read
and change the same data through the API, with the same [API key](AUTHORIZATION.md).

## Open it

With `target: docker`, `canyonos deploy` starts the dashboard and prints its address:
`http://127.0.0.1:8081`, or the next free port if `8081` is taken. On an EC2 machine, the
address uses the machine's public IP. A deploy
[without Docker](LOCAL.md#without-docker), the default, has no dashboard. To open
the dashboard, starting it if it's down:

```bash
canyonos serve
```

To use another port, set `dashboard_port` in `workflow_group.yaml`. One dashboard serves
every workflow group on the machine, so a dashboard that is already running keeps its port.
[Ports a deploy opens](WORKFLOW_CONFIG.md#ports-a-deploy-opens) says
what happens when the port you set is taken.

`canyonos stop` stops the dashboard, with the CanyonOS API and its database, when no
other workflow group is running, and keeps their data for the next start.
`canyonos clean --all` removes them and their data.

## Find a request

Each workflow group is listed under **Workflow groups**, named after its folder. Select it
to open its **Status** page, then go to **Costs** and choose **Per-Query view** to see
each request with its status, cost and latency.

Each request is listed by the `request_id` the CanyonOS API returned for it. Hover over
an ID to see it in full.

Every page shows the last 7 days at first. Use the time window control to change that.

## What each page shows

The pages are in the order the sidebar lists them under each workflow group.

| Page       | What it shows                                                                                                                                                         |
| ---------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Status     | Whether the workflow is running, its routes, replicas, agents, active requests and errors in the last 24 hours, and buttons to stop it, start it again, and delete it |
| Costs      | Query count, spend, tokens and cost per query, in a **Per-Agent view** and a **Per-Query view**                                                                       |
| Traces     | Traffic, p95 latency, and one row per request with its LLM calls, cost and duration. **LLM calls** lists every model call; expand one to see its input and output     |
| Errors     | Errors grouped by type and by agent, and the full list                                                                                                                |
| Metrics    | CPU and other resource use for each machine and each agent                                                                                                            |
| Logs       | Log lines, which you can filter by agent and by replica                                                                                                               |
| Prompts    | Each agent function's prompt and its versions, named `<workflow>.<agent>.<function>`                                                                                  |
| Scaling    | Each workflow's scaling policy, and each of its agents' replicas and load                                                                                             |
| Governance | Each agent, the agents it calls, whether it is up, and its spend against its caps                                                                                     |
| Budget     | The workflow's default max cost per request, what a request does before passing it, and each request's cost, with **Approve** and **Stop** for paused ones            |

**Stop workflow** on **Status** stops each of the workflow's agents, as **Stop agent**
does on **Governance**. The other workflows of its workflow group keep running, and it
needs no workflow folder. The workflow stays stopped through reloads and redeploys until
you press **Start workflow**; only an agent that a redeploy adds starts. The workflow
group's Global Controller, Redis and any `ec2-pool` machines keep running, also when all
its workflows are stopped: `canyonos stop <workflow group>` removes them, from any folder.

**Delete workflow** removes a stopped workflow and its telemetry from the CanyonOS API's
database, and can't be undone. It doesn't touch its folder. Its workflow group still has
the workflow, so the next deploy of the group lists it again, with no history. On
Kubernetes, so does a restart of the CanyonOS API.

## Change a running workflow

The last four pages change a workflow while it runs:

- **Prompts**: edit a prompt, save it as a new version, and make that version live.
  Edits are not written back to `prompts.yaml`. See
  [Prompt management](PROMPTS.md#change-a-prompt-while-the-workflow-runs).
- **Scaling**: change the thresholds and the minimum and maximum replicas. A change
  applies on the next poll and is lost on the next reload unless you copy it into
  `scaling.yaml`. See
  [Autoscaling](SCALING.md#change-the-policy-while-the-workflow-runs).
- **Governance**: open an agent to choose the agents it requires, set its spend rules
  (refuse calls, or switch model above a threshold), or stop and start it. A stopped
  agent stays at 0 replicas through scaling and reloads until you start it. Rules apply
  on the controller's next poll. See
  [Governance rules](RUNTIME_CONTRACT.md#governance-rules).
- **Budget**: set the default max cost of a request and `on_max_cost`, what a request
  does before a model call that might pass it, and approve or stop a request that is
  paused, waiting for that answer. See [LLM Gateway](LLM_GATEWAY.md).

## Who can open it

Each workflow group has its own API key, the one it was deployed with. Once any workflow
group has one, the dashboard asks for a key before it shows anything, and shows the
workflows of the workflow groups that key opens, the ones deployed with no key included;
its API, the CanyonOS API on port `8080`, takes the key from scripts the same way.
`canyonos serve` signs you in with the key of the workflow group you run it from. A
workflow group with no key is open: anyone who reaches either port can read and change
it. Both ports listen on every interface.

```bash
canyonos deploy . --api-key <your api key>   # set or replace this workflow group's key
canyonos deploy . --no-api-key               # remove it: the workflow group opens for anyone
```

How to set, send and replace a key is in [API key](AUTHORIZATION.md).

The CanyonOS API also keeps each workflow group's Redis password for its `dashboard`
user, encrypted with `REDIS_PASSWORD_ENCRYPTION_KEY`, and won't start without that key
(32 characters or more). After a rotation it reads the new password from the workflow
group's Global Controller. `canyonos serve` makes the key once and keeps it in
`~/.canyonos/stack/.env`.

## Keep metrics longer

The CanyonOS API keeps metrics at two levels of detail. Ranges of 30 minutes or less read
the raw ticks; longer ranges read the rollups.

| Setting                         | Default | What it keeps                                                |
| ------------------------------- | ------- | ------------------------------------------------------------ |
| `METRICS_RAW_RETENTION_DAYS`    | `3`     | Days of raw ticks, one per poll (every 5 seconds by default) |
| `METRICS_ROLLUP_RETENTION_DAYS` | `120`   | Days of five-minute rollups                                  |

Set them in the shell that starts the CanyonOS API. To change them on a running API,
run `canyonos serve` with the new values, which restarts the API with them:

```bash
METRICS_RAW_RETENTION_DAYS=7 METRICS_ROLLUP_RETENTION_DAYS=365 canyonos serve
```

The values are not saved. Each `canyonos serve`, and each `canyonos deploy` that starts
the API, uses the values its shell sets and the defaults for any it doesn't. A
`canyonos deploy` while the API is already running leaves it as it is.

## How long logs are kept

The dashboard keeps logs for a short time. Warnings and errors are kept longer than other
logs. To keep logs for longer, send them to your own
[OpenTelemetry receiver](WORKFLOW_CONFIG.md#oteldestinations).

| Setting                       | Default | What it keeps                      |
| ----------------------------- | ------- | ---------------------------------- |
| `LOGS_RETENTION_DAYS`         | `7`     | Days of DEBUG and INFO logs        |
| `LOGS_WARNING_RETENTION_DAYS` | `30`    | Days of WARN, ERROR and FATAL logs |

Set them the same way as the metrics settings above.

## Use your own Postgres

`DATABASE_URL` is the CanyonOS API's database: the CanyonOS API's data and the metrics,
spans and logs this page shows. Leave it unset and CanyonOS runs a Postgres of its own.
Set it to the URL of a Postgres of yours, and CanyonOS uses that one and runs none. It
creates its tables there on start, so give it a database of its own.

On Docker, set it once, in the shell of the `canyonos deploy` or `canyonos serve` that
starts the CanyonOS API:

```bash
DATABASE_URL=postgresql://user:password@db.example.com:5432/canyonos canyonos serve
```

The CLI keeps it in `~/.canyonos/stack/.env`, and every later start of the API
uses it, from any shell, with or without the variable. A shell with another
`DATABASE_URL` only gets a warning; to change the database, change it in that file,
then run `canyonos serve`.

The CanyonOS API and each workflow group's Global Controller connect from their
containers, so a Postgres on this machine is `host.docker.internal`, not `localhost`.

On Kubernetes, install the chart with `--set database.url=<url>`; see
[Operator settings](KUBERNETES.md#operator-settings).

Agents never get it. An agent's own database is a variable in its workflow's `.env`
with a name that says what it is for, such as `PROFILE_DATABASE_URL`, `RDS_URL` or
`AGENT1_DATABASE_URL`, never plain `DATABASE_URL`; see
[Using a database](WORKFLOW_CONFIG.md#using-a-database).

If the dashboard won't start or shows an error, see
[Troubleshooting](TROUBLESHOOTING.md#dashboard).
