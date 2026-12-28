# CLI reference

Every `canyonos` command and its options. `canyonos -h` lists the commands, and
`canyonos <command> --help` shows one command's options. How the CLI works inside is in
[CLI architecture](../architecture/CLI.md).

Run `new-app`, `convert` and `validate` from the workflow folder, the folder that holds
`config/` or `.canyon/`. Run `deploy` from any folder, that one included. Each workflow
group's settings (`workflow_group.yaml` and its `.env`) and the CLI's state for it live
in its record, `~/.canyonos/workflows/<workflow group>/`, never in your folders. So
does each workflow's `config/`, from its first deploy on; its code and `.env` stay in
its folder. Run the other commands from one of its workflow folders. A typical session:

```bash
cd my-workflow
# start the workflow and save its workflow group's API key
canyonos deploy . --api-key <your api key>
canyonos query "hello"                 # send one query end to end
canyonos logs my-workflow.MyAgent     # print one agent's logs
canyonos serve                        # on Docker or Kubernetes, open the dashboard, signed in
canyonos stop                         # take the deploy down
```

From any other folder, `canyonos context --set-group <workflow group>` picks the workflow
group those commands act on; see [Pick a workflow group](#pick-a-workflow-group).

To deploy to Stage, Production or another environment you set up in the CanyonOS
desktop app, see [Deploy to an environment](#deploy-to-an-environment).

A command shows a menu or asks a question only when stdin and stderr are both
terminals. Otherwise it fails or lists the choices, as each command below says.

## Start a workflow

| Command      | What it does                                                                    |
| ------------ | ------------------------------------------------------------------------------- |
| `quickstart` | Guided first run: picks a sample workflow, deploys it and sends a first request |
| `new-app`    | Create a starter workflow with two agents in an empty folder                    |
| `convert`    | Convert an existing workflow to the CanyonOS format with your coding agent      |
| `validate`   | Check the workflow folder against the CanyonOS contract                         |

- `quickstart` deploys its sample workflow [without Docker](LOCAL.md#without-docker), on
  Windows with it.
- `convert --agent <name>` picks the coding agent instead of asking: `claude`, `codex`,
  `gemini`, `opencode`, `pi`, `copilot`, `cursor`, `droid`, `grok`, `devin`, `mastra`,
  `deepagents`, `vibe` or `cline`.
- `convert --scope local|global` installs the skill in this folder or for your user,
  instead of asking.
- `convert -y` never asks: it takes `claude` and `local` for any you didn't give, and
  runs the agent unattended. `--install-only` installs the skill and exits.
- `validate [folder]` checks another folder. `--json` prints only one JSON result, for
  CI. `--packages` also checks with uv that each agent's packages install on Linux
  from ready-built wheels; it needs the network. Exit code: 0 when it finds no errors,
  even with warnings, 1 when it finds an error, 2 when the check could not run.

## Deploy and run

| Command     | What it does                                                                           |
| ----------- | -------------------------------------------------------------------------------------- |
| `deploy`    | Start the workflow; on Docker or Kubernetes, build images and open the dashboard       |
| `query`     | Send a prompt or a JSON body to the running workflows and show the answers             |
| `chat`      | Send queries to the running workflows and answer their questions                       |
| `status`    | Show whether a workflow group is running and healthy, and where it answers             |
| `logs`      | Stream the Global Controller's logs until Ctrl-C                                       |
| `config`    | View or edit `workflow_group.yaml`; `sync` applies the changes                         |
| `sync`      | Apply changes you made by hand in the record's `config/` to the running workflow group |
| `serve`     | Start the CanyonOS API and the dashboard if they're down, and open it signed in        |

- By default, `deploy` runs each workflow as a process on this machine,
  [without Docker](LOCAL.md#without-docker), with no images to build and no dashboard.
  `deploy --target docker` sets `target: docker` in the workflow group's
  `workflow_group.yaml`: it needs Docker, builds an image per agent, asks about each
  agent's resources first, and opens the dashboard. Run `canyonos stop` before you change
  a running workflow group's target: the new deploy doesn't stop the old one.
- `deploy <folder>...` deploys the workflow folders it names as one workflow group: the
  recorded one that has exactly those folders, by absolute path, else a new one. Two
  folders with the same name are two workflow groups.
- A new workflow group starts from the `workflow_group.yaml` of the folder `deploy` runs
  from when there is one, as in the examples, copied into its record once, its
  `workflow_group_id` and settings kept, and is named after that folder. Else it starts
  from the starter `workflow_group.yaml` and is named after its first workflow folder.
  After that the folder's copy is not read, and the CLI says so: edit the record's, or
  use `config`. The `.env` beside it is copied in with it, readable only by you, and
  is not read after that either.
- A workflow's first deploy copies its `config/` (from `.canyon/` after `convert`) into
  the record, `~/.canyonos/workflows/<workflow group>/<workflow>/config/`, and says so.
  From then on that copy is deployed, with the code and `.env` in the folder: edit it
  there. `sync` warns when the folder's `config/` changed since, and a `deploy` of the
  folder copies it again; the folder's may be deleted. `validate` and `convert` still
  work on the folder's.
- A workflow group is a name. `deploy <folder>... --workflow-group <name>` makes the
  workflow group of that name when there is none, from any folder.
  `deploy --workflow-group <name or ID>` deploys a recorded one from any folder: with no
  folders, the ones it records; with folders, it adds each new one as a workflow, and a
  folder it already has replaces that workflow, keeping its workflow_id (asking which,
  when it has several). `--add` adds it as another workflow instead. Its other
  workflows keep running as they are. `clean --workflow <workflow>` removes one, by
  name, ID or folder. `canyonos list` shows each one's name and ID, deployed or not.
- An older CLI's records, `~/.canyonos/deployments/<workflow group>/`, move into the
  workflow group's record on its first deploy.
- `deploy --serve false` doesn't open the dashboard. On Docker, `-v` streams the full
  build and deploy logs instead of a progress summary.
- `deploy --api-key <key>` saves the workflow group's API key in its record,
  `~/.canyonos/workflows/<workflow group>/api_key`, replacing its saved one, and says
  `This workflow group now uses an API key for secure connections.`; later deploys of it
  reuse it. Other workflow groups keep their own keys. `--no-api-key` deletes it and
  runs the workflow group open. Without a key, `deploy` warns that anyone who reaches
  the CanyonOS API can call its workflows and read or change them. `serve` takes no
  key. See [API key](AUTHORIZATION.md).
- `query` sends the workflow group's API key with each request.
- `deploy -y` deploys the resources the config sets, without the resource picker.
  `--detach` returns once the deploy has started, without the dashboard; `status`
  says when it is up and `logs` follows it.
- `query "your query"` sends that query to every route. Without one, each route gets its
  workflow's `config/test_query.txt`, else `hello`.
- `query` acts on every route of this folder's workflow group. It never
  deploys, and fails when none runs.
- `query` on Kubernetes queries the workflow already deployed there.
- `query --timeout SECONDS` sets the wait (default 300), which restarts after each answer
  you give. `--json` prints one JSON result, for CI.
- `query --body '<json>'` sends that JSON object as it is instead of a prompt, for a method
  that takes several arguments: `canyonos query --body '{"city": "Paris", "days": 3}'`.
- `query --route <workflow>/<agent>/<method>` queries only that route; `<agent>/<method>`,
  `<method>` or the route's URL work too. `--body` needs it when the workflow group serves
  several routes. To send a request without waiting for the answer, use the `curl` command
  `status` prints.
- `status --json` prints one JSON object: the workflow group, its target, the deploy's
  `phase` (`starting`, `up`, `failed` or `stopped`, on Docker), the address of the
  CanyonOS API it read them from (`controller_url`) and each agent's replica counts. On
  Kubernetes, `kubernetes` names the cluster's kubectl `context` and the `namespace`.
  When the status couldn't be read, `errors` says why and `failure_code` names it as
  `--json` names a failure, such as `version_mismatch`: the deploy, or on Kubernetes the
  cluster's CanyonOS API, runs another release than the CLI.
- `logs <agent>` prints that agent's logs instead of the Global Controller's, the agent
  named `<workflow>.<agent>` on Docker. A replica ID, such as
  `my-workflow.MyAgent-1a2b3c4d`, prints one replica. An agent's logs
  print once on Docker and stream on Kubernetes.
- `logs --tail N` shows the last N lines (default 200, or `all`); `--no-follow` prints
  them and exits.
- `sync <folder>...` copies those workflow folders with their `.env` and the record's
  `config/` for each, and `workflow_group.yaml` and the `.env` beside it, into the
  running workflow group and has it reload
  the config; code changes need `deploy`. A folder with several workflows in the
  workflow group asks which one to sync. `sync` and `config` change a deploy on Docker
  only; on Kubernetes, run `deploy` again. See
  [Configure your workflow](CONFIGURE.md#apply-a-change) for which command applies what.
- `config` opens a menu, so it needs a terminal. `config get [KEY]`, `config set KEY VALUE`
  and `config unset KEY` print, set and remove one value without one, and `config get`
  alone prints the whole config. `KEY` is a dotted path, where a number picks a list item:
  `otel.destinations.0.endpoint`. `VALUE` is read as YAML, so `true`, `3` and `[a, b]`
  get their types. `set` adds a missing key only to a section that is there. `get` shows
  the names of OTel headers and hides their values. `sync` applies the changes.
- `serve` opens the dashboard signed in, with the workflow group's API key in the
  link's `#key=` fragment, which the browser never sends to a server; the sign-in screen saves it and
  drops the fragment. For a workflow group with no key, it opens the dashboard as it is.
  [Without Docker](LOCAL.md#without-docker) there is no dashboard, so it prints the
  CanyonOS API's address. On Docker, `serve --restart` starts the CanyonOS API in a new
  container.
- `stop`, `clean`, `provision teardown` and `context --delete`
  take `--dry-run`: they show what they would remove, and remove nothing. With `--json`,
  `would_remove` lists it. `stop` and `clean` don't ask the CanyonOS API, so machines
  other than this one are not listed one by one. `stop --env <name>` checks the IDs against
  the environment's deployments. To preview a ROSA cluster's teardown, run
  `provision --dry-run` in a terminal and pick it.
- `deploy` and `sync` take `--dry-run` too: they show which workflows they would add,
  replace or upload, in `would_change` with `--json`. They don't check whether the workflow
  group is running, or whether its config is valid; `validate` does that.
- `deploy`, `sync`, `stop`, `clean`, `logs`, `status`, `list`,
  `context`, `serve`, `provision`, `new-app`, `whoami`,
  `logout`, `config`, `login`, `upgrade`, `convert`, `usage` and
  `feedback` take `--json`: they print one JSON object, `ok`, the `errors` they hit, a `code` and their result,
  and nothing else. `code` is null on success, else why it failed, such as `no_deploy`,
  `docker_unavailable`, `workflow_invalid`, `deploy_failed`,
  `rebuild_failed` (the version before it still runs), `version_mismatch` or, on
  Kubernetes, `canyonos_missing`: the cluster has no CanyonOS API (`provision local` sets it
  up on a local cluster). Any command can also fail with `not_found` (no such workflow
  group, workflow, environment or folder), `ambiguous` (it could mean several, so name
  one by its ID), `invalid_input` (a flag, value or setting to correct), `needs_terminal`
  (it would ask a question; the error says how to answer it up front), `not_signed_in`
  (run `canyonos login`), `tool_missing` (a program to install, such as `kubectl`),
  `unreachable` (an API, the platform or the cluster doesn't answer) or
  `unexpected_error` ([one the CLI doesn't expect](#unexpected-errors), with its
  `error_id`). Anything else is `failed`, and `errors` says why. An unexpected error, the
  CLI's or the CanyonOS API's, adds `feedback_command`, the command that reports it. A
  mistyped command or flag is `invalid_input` too, and exits 2.
  `deploy` adds what `status --json` prints under `status`,
  `stop` and `clean` the `workflow_groups` they acted on, `logs` the lines it read under
  `logs`, `status` its health `checks`, `sync` the `reload` it applied, `provision aws` the
  `machine` it launched (ID, address, region, SSH user and key) and `provision teardown aws`
  what it `removed`. `whoami` adds the `account`, its `platform` and the `environment`,
  and `serve` the `dashboard_url`, its sign-in link, without opening it; it can hold the API
  key, so keep it like a password. `config get` adds the `value`, `config set` the `key`
  and `value`, and `config unset` the `key`. `login` adds the `username` and `platform`,
  and shows the link or code to sign in with on stderr. `upgrade` says whether it
  `upgraded`, or gives the `reinstall_command` to run. `convert` runs the agent unattended
  and adds the `agent`, the `skill` folder and the `log`. `usage`
  adds `usage_reporting` and the `installation_id`, and `feedback` the `feedback_id`. `query` and `validate` print their own object, also with
  `ok` and `code`.
- After upgrading the CLI, run `deploy` again: `status`, `sync`, `query` and `logs`
  refuse a deploy started by another release (`stop` still works).
- Exit code: 3 when no deploy is running, for `status`, `logs` and `query`, or when
  `sync` finds the deploy's Global Controller gone; 4 when Docker can't be used, for
  `deploy`; 1 for any other failure, a failed health check in `status` included.

## Pick a workflow group

```bash
canyonos list                                      # every workflow group on this machine
canyonos context --set-group my-workflow-1a2b3c4d  # act on it from any other folder
canyonos context --clear                           # forget it
```

| Command               | What it does                                                            |
| --------------------- | ----------------------------------------------------------------------- |
| `list`                | One line per workflow group: name, `workflow_group_id`, whether it runs |
| `context --set-group` | Pick the workflow group commands act on outside its workflow folders    |

- `list --json` prints one JSON object: each workflow group under `workflow_groups`, with
  its name, `workflow_group_id`, its `record` folder, whether it is `deployed` and
  `running` (`"unknown"` when the CanyonOS API can't say), its `target` and its
  `workflows` with each one's folder; the `selected` one; and `records_dir`, the folder
  holding every record. `--no-status` doesn't ask the API whether each deploy runs (on
  Kubernetes, a port-forward each): a deployed one's `running` is `"unchecked"`.
- `list` marks a workflow group deployed without an API key `(unauthenticated)`, one
  recorded but not deployed `not deployed`, and the selected one `(selected)`. It lists
  the workflow groups recorded in `~/.canyonos/workflows/`, the Docker ones on this
  machine.
- `context --set-group` takes a name, ID or the start of an ID, as `stop` does.
- Without a name, `stop`, `clean`, `status`, `logs`, `query`, `sync` and
  `config` act on the workflow group of the folder they run from: one of its
  workflow folders, a folder inside one, or a folder that holds one. Else they act on
  the selected workflow group. A folder that belongs to several workflow groups, with
  none selected, is an error. `status <workflow group>` shows one from any folder, and
  `status` with none to act on lists them.
- A selected workflow group that is no longer recorded is an error until you pick
  another or `--clear` it.

## Deploy to an environment

Development is this machine, and it is the default. Other environments, such as Stage
or Production, are set up in the CanyonOS desktop app. The CLI deploys to them through
the app's `canyonos-app` program.

```bash
canyonos context                    # Development and each environment
canyonos context --set-env stage-2  # deploy, list, status and stop act on Stage 2
canyonos deploy my-workflow         # deploy to Stage 2
canyonos list                       # the deployments on Stage 2
canyonos stop <deployment id>       # stop one of your deployments on Stage 2
canyonos context --set-env local    # go back to Development
canyonos context --delete stage-1   # delete Stage 1 from the desktop app
```

| Command                    | What it does                                                     |
| -------------------------- | ---------------------------------------------------------------- |
| `context`                  | List Development and each environment, and mark the selected one |
| `context --set-env <name>` | Pick the environment `deploy`, `list`, `status` and `stop` use   |
| `context --delete <name>`  | Delete an environment from the desktop app                       |

- The environment a command uses is, highest first, its `--env <name>`, the
  `CANYONOS_ENVIRONMENT` variable, the one `context --set-env` saved, else `local`.
  `local` and `development` both mean Development.
- The desktop app sets `CANYONOS_ENVIRONMENT=local` on every `canyonos` it runs. Those
  commands always run on Development.
- `context --set-env <name>` checks the name against the desktop app's environments. An
  unknown name fails and lists the valid ones. Without the desktop app it fails.
  `--set-env local` forgets the environment.
- `context --clear` forgets the workflow group only. The environment stays selected.
- `context --delete <name>` asks first. Pass `--yes` to skip the question. Without a
  terminal, `--yes` is required. The desktop app refuses while deployments run on
  the environment. The CLI never removes what the environment left on its target. Do
  that in the app. Development can't be deleted. If the deleted environment was
  selected, Development is selected.
- `context --delete` needs a desktop app that can delete environments. With an older
  app it fails and says to update the app.
- `context --json` adds `"environments": [{"name", "label", "kind", "selected"}]` and
  `"selected": "<name>"`. Development is `{"name": "local", "label": "Development",
"kind": "local"}`.
- On an environment, `deploy [folder ...]` runs `canyonos-app deploy`. It passes each
  workflow folder as an absolute path and `--workflow-group` when given. `--upload`
  uploads the workflows from the folder you run it in. It works only on an
  environment. `--target`, `--api-key`, `--no-api-key`, `--serve`, `--verbose` and
  `--detach` work only on Development, and the CLI refuses them. The exit code is the
  app's. `deploy --json` prints `ok`, `code`, `errors`, `environment` and the app's
  `deployment`.
- On an environment, `list` and `status` show the environment's deployments. With
  `--json` they print `ok`, `code`, `errors`, `environment` and `deployments`.
- On an environment, `stop <id> [<id> ...]` stops your deployments with those IDs.
  `stop --all` works only on Development.
- `query`, `chat`, `logs`, `sync`, `serve`, `clean` and `config`
  always run on Development. When another environment is selected, they say so.
- `context` shows where each environment comes from: your IT team, a platform or
  controller you're connected to, added by you, or built in.
- `whoami` shows the environment in effect, such as `Environment: Stage 2 (stage-2)`.
- The CLI finds `canyonos-app` at `CANYONOS_APP`, else on `PATH`, else in
  `/Applications/CanyonOS.app` or `~/Applications/CanyonOS.app` on macOS.
- Before `deploy`, `list`, `status` or `stop` on an environment, the CLI runs
  `canyonos-app version --json`. If the app says it can't run the command, the CLI
  says to update the app. If the app is newer than this CLI can read, the CLI says to
  run `canyonos upgrade`. An app from before `version --json` is used as before.

## Sign in to the platform

`canyonos login` signs you in to the Canyon Code platform. The CanyonOS desktop app
shares the session, so signing in to one signs in to both, and `logout` signs out of
both.

```bash
canyonos login            # in the browser
canyonos login --device   # with a code, on a machine without a browser
canyonos whoami           # who is signed in, in which org, and the environment
canyonos logout           # sign out here and in the desktop app
```

| Command  | What it does                                                                      |
| -------- | --------------------------------------------------------------------------------- |
| `login`  | Sign in through the platform's sign-in page and save the session                  |
| `whoami` | Show who is signed in, the org they act in, their other orgs, and the environment |
| `logout` | End the session at the sign-in server and forget it on this machine               |

- `login` opens the sign-in page in your browser and waits up to 5 minutes. It prints
  the address too, for when the browser doesn't open. `--device` prints an address and
  a code to enter on any device instead, and waits up to 10 minutes.
- `login` asks the platform's `/config` for its sign-in server and client. `--issuer`
  and `--client-id`, or `CANYONOS_LOGIN_ISSUER` and `CANYONOS_LOGIN_CLIENT_ID`, name
  them instead.
- The session is kept encrypted in `~/.canyonos/session.enc`. Its key is in the OS
  keychain, else in `~/.canyonos/session.key`. The CLI and the desktop app each refresh
  it when it expires. Signing in to another platform replaces it, and `login` says so.
- `whoami` asks the platform the session signed in through, or `--platform-url`. It
  fails, and says to run `canyonos login`, when there is no session or the platform
  refuses it.
- An older CLI kept a session in `~/.canyonos/session.json`. `login`, `whoami` and
  `logout` delete it without reading it, so sign in again.

### The platform the CLI signs in to

The CLI picks the platform in this order, highest first:

1. `--platform-url`.
2. `CANYONOS_PLATFORM_URL`.
3. The IT file, `~/.canyonos/config.json`.
4. The hosted platform.

An IT team writes the IT file. The CanyonOS desktop app reads the same file:

```json
{ "platform": { "url": "https://canyonos.example.com/api", "locked": true } }
```

Every call to the platform sends `X-Client: canyonos-cli/<version>`. The platform may
refuse a version that is too old. The error says how to update. If the platform
recommends a newer version, the CLI prints that advice once per command.

## Stop and clean up

```bash
canyonos stop                       # this folder's workflow group, or pick from a list
canyonos stop my-workflow-1a2b3c4d  # a workflow group by name or ID, from any folder
canyonos stop --all                 # every workflow group on this machine
```

| Command | What it does                                                                                                   |
| ------- | -------------------------------------------------------------------------------------------------------------- |
| `stop`  | Stop the workflow group, keeping its `.canyon` and, on Docker, its images                                      |
| `clean` | Stop the workflow group, then remove the agents' images and the workflow group's record, its settings included |

- Both work from any folder. Name workflow groups by name (with or without the start of
  its ID), ID or the start of an ID; a name two workflow groups share is refused, so use
  the ID. Names and `--all` don't mix.
- Without a name, they act on this folder's workflow group, else the selected one
  (`canyonos context --set-group`), else the only workflow group. With more than one, they
  list them: tick the ones you want with space, then press enter. Without a terminal
  they list them and act on none, so pass the names. `stop` lists only the deployed
  ones.
- On Docker, `stop` also stops the CanyonOS API, its database and the dashboard, keeping
  the database's data, when no other workflow group runs.
- `clean` removes the workflow group's record, `~/.canyonos/workflows/<workflow
group>/`, its `workflow_group.yaml` and each workflow's `config/`
  among them, and the skills `convert` installed in its workflow folders, keeping their
  `.canyon`. Run from a folder
  that is not deployed, it also offers to remove that folder's `.canyon` and the skills
  `convert` installed there. It leaves a skill that `convert --scope global` installed.
  When the stop fails or is refused, `clean` removes nothing.
- `clean [<workflow group>] --workflow <workflow>` removes only that workflow, its `config/`
  in the record and, on Docker, its agents' images, which waits up to 4 minutes for its
  replicas to finish their requests. The other workflows keep running.
- `stop --all` stops every workflow group on this machine, even one whose workflow
  folders are deleted, and the CanyonOS API. [Without Docker](LOCAL.md#without-docker),
  it also stops the processes a crashed workflow group left running.
- `clean --all` removes everything CanyonOS put on this machine, for before you
  uninstall: every workflow group, the CanyonOS API, its database and data, the
  dashboard, CanyonOS's images and `~/.canyonos`, the keys included. It asks first; `-y` skips the question.
- `--all` and workflow group names act on this machine only. On Kubernetes,
  `stop` and `clean` act on this folder's workflow in the cluster; see
  [Kubernetes workflow group](KUBERNETES.md).

## Where it runs

| Command     | What it does                                                            |
| ----------- | ----------------------------------------------------------------------- |
| `provision` | Make or tear down an EC2 machine, a local Kubernetes cluster or a ROSA cluster |

- `provision local` makes a local Kubernetes cluster with CanyonOS on it. Run again, it
  keeps the cluster and upgrades CanyonOS on it to the CLI's release. `--workers N` sets a
  new cluster's worker count (default 1), and `--k3d` makes it with k3d instead of kind.
  `provision teardown local` deletes either, and `--all` also removes the local registry
  and its images. See
  [Kubernetes workflow group](KUBERNETES.md#set-up-the-cluster).
- `provision` alone asks whether to provision or tear down, then what: the local cluster, an
  [AWS EC2 machine](EC2.md#create-the-deploying-machine) to deploy from, or a Red Hat
  OpenShift on AWS (ROSA) cluster with CanyonOS on it, which `kubectl` then points at.
  In AWS, nothing is made or deleted until you confirm the summary.
- `provision aws` and `provision teardown aws` skip the first questions and act on the EC2
  machine. `provision teardown` alone asks what to tear down. With
  `--yes` or `--json` they ask nothing, for scripts; see
  [Without a terminal](EC2.md#without-a-terminal). A ROSA cluster is made and torn down
  only through the menus.
- ROSA needs `kubectl`. `provision` signs in to AWS and to Red Hat (a service account or
  an offline token, never saved), offers the OpenShift versions CanyonOS runs on (4.20
  or later), and checks the account's limits and permissions before it makes anything.
  It keeps the cluster's Terraform state in `~/.canyonos/clusters/`, so tear it down
  from the same machine. Then deploy to it as in [OpenShift](KUBERNETES.md#openshift).
- `deploy`, `status`, `query`, `logs`, `serve`, `stop` and `clean` use the
  `target` in the workflow group's `workflow_group.yaml`, else `venv`, this machine
  [without Docker](LOCAL.md#without-docker), or `docker` with an EC2 `provider`.
  `target: docker` runs each agent in its own container, with the dashboard. See
  [Where a workflow deploys](LOCAL.md#where-a-workflow-deploys),
  [Kubernetes workflow group](KUBERNETES.md) and [EC2 workflow group](EC2.md).

## Other commands

| Command                 | What it does                                                          |
| ----------------------- | --------------------------------------------------------------------- |
| `upgrade`               | Upgrade the CLI to the latest release, when installed with `uv tool`  |
| `usage`                 | See or change whether the CLI shares usage reporting with Canyon Code |
| `feedback`              | Send a message to Canyon Code                                         |
| `-v`, `--version`       | Print the installed version                                           |

- `upgrade` on a CLI not installed with `uv tool` changes nothing and prints the
  command that reinstalls it.
- `config rotate-redis-password` gives the workflow group's Redis users new passwords,
  with no downtime, and waits until the old passwords stop working; see
  [Redis users and passwords](../architecture/CONTROLLER.md#redis-users-and-passwords).
- `usage on|off` changes usage reporting without asking; see
  [Usage reporting](#usage-reporting).
- `feedback "message" -y` sends without asking; see [Feedback](#feedback).

## Usage reporting

Usage reporting is on by default. Before the first event is recorded, the CLI prints a
notice on stderr, once. It says that the command that just finished will be reported,
what is sent and which command turns reporting off, and links to this section. That
first event is not sent until your next `canyonos` command, so running
`canyonos usage off` right after the notice deletes it and nothing is ever
sent.

Each run of `new-app`, `convert`, `validate`, `deploy`, `query`, `serve`, `stop` or
`clean` records one event: the command name, whether it succeeded, when it ran, the CLI
version and a random installation id. `clean --all` records none: it deletes your
choice, the installation id and the unsent events with the rest of `~/.canyonos`. No
sensitive information is sent: never your arguments, paths, prompts, code, environment
variables, credentials or anything else.
Events are sent in the background, so sending never slows your commands down or changes
their output. An event is deleted only once the API has stored it.

`canyonos usage off` turns reporting off, deletes the unsent events and
forgets the installation id. `canyonos usage` shows your choice and, in a terminal,
lets you change it. `canyonos usage on` turns reporting on again under a new
id.

Each event holds only these fields:

| Field             | What it holds                                                                                    |
| ----------------- | ------------------------------------------------------------------------------------------------ |
| `event_id`        | A random id for this event, so it is counted once even if it is sent twice                       |
| `installation_id` | The random id of this installation, made with the first event or when you turn reporting back on |
| `command`         | The command that ran, one of those listed above                                                  |
| `succeeded`       | Whether the command succeeded                                                                    |
| `occurred_at`     | When it ran, in UTC to the millisecond                                                           |
| `cli_version`     | The CLI version, for example `0.2.0`                                                             |

## Feedback

`canyonos feedback "your message"` sends your message, up to 4,000 characters, to
Canyon Code right away, with the CLI version, your OS and your CPU type. When usage
reporting has an installation id, that is sent too. Otherwise no installation id is
sent, and the command asks first: `-y` or `--yes` skips the question, and a run without
a terminal and without `--yes` sends nothing.

### Unexpected errors

When a command hits an error it doesn't expect, it shows the error itself with an error
ID, and exits 1. If the cause is on your machine, it also says what to do: free up space
on a full disk, get access to a file or folder, or leave a folder that no longer exists.
It saves the full traceback in `~/.canyonos/errors/<error ID>.log`, which only you can
read, and keeps the last 20. With `--json` the message is in `errors`, or on stderr when
the JSON object can't be written, such as to a full disk.

When the CanyonOS API hits one, it answers 500 `internal_error` with a request ID. The
answer names the cause only to this machine's deploy key, which every command but `query`
and `chat` sends on Docker and venv. For any other caller, such as the dashboard, the
cause is in the API's log. Search it for the request ID:

```bash
docker logs canyonos-api 2>&1 | grep "<request ID>"                          # Docker
grep "<request ID>" ~/.canyonos/venv/api.log                                 # venv
kubectl -n canyonos logs deploy/canyonos-api -c api | grep "<request ID>"    # Kubernetes
```

Both end with a command to copy, which reports the error to Canyon Code:

```bash
canyonos feedback 'canyonos new-app: PermissionError at canyonos.new_app:59, error ID 48feb740'
canyonos feedback 'CanyonOS API error on GET /v1/workflow-groups, request ID 01a2a4dc-039f-7000-82b2-1ea79a79cc0e'
```

The command holds what it shows and nothing else: no path, argument, cause or traceback.
It asks before sending when `feedback` does, so a coding agent adds `--yes` once you
agree.
