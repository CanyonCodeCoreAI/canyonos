# Troubleshooting

This guide covers problems you may hit and how to fix them. If you think you've found a
bug, search the existing issues first to see if it has already been reported. If not,
file a new issue with as much detail as you can; [Report a bug](#report-a-bug) lists
what to include.

## Health check

Run these from one of your workflow group's workflow folders:

- `canyonos --version` shows which version you have installed.
- `docker info` confirms Docker is running, for a deploy with `target: docker`.
- `canyonos status` shows whether the workflow group is running, its workflow and
  dashboard URLs, any agent that couldn't start, and each unhealthy part with its fix. Use these URLs rather than the
  default ports, which change when they're already taken.
- `canyonos logs --no-follow --tail 50` shows recent errors, including some that other
  commands don't print.

## Install and CLI

### Commands say no workflow group is running, but it is up

`! No workflow group is running.`

**Cause:** CanyonOS commands find the workflow group from the folder you run them from:
one of its workflow folders, a folder inside one, or a folder that holds one. From any
other folder, or after you renamed, moved or deleted a workflow folder, they can't find
the deploy unless one is picked with `canyonos context --set-group`.

**Solution:** go to a workflow folder of the workflow group and run the command again:

```bash
cd <workflow folder>
canyonos status    # ✓ Workflow group is running.
```

- **Anywhere else?** `canyonos list` shows the workflow groups; `canyonos context --set-group
<workflow group>` picks the one commands act on.
- **Renamed, moved or deleted the folder?** Run `canyonos stop <workflow group>` from
  any folder, or `canyonos stop --all`. **Warning:** `--all` stops every workflow group
  on the machine.

### `new-app` won't run in a folder that looks empty

`Directory is not empty. Run canyonos new-app in an empty directory.`

**Cause:** `new-app` creates the workflow in the current folder and needs it completely
empty, including hidden files such as `.DS_Store` (created by Finder) or `.git`. It
never overwrites your files.

**Solution:** create a new folder for the workflow, or remove a stray `.DS_Store`:

```bash
mkdir my-app && cd my-app && canyonos new-app
# or, if `ls -A` shows only .DS_Store:
rm .DS_Store && canyonos new-app
```

To add CanyonOS to an existing repository, create the workflow in a sub-folder:
`mkdir app && cd app && canyonos new-app`.

### The `quit` command doesn't exist

`invalid choice: 'quit'`

**Cause:** older versions used `canyonos quit`, which has been replaced.

**Solution:** use `canyonos stop` to stop a workflow group (its images are kept), or
`canyonos clean` to also delete its images and records. `canyonos stop --all`
replaces `quit --all`.

### `quickstart` or `provision` stops right away in a script

`needs a terminal`

**Cause:** both commands ask questions and wait for you to type answers. In a script,
or with their input or output redirected, nobody can answer, so they stop.

**Solution:** run them yourself in a terminal window. In scripts and CI, use
`canyonos new-app` followed by `canyonos deploy .`, which don't ask questions, and
`canyonos provision aws --yes` or `canyonos provision teardown aws --yes` for an EC2
machine; see [Without a terminal](EC2.md#without-a-terminal).

## Configuration

### `sync` succeeds but nothing changes

`✓ Sync complete.`

**Cause:** `sync` copies your files and asks the running workflow group to reload them.
Errors in `workflow_config.yaml` are printed, but errors in other files, such as
`scaling.yaml`, only appear in the logs, and `canyonos validate` doesn't check those
files.

**Solution:** check the logs after every `sync`:

```bash
canyonos sync <workflow folder>
canyonos logs --no-follow --tail 10
```

A good reload logs `Policy rules and <n> config file(s) written`. A failed one logs
`Reload failed:` with the file and line. Fix that line and sync again.

Two kinds of change need `canyonos deploy` instead of `sync`: changes to `.env`, and
changes to `resources:` such as `memory:`.

### Deploy fails because a config file is badly formatted

`CANYON-SCHEMA config/workflow_config.yaml:<line>`
`invalid env file (/workspace/<workflow>/.env): variable '...' contains whitespaces`

**Cause:** a typo or wrong format in one of your workflow's config files. Nothing is
started.

- `workflow_config.yaml`: invalid YAML, a missing key, or a value of the wrong type, for
  example `expected an integer >= 1, got the string 'two'`.
- `.env`: this file is read literally, one `KEY=value` per line. `export`, spaces
  around `=`, quotes and comments after a value all become part of the name or value.
  Quotes cause no error at all; the provider just rejects the key.

**Solution:**

- **For `workflow_config.yaml`:** fix the line the message names. Once the workflow
  has been deployed, the file is its copy in the workflow group's record,
  `~/.canyonos/workflows/<workflow group>/<workflow>/config/` (see
  [Configure](CONFIGURE.md)). Before that, run `canyonos validate <workflow folder>`
  until it prints `✓ <workflow folder>: clean.`
- **For `.env`:** use plain lines, with comments on their own line:

```bash
OPENAI_API_KEY=sk-...
# a comment on its own line
```

Then run `canyonos deploy <workflow folder>...`. `sync` doesn't apply `.env` changes.
Paths starting with `/workspace/<workflow>/` in the messages are the same files as in
that workflow's folder, but for `config/`, which is the record's.

### Prompt edits in `prompts.yaml` don't apply

**Cause:** once a prompt exists, the CanyonOS API owns it. `prompts.yaml` only adds new
prompts; edits to existing ones are ignored without a message.

**Solution:** change existing prompts in the dashboard: open the prompt, create a new
version and make it live. It applies right away. If you keep prompts in Git, copy the
new text back into `prompts.yaml`.

## Deploy

### Every deploy fails after an earlier deploy failed

`Redis container … is not serving port 6380`

**Cause:** an earlier deploy failed because an agent couldn't load (often
`ModuleNotFoundError`, followed by `✗ Teardown incomplete`). It left the workflow group's
Redis and metrics containers running, and `stop` doesn't remove them.
`canyonos validate` warns about an import no requirement is named for
(`CANYON-REQUIREMENT-IMPORT`), but not one your code makes at run time, such as with
`importlib`.

**Solution:** first, fix the original error. For a missing package, list it under the
agent in the record's `config/workflow_config.yaml`:

```yaml
- name: MyAgent
  entrypoint: agents/my_agent.py
  requirements:
    - numpy
```

Then remove the leftover containers, and deploy:

```bash
docker ps -a --filter name=canyonos-<folder name>-
docker rm -f canyonos-<folder>-<id>-redis-localhost canyonos-<folder>-<id>-metrics-localhost
canyonos stop
canyonos deploy <workflow folder>...
```

If no other workflow group runs, `canyonos stop --all` removes the leftovers in one step.

### Deploy fails with a long build log

`✗ Deploy failed.`

**Cause:** lines such as `#7 CANCELED` and `context canceled` are noise from Docker
stopping the other build steps. The real cause is always on the line that starts with
`✗ Root Cause:`. The CanyonOS API, its database and the dashboard may be left half
running afterwards.

**Solution:** fix what the `Root Cause` line names, then stop the half-running stack and
deploy again:

```bash
docker compose -p canyonos-stack stop
canyonos deploy <workflow folder>...
```

The database keeps its data in the Docker volume `canyonos-db-data`, which only
`canyonos clean --all` removes.

### Deploy fails because a package can't be built

``✗ Root Cause: `numpy==1.24.0` has no build for Python 3.15 on Linux, and the image can't compile it.``
or
``✗ Root Cause: Building `psycopg2==2.9.10` needs `pg_config`, from a system library the agent image doesn't have.``

**Cause:** the package has no ready-built wheel for the image's Python on Linux, so the
build tried to compile it from source. Agent images have no compiler and few system
libraries.

**Solution:** for a missing system library, use the package the message suggests, such
as `psycopg2-binary`, or the package's `-binary` or `-headless` variant. Otherwise pin
a version with wheels for that Python, or add a `.python-version` with a Python it has
wheels for; see [Python version](IMAGES_AND_DEPENDENCIES.md#python-version). Run
`canyonos validate --packages` to check every agent before you deploy again.

### Deploy fails because an agent can't start

`<workflow>.MyAgent could not start: ValueError: ... (line 12 of its entrypoint: ...)`

**Cause:** the agent's module or its class's `__init__` raised an error or called
`sys.exit`. The message ends with the innermost line of your own code, in the agent's
`entrypoint` or in the file it names. The full traceback is in the log above it.

**Solution:** fix that line, then run `canyonos deploy <workflow folder>...`.

A deploy that changes the code of a workflow that already runs on Docker, EC2 or venv
doesn't wait for its new agents. If one can't start, the old ones keep serving and
`canyonos status` shows this message.

### Deploy waits a long time for one agent

`Starting agents (1/2 ready), waiting for <workflow>.MyAgent...` or
`<workflow>.MyAgent took 45s to start`

**Cause:** the agent's module or its class's `__init__` does slow work, such as loading a
model or calling another service. CanyonOS names every agent that takes over 10 seconds,
and on Docker, EC2 and venv a deploy fails when an agent isn't ready after 360 seconds.

**Solution:** move the slow work to the first call that needs it, or leave it if the wait
is fine.

### Pressing Ctrl-C didn't cancel the deploy

`Stopped monitoring log stream.`

**Cause:** once the deploy has started (after `✓ Global Controller running`), Ctrl-C
only stops the progress output. The deploy keeps running and the workflow group starts
anyway, without the dashboard.

**Solution:** decide what you meant to do:

- **Keep the deploy:** `canyonos serve` starts the dashboard.
- **Cancel it:** `canyonos stop`.
- **Redeploy with changes:** `canyonos deploy` removes the old deploy first, so nothing
  is left over.

### The CanyonOS API or dashboard is on a different port

`Port 8080 is taken, so the CanyonOS API is on 8082.`

**Cause:** another workflow group or program is using a default port, so CanyonOS picks the
next free one: Redis 6379 → 6380, the CanyonOS API 8080 → 8082 (8081 is the
dashboard's), dashboard 8081 → the next free one. This is expected.

**Solution:** nothing to fix. Use the URLs that `deploy` prints, or run
`canyonos status`.

### Deploy stops because the workflow group's CA is missing

`<workflow group>'s Redis is still running, but its certificate authority ... is missing`

**Cause:** on Docker, a workflow group's internal traffic is mutual TLS, signed by a CA kept
in `~/.canyonos/workflows/<workflow group>/ca/`. That folder was deleted while the
workflow group's Redis kept running, or Redis was started before the workflow group's
traffic was TLS (an EC2 workflow group deployed with an earlier CanyonOS). Redis would
refuse every certificate a new CA signs.

**Solution:** remove the old Redis as the message says, with
`canyonos stop <workflow group>` or `docker rm -f -v <container>`, then deploy again.

### Replicas don't start on an EC2 machine whose Redis doesn't answer

`Redis container <name> on <host> is running but does not answer this workflow group's Global Controller`, in `canyonos logs`

**Cause:** the EC2 machine kept a Redis that takes no client certificate from this
workflow group's CA, most often one started before internal traffic on EC2 was TLS.

**Solution:** run `canyonos stop <workflow group>`, which terminates its machines, then
deploy again. Or remove that Redis on the machine with `docker rm -f -v <name>`.

### Deploy fails because Redis refuses the workflow group's password

`refuses this workflow group's password`, in the deploy output or `canyonos logs`

**Cause:** the Redis the Global Controller found running holds another password, often
one a crashed deploy left behind.

**Solution:** run `canyonos stop <workflow group>` to remove the old Redis, then redeploy.

## API key

How the key works is in [API key](AUTHORIZATION.md).

### `deploy` warns that the workflow group has no API key

`This workflow group has no API key: anyone who reaches the CanyonOS API can call its workflows and read or change them. Set one with --api-key <key>.`

**Cause:** the workflow group's record has no `api_key` and `CANYONOS_API_KEY` is not
set, or the run passed `--no-api-key`. Nothing is checked for this workflow group.

**Solution:** for anything others can reach, run the command again with a key:

```bash
canyonos deploy <workflow folder>... --api-key <your api key>
```

### A workflow call answers `401`

`auth.missing_key` or `auth.invalid_key`, in the `error_name` of the reply

**Cause:** the request carries no `Authorization: Bearer <your api key>` header, or a
key that is not the one this workflow group was deployed with. Another workflow group's
key never opens it.

**Solution:** send this workflow group's key in the header, or redeploy it with the key
you want it to take:

```bash
canyonos deploy <workflow folder>... --api-key <your api key>
```

### A workflow call answers `502` with `registry.controller_unreachable`

**Cause:** the CanyonOS API can't reach the workflow group's Redis, so it can't hand
the call to the workflow group.

**Solution:** right after a deploy, wait a few seconds and send it again. If it lasts,
run `canyonos status`, and `canyonos logs` for the Global Controller's error.

## Agents and model calls

Agents call model providers with API keys from the workflow's `.env`. CanyonOS passes
each call through its gateway and records usage, but doesn't add keys of its own. To use
CanyonOS's own model access instead, see [CanyonOS model access](MODEL_ACCESS.md).

### Model calls fail with HTTP 401

`You didn't provide an API key.` or `Incorrect API key provided`

**Cause:** there's no `.env` in the workflow folder, the key line is commented out, or
the key has quotes around it. Agents read `.env` only when they start, and keys exported
in your shell aren't passed to them.

**Solution:** put the key in `.env` as a plain line, then **deploy**:

```bash
cp .env.example .env
# edit .env: OPENAI_API_KEY=sk-...   (no quotes, no export)
canyonos deploy .    # from the workflow folder
canyonos query "replace_with_your_query"
```

### An agent fails with an error from your code

`MyAgent.run failed:` or `CANYON-ADAPTER-CLASS`

**Cause:** a problem in the agent's code:

- `the entrypoint does not parse` is a syntax error.
- `no class named 'MyAgent' at module level` means the class name doesn't match the
  agent's `name:` in `config/workflow_config.yaml`.
- `MyAgent.run failed: ValueError: ...` means your code raised an exception. Only that
  request fails; the agent keeps running.

**Solution:** read the traceback in the agent's log, fix the line it names, then run
`canyonos deploy <workflow folder>...`. Code changes need a full deploy; `sync` only
applies the record's `config/`.

```bash
canyonos logs <workflow>.MyAgent --no-follow --tail 50
```

### `signal only works in main thread`

**Cause:** CanyonOS runs agent methods in threads, and Python sets signal handlers only in
the main thread. The call often comes from a library that uses `signal.alarm` as a
timeout.

**Solution:** use the library's own timeout setting, or a `timeout` argument, instead of a
signal. A handler that isn't for a timeout can be set in the agent's `__init__`, which
runs in the main thread.

### Requests fail because the agent stopped

`stopped before it finished: its replica is gone`

**Cause:** the agent's container stopped while handling the request, usually because it
ran out of memory. Each agent is limited to its `resources.memory` value, 512 MB by
default. CanyonOS starts a replacement within seconds.

**Solution:** retry the request. To see what the replica printed last, run
`canyonos logs <workflow>.MyAgent --no-follow --tail 50`. It lists each replica that
stopped in the last 24 hours as `--- <replica ID> (stopped) ---`, with its last lines,
even after its container and machine are gone.

If it keeps happening, check whether the container was killed for memory:

```bash
docker events --since 10m --until 0s --filter event=oom --format '{{.Time}} {{.Actor.Attributes.name}}'
```

If the agent is listed, raise `memory:` (in MB) in its `resources:` block in
the record's `config/workflow_config.yaml`, for example `memory: 2048`, and run
`canyonos deploy <workflow folder>...`.

### Model calls are blocked by policy (HTTP 403)

`canyonos denied: <agent> is not allowed to use <model>` or `over its $<n> per-request cap`

**Cause:** in the record's `config/llms.yaml`, a model with an `agents:` list allows
only those agents, each with a maximum cost per call. The cost is estimated from the
request's `max_tokens`. The call never reaches the provider.

**Solution:** add the agent to the model's `agents:` list with a high enough cap, or
lower `max_tokens`. Run `canyonos sync <workflow folder>`, then **wait about 5 seconds**
before testing;
the gateway reloads the policy every 5 seconds.

### Your code gets `NOAUTH Authentication required` from Redis

**Cause:** the workflow group's Redis needs a password, and your client connects without it.

**Solution:** connect with the variables CanyonOS sets in every agent:
`CANYONOS_REDIS_HOST`, `CANYONOS_REDIS_PORT`, `CANYONOS_REDIS_USERNAME` and
`CANYONOS_REDIS_PASSWORD`. Inside a container, `localhost` is the container itself, not
Redis.

`WRONGPASS` means the client signed in without the user name: Redis's `default` user is
off. `NOPERM` means the `agent` user may not touch that key; see
[Redis users and passwords](../architecture/CONTROLLER.md#redis-users-and-passwords).

### `query` times out, but the request keeps running

`The workflow did not finish within <n>s.`

**Cause:** `--timeout` only limits how long the CLI waits. The request keeps running and
still uses model tokens, and it can't be cancelled.

**Solution:** to follow a slow request, send it through the CanyonOS API yourself; the
reply includes its ID:

```bash
curl -s -X POST http://127.0.0.1:8080/<workflow_id> \
  -H "Authorization: Bearer <your api key>" \
  -H "Content-Type: application/json" -d '{"query": "..."}'
curl -s -H "Authorization: Bearer <your api key>" http://127.0.0.1:8080/status/<request_id>
```

### The logs show `The CanyonOS API's database is not answering`

**Cause:** the CanyonOS API's database isn't running, so the workflow group can't store
its monitoring data. Requests aren't affected.

**Solution:** start it with `canyonos serve`, or ignore these lines.

## Results of agent calls

### The result holds `<Future Agent.method ...>`

**Cause:** CanyonOS waits for an agent call's result only in code it rewrites. Code it
doesn't rewrite gets the call itself: a module that imports no agent but uses a call it
was handed, a file marked `# canyonos: no-rewrite`, or every file when
`CANYONOS_LAZY_VALUES=0` is set.

**Solution:** import the agent's class in that module, or call `.resolved()` there for
the result as its declared type. See
[Results of agent calls](RUNTIME_CONTRACT.md#results-of-agent-calls).

### A result is text that looks like a dict

**Cause:** `.value()` always returns the stored text, and so does a call to a function
with no `returns` type.

**Solution:** use the result without `.value()`, and declare `returns` for the function
under `functions` in the record's `config/workflow_config.yaml`.

### A result or an argument is too large

`it is 65 MB, and the limit is 64 MB`

**Cause:** one call's result, or its arguments together, can be at most 64 MB as JSON.
JSON writes some characters as several, so a value can be larger as sent than in your
code.

**Solution:** pass less, such as a summary or one page at a time, or save the data where
both agents can read it, such as a bucket, and pass its address.

### Calls to several agents run one at a time

**Cause:** each call's result is used before the next call is made, as in a generator
such as `sum(agent.count(x=x) for x in items)`. A call returns at once, but the first
line that uses its result waits for it.

**Solution:** make every call first, in a list, then use the results:

```python
counts = [agent.count(x=x) for x in items]
total = sum(counts)
```

## Dashboard

The dashboard shows what the CanyonOS API keeps in its database. That database keeps its
data in the Docker volume `canyonos-db-data`, which survives `canyonos stop`,
`canyonos clean` and `docker compose ... down`. Only `canyonos clean --all` removes it.

### The dashboard won't start because its port is taken

`Port <n> is taken. Change dashboard_port, or remove it so CanyonOS picks a free port.`

**Cause:** you set `dashboard_port` in `workflow_group.yaml`, and another
program holds that port. A port you set is never moved; without the setting, the
dashboard moves to the next free port on its own.

**Solution:** remove `dashboard_port` so CanyonOS picks a free port, or free the port:

```bash
lsof -nP -iTCP:<port> -sTCP:LISTEN    # find what holds the port, then stop it
canyonos serve
```

### The dashboard keeps running after `stop`

**Cause:** you started the CanyonOS API and the dashboard on their own with
`canyonos serve`. `stop` only stops them as part of stopping a workflow group, so it
prints `! No workflow group is running.` and leaves them up.

**Solution:** stop them directly. The database's data is kept, and `canyonos serve`
starts them again later:

```bash
docker compose -p canyonos-stack stop
```

### A copied folder deploys into the workflow group it was copied from

`Deploying <workflow group> as <its record's workflow_group.yaml> sets it; <copy's workflow_group.yaml> is not read.`

**Cause:** the `workflow_group.yaml` in the folder you deploy from has a
`workflow_group_id:` line, the ID of a workflow group already recorded on this machine,
so the deploy acts on that workflow group. A copied folder, or a clone of a repo where
that file was committed with its ID, has the same ID.

**Solution:** delete the `workflow_group_id:` line from the copy's
`workflow_group.yaml`, and run `canyonos deploy <workflow folder>...` again. The copy
gets a new ID and shows up as its own workflow group.

### The dashboard sends you back to the sign-in screen

**Cause:** the CanyonOS API refused the key the browser holds (`auth.invalid_key`,
`401`), usually because the workflow group was deployed again with another key.

**Solution:** sign in with the workflow group's current key, or run `canyonos serve`
from one of its workflow folders on the machine that holds it.

### The dashboard shows `registry.redis_auth_failed` for a workflow group

`This workflow group's Redis refused the password the CanyonOS API holds for it.`

**Cause:** the password the CanyonOS API holds for the workflow group no longer matches
the workflow group's Redis.

**Solution:** run `canyonos deploy --workflow-group <workflow group>` from any folder.
The deploy registers the current password with the CanyonOS API.

## Kubernetes

Kubernetes deploys don't support multi-folder workflow groups yet.

### Deploy times out because the cluster runs out of memory

`Not ready after 10 minutes (... has no node to run on: 0/2 nodes are available: 1 Insufficient memory ...)`

**Cause:** each agent reserves memory (512 MB by default), and the cluster doesn't have
enough for all of them. Workflows with many agents hit this first.

**Solution:** stop other workflow groups, raise Docker Desktop's memory
(**Settings → Resources**), or lower `memory:` for your agents in
the record's `config/workflow_config.yaml` to fit your hardware. Then redeploy:

```bash
canyonos stop
canyonos deploy
```

### Deploy fails because the image push is refused

`failed to push <registry>/<image>: ... connect: connection refused`

**Cause:** the workflow group's `registry:` points to the wrong address or port, so there's no
registry there to receive the images.

**Solution:** check that the address and port in the `registry:` line of
`workflow_group.yaml` are right, then deploy. With `canyonos provision local`, the
registry is `localhost:5001`.

## Stopping and reset

### `stop` takes several minutes

`Tearing down...`

**Cause:** `stop` usually takes about 8 seconds, but it waits up to 3 minutes for
running requests to finish. Requests still running after that are cut off.

**Solution:** wait, or, if you don't need the running requests, remove the busy agent
containers first so `stop` finishes right away:

```bash
docker ps --format '{{.Names}}' | grep canyonos-<folder>-
docker rm -f <busy agent container>
canyonos stop
```

### `clean` leaves `~/.canyonos/workflows/<workflow group>/`

**Cause:** `clean` stops the workflow group first. When that stop fails or is refused,
`clean` removes nothing.

**Solution:** fix what the stop reported, or name the workflow group, as in
`canyonos clean <workflow group>`, to force it, then run `clean` again.

### Reset options: try these in order

Start at step 1 and stop at the first step that fixes your problem.

1. **Retry** after checking that `docker info` works.
2. **Stop the workflow group:** `canyonos stop` in one of its workflow folders. Images
   and the database's data are kept.
3. **Stop the CanyonOS API, its database and the dashboard:**
   `docker compose -p canyonos-stack stop`, if `stop` left them running. The data is
   kept.
4. **Remove a failed deploy's leftovers:** `docker rm -f` the workflow group's
   `-redis-localhost` and `-metrics-localhost` containers, then `canyonos stop`. Find
   them with `docker ps -a --filter name=canyonos-<folder name>-`.
5. **Stop everything:** `canyonos stop --all` stops every workflow group on the machine,
   including ones whose workflow folders are gone, the CanyonOS API, its database and
   the dashboard.
6. **Remove one workflow group:** `canyonos clean` in one of its workflow folders also
   deletes its images and its record, settings included.
7. **Remove CanyonOS completely:** `canyonos clean --all`. **Warning:** this deletes
   every workflow group, the CanyonOS API, its database and data, the dashboard, all
   CanyonOS images, and `~/.canyonos`.
   Use it only before uninstalling.

## Report a bug

Include these so the team can reproduce it:

- The output of `canyonos --version`, `canyonos status` and `docker info`
- Your OS, CPU (Intel, Apple Silicon or ARM) and Python version
- The exact command you ran and the full error text
- For deploy problems, the output of `canyonos deploy -v`. For runtime or config
  problems, `canyonos logs --no-follow --tail 100`
- Any log file the error points to, such as
  `~/.canyonos/stack/logs/serve-<timestamp>.log`
