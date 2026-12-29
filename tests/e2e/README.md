# E2E check

Does CanyonOS work on real workflows? The check deploys each workflow under
`workflows/` with the CLI and images from this checkout and runs every case that
applies to it. It also runs the `scenarios/`, which stage and deploy their own
workflows. Each case passes or fails. A failing case leaves its calls, the
`canyonos status` output and the container logs under `traces/<case>/`, or
`traces/setup__<case>/` when it failed in setup. Later cases that fail on the same
setup error only point to that first trace.

| Folder | What it holds |
|---|---|
| `harness.py` | One runner for every CLI command, HTTP request and Docker command, recorded for traces. It also stages workflows, finds the endpoint, sends queries and builds images. |
| `fleet.py` | What cases read from a running workflow group: the workflow group's Redis, the replicas the routing table sends calls to, a request's calls, and each replica's container. |
| `workflows/<name>/` | One workflow: a `workflow.yaml` and a `check.py` whose `problems(result, *, query=None, request_id=None)` says what is wrong with a workflow result for that query and request. |
| `cases/` | Assertions against one deployed workflow, picked with `--workflow`. Modules run in name order, and `test_9_teardown.py` runs last. |
| `scenarios/` | Checks that need no workflow or more than one deploy: `canyonos validate` refusing broken manifests, and warning about agent code that writes inside the workflow folder, and an upload's agent graph having every call whatever encoding its files are in (`test_cli`), the `canyonos new-app` starter, two workflows in one workflow group (`test_two_workflows`), the dashboard's Stop workflow on one of two (`test_dashboard_stop`), two workflow groups on one CanyonOS API, its database and the dashboard (`test_shared_stack`), `stop` and `clean` picking among workflow groups (`test_stop_and_clean`), the CanyonOS API's history after a Docker restart and `canyonos stop --all` with a workflow folder deleted (`test_restart_and_stop_all`), an endpoint waiting for a person's answer, a call held for a reviewer's approval and a stateful agent's replica draining until its request is cleaned up (`test_human_input`), a request's time limits, a question's wait limit and the bad ones a sync refuses, its input size limit and its keys' expiry, with a short `max_running_seconds` and `max_question_seconds` set in the workflow's `policy.yaml` instead of an environment override (`test_request_limits`), the errors of an agent that can't start, a signal handler in a method and a value over 64 MB, and the name of an agent that is slow to start (`test_clear_errors`), a call that logs more than its cap keeping its newest lines in its log stream, without the HTTP client's line per model call, and each line reaching the CanyonOS API once (`test_logs`), a replica running fewer calls at once when its memory fits fewer or its CPU is full (`test_concurrency`), the governance rules on `pr_review`, outside services' signed webhooks reaching a workflow without the API key (`test_webhooks`), a workflow's `router:`, played by a stand-in: registered by the deploy, asked by the LLM gateway before each call, unregistered by the stop (`test_router`), the key pair EC2 machines launch with, imported again once deleted in AWS and deleted by the stop (`test_ec2_key_pair`), and CanyonOS model access: the LLM gateway, with no deploy, catching, pricing and attributing calls under `CANYONOS_MODEL_URL` and no other, its host's other paths included (`test_model_access`), the LLM gateway behind a company network, with no deploy: a company CA from `CANYONOS_CA_FILE` added to its bundle beside its own, and every call it and its proxy send leaving through the proxy in `CANYONOS_UPSTREAM_PROXY`, as a toy replica's package install does too (`test_company_network`), and a workflow's own CA bundle in its `.env`'s `SSL_CERT_FILE` trusted beside the gateway's, a private CA's and certifi's (`test_app_ca_bundle`). |
| `report.py` | Writes the run's `report.md` from every workflow's `junit.xml`, `collected.json` and traces. |
| `redis_writers.py`, `redis_shared_keys.json` | In CI, lists Redis values more than one process overwrote in a check on the commit it ran on, and the ones allowed to be shared. |
| `fake_bedrock.py` | A stand-in for Bedrock that every staged workflow's LLM gateway sends its Bedrock calls to, with a fixed reply per prompt. |
| `fake_openrouter.py` | A stand-in for OpenRouter that every staged workflow's LLM gateway sends its OpenRouter calls to: a few made-up providers, each with a price and a speed, chosen by the call's `provider` field. It also runs on its own, for a demo without a key. |
| `replay.py` | A stand-in for the outside APIs with no fake of their own: OpenAI, which every staged workflow's LLM gateway sends its OpenAI calls to, and Yahoo Finance, whose prices portfolio's PriceAgent reads from it. It answers with the responses saved under `recordings/`; see [Replay and re-record](#replay-and-re-record). |
| `recordings/` | The saved responses `replay.py` answers with: `openai/<hash>.json`, one per OpenAI call, and `yahoo-finance/<ticker>-<days>d.json`, one per price history. |
| `fake_ec2.py` | A stand-in for the EC2 API whose machines are all this one, for a scenario that deploys with `provider: ec2-pool` without an AWS account. |
| `gateway_check.py` | Copied into an agent replica by a case to check the LLM gateway from inside. |
| `certificates.py` | A private certificate authority and a server certificate it signs, for a stand-in HTTPS service in a scenario. |
| `model_access_check.py` | Run by the model access scenario in a container of the agent base image, beside the checkout's LLM gateway, to check calls to `CANYONOS_MODEL_URL`'s host. |
| `company_network_check.py` | Run by the company network scenario in a container of the agent base image, with the gateway's Python, beside the checkout's LLM gateway and a stand-in company proxy; with `toy-install`, beside a toy replica's start script instead of the gateway. |
| `ec2_pool.sh`, `ec2_pool/` | The EC2 pool check. It is manual, needs AWS access to run machines, and no workflow runs it. |

## Run it

```bash
uv run pytest tests/e2e/cases --workflow=helloworld
uv run pytest tests/e2e/scenarios
```

Put the secrets a workflow declares in the environment or in `tests/e2e/.env`,
which git ignores and which is read the way the CLI reads its own `.env`. Portfolio needs `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`,
and so does the governance scenario, which also reads `BEDROCK_SWITCH_MODEL_ID`
(default `meta.llama3-8b-instruct-v1:0`). Their Bedrock calls go to `fake_bedrock.py`,
not AWS, so any keys work. No workflow needs an OpenAI key or Yahoo Finance: their
calls get saved responses, as [Replay and re-record](#replay-and-re-record) says. Without the
`CANYONOS_*_IMAGE` variables the run builds the core, api and web images itself.

The CLI runs with your HOME, so a run writes to your `~/.canyonos` like any
`canyonos` command: it has no other setting for that folder. The API key is the
exception: each run makes a random key and passes it to every `canyonos` command as
`CANYONOS_API_KEY`, which wins over each workflow group's recorded key and is never
written to it. The starter scenario's open deploy runs without that variable and with
`--no-api-key`, which deletes the key in that workflow group's record. A run makes this
machine's deploy key, `~/.canyonos/stack/deploy_key`, if there is none yet.
`CANYONOS_USAGE_URL` is set to `off`, so a run never records or sends usage events.

With `--artifacts-dir`, the run writes `collected.json`, `junit.xml`, `calls.jsonl`
and `traces/` there. `python3 tests/e2e/report.py <dir> report.md --title <title>
--expect <workflow>...` counts each workflow's cases as passed, failed, not run or
skipped. A collected
case missing from `junit.xml`, as a run cut short leaves it, is not run, and an
expected workflow with no results fails.

In CI, `.github/workflows/e2e.yml` runs in the merge queue and on a pull request when
the `e2e` label is added: every workflow not marked `release_only` and the scenarios on venv, and
on Docker only `helloworld`, `portfolio` and the scenarios listed in `docker_only.txt`,
the tests venv doesn't run. Each night the same workflows and scenarios run on Docker.
Before a release, run it by hand with `release` to add the rest. Run by hand with workflow names, it runs only
those workflows and skips the scenarios. It does not run on pull requests from forks
or from Dependabot, which get no secrets. It runs the scenarios 3 to a job, the
longest each in a job of its own. There and in `venv.sh`, a scenario that fails runs
once more: if it then passes, it gets a flaky warning and does not fail the run.

## Replay and re-record

Bedrock and OpenRouter calls go to their fakes, and `replay.py` answers OpenAI and
Yahoo Finance calls with real responses saved once under `recordings/`:

- OpenAI: every staged workflow's `.env` sets `LLM_UPSTREAM_OVERRIDES`, which maps
  `openrouter.ai` to its fake and `api.openai.com` to `replay.py`. So the LLM gateway
  sends each call addressed to OpenAI to `replay.py`, which finds the saved
  response by a hash of the call's method, path and JSON body. The gateway still prices
  and records the call as OpenAI's. TradingAgents' `OPENAI_API_KEY` is a placeholder.
- Yahoo Finance: portfolio's PriceAgent, in the port next to its `workflow.yaml`, reads
  a ticker's daily closes from `replay.py` at `PRICE_HISTORY_URL`, as the example's
  PriceAgent would get them from `yfinance`, instead of fetching them live.

`scenarios/test_model_access.py` also checks that the LLM gateway sends calls to a
stand-in only for the hosts `LLM_UPSTREAM_OVERRIDES` maps.

The same request always gets the same saved response. A request with none fails the
call with a message naming the missing recording and saying to re-record; nothing
falls back to the live API or to made-up prices.

Re-record when a workflow's requests change, such as a new prompt, model, query or
ticker, or a TradingAgents commit. With `E2E_RECORD=1`, `replay.py` sends each request
to the real API, saves the response, and answers with it. OpenAI calls go with the
`OPENAI_API_KEY` of the run's environment, and prices are fetched with `yfinance`, which
`uv run --with` adds for the run. Delete the API's folder under `recordings/` first,
so no recording that nothing asks for is left behind, then commit what the run writes:

```bash
rm -rf tests/e2e/recordings/yahoo-finance
E2E_RECORD=1 uv run --with yfinance pytest tests/e2e/cases --workflow=portfolio

rm -rf tests/e2e/recordings/openai
E2E_RECORD=1 OPENAI_API_KEY=sk-... uv run pytest tests/e2e/cases --workflow=tradingagents
```

Then run the same workflow again without `E2E_RECORD` to see it pass on the recordings
alone. CI only replays: `e2e.yml` sets no `E2E_RECORD` and passes no OpenAI key.

Recording needs network access to the API, and an OpenAI key for OpenAI. To record
prices on GitHub's runners instead, push a throwaway branch on which
`replay.recording()` returns true, `RECORDINGS` is `$ARTIFACTS/recordings` and
`_yfinance_history` installs `yfinance` before importing it. Run E2E on that branch by
hand with `portfolio` as the workflow, then copy `portfolio/recordings/` from the run's
`e2e-portfolio` artifact. The saved prices were recorded that way.

## Redis shared writers

In CI, `redis_writers.py` watches every Redis container while the tests run and notes
which process wrote each key, never the values. Every CanyonOS process names its Redis
connection (`canyonos-api`, `canyonos_core.cli`, `local_controller:<agent>`, and so on);
the tests' own clients are `e2e-test` and are left out. After the tests it adds a
check to the commit it ran on, `Redis shared writers`, with a table
of each key pattern whose values more than one process overwrote, with ids, ports and
agent names shown as `*`, and of each writer with no name. The check is neutral when it
lists any, and never fails.

When two processes are meant to write the same value, add an entry to
`redis_shared_keys.json` with the key and its writers as the check lists them (`*`
matches any part), and why:

```json
{"key": "scaling:config", "writers": ["canyonos-api", "canyonos_core.cli"], "reason": "The dashboard edits the policies; the Global Controller rewrites them on reload."}
```

## Add a workflow

Create `workflows/<name>/`. The run stages it as `<name>/<name>`, a workflow folder
inside a workflow group folder of the same name, and runs every command from the
workflow group folder. The dashboard names the workflow group after that folder, so
`<name>` is lowercase. It holds:

- `workflow.yaml`:
  - `source`: a workflow folder of this repo (`examples/helloworld/helloworld`), staged with the `workflow_group.yaml` of the workflow group folder it sits in, or `{repo, ref, path}` for a GitHub repo pinned to a full commit SHA.
  - `port`: a `.canyon` folder next to it, copied over the source.
  - `overlay`: files next to it that replace files of the source. A `workflow_group.yaml`, a cloned source's or an overlay's, moves up into the workflow group folder.
  - `query`: the test query, a string or, for an argument of another type, YAML. Without it, the port's `config/test_query.txt` is used.
  - `cli_query`: the query as `canyonos query` passes it on the command line, for a workflow that reads command-line text in its own form (`pr_review`'s `title\ndiff`). Without it, the cases send `query`, as JSON when it is not a string.
  - `secrets` and `env`: what goes in the staged workflow's `.env`, beside the fakes' addresses and `no_proxy=*`, which CanyonOS keeps from the replicas (`harness.PROXY_PROBE`).
  - `traits`, `timeout`, and `release_only`.
- `check.py`: `problems(result, *, query=None, request_id=None)` yielding one line per thing wrong with the result. No lines means the result came from the real pipeline.

## Add a case

Add a test function to a module under `cases/`. A case that applies to only some
workflows is marked `@pytest.mark.trait("<name>", ...)`. It runs only for workflows
whose `workflow.yaml` lists every trait it names. A trait no `workflow.yaml` lists
stops the run with a usage error:

| Trait | The workflow |
|---|---|
| `llm` | calls a model, so tokens, cost and model calls show up in the dashboard |
| `quick` | answers a query in seconds, so a query can be sent again |
| `text-query` | its endpoint takes any text, and its `check.py` says what the result for it must be |
| `failing-query` | has a `FAILING_QUERY` in its `check.py` whose error names the agent that failed |
| `logs` | keeps `logs:` on in its `workflow_group.yaml`, and by `test_3_api` an agent has logged at INFO with `logging` or failed a call, so a replica's logs reach the CanyonOS API |
| `prompts` | has a `prompts.yaml` |
| `context-propagation` | returns the request context each caller saw |
| `lifecycle` | runs the CLI lifecycle cases: status, logs, sync and teardown; one workflow, helloworld, is enough |
| `gateway` | runs the LLM gateway check inside a replica: each workflow whose agents install packages of their own, and of those built from `examples/helloworld`, only context-propagation, which the nightly run deploys on every Python |

Read the workflow before you list a trait for it.
