# Installation

## Requirements

- **Must have:** on macOS and Linux, nothing but CanyonOS: by default, a deploy runs
  [without Docker](guides/LOCAL.md#without-docker), and so does `canyonos quickstart`.
- **Optional**, each only for its task:
    - [Docker](https://docs.docker.com/get-docker/) with Compose v2, to deploy with
      `target: docker` or on EC2. A deploy on a Windows machine needs it.
    - A coding agent that runs in your terminal, such as Claude Code or Codex, to
      [convert an existing workflow](guides/CONVERT_WORKFLOW.md).
    - A CanyonOS model key, for agents that call models through
      [CanyonOS model access](guides/MODEL_ACCESS.md) on your own machines.
    - An AWS account, to deploy on [EC2](guides/EC2.md).
    - `kubectl` set to a cluster running the CanyonOS operator, to deploy on
      [Kubernetes](guides/KUBERNETES.md). A local cluster also needs
      [`kind`](https://kind.sigs.k8s.io/docs/user/quick-start/#installation).

## Install

With [uv](https://docs.astral.sh/uv/getting-started/installation/) installed:

```bash
uv tool install canyonos      # recommended
```

That works on macOS, Linux and Windows, and `canyonos upgrade` can update it later.

### Other ways to install

If you don't use uv, pick one of these instead:

<div class="tabs" markdown>

<div class="tab" data-label="pip" markdown>

Works on any OS with Python 3.10 or newer.

```bash
pip install canyonos
```

</div>

<div class="tab" data-label="Homebrew" markdown>

Works on macOS and Linux.

```bash
brew tap CanyonCodeCoreAI/canyonos https://github.com/CanyonCodeCoreAI/canyonos
brew trust --formula CanyonCodeCoreAI/canyonos/canyonos
brew install canyonos
```

</div>

<div class="tab" data-label="Install script" markdown>

Works on macOS and Linux.

```bash
curl -fsSL https://raw.githubusercontent.com/CanyonCodeCoreAI/canyonos/main/packages/cli/install.sh | sh
```

</div>

</div>

## Check the install

```bash
canyonos --version
```

It prints the installed version.

A deploy with `target: docker` also needs Docker with Compose v2. `canyonos deploy` checks
for it, starts it when it isn't running, and tells you how to fix what it can't.

**Estimated time:** about 2 minutes.

## The CanyonOS API's database

`DATABASE_URL` is the CanyonOS API's database, where CanyonOS keeps its data. Leave it
unset and CanyonOS runs a Postgres of its own. Set it once, in the shell that runs
`canyonos deploy`, to use a Postgres of yours, which CanyonOS keeps using; see
[Use your own Postgres](guides/DASHBOARD.md#use-your-own-postgres). An agent's own
database takes a name that says what it is for, such as `PROFILE_DATABASE_URL`, never
plain `DATABASE_URL`.

## Next

[Start from scratch](guides/FROM_SCRATCH.md) builds and deploys your first workflow, step by step. To bring an app built with another
framework, see [Convert an existing workflow](guides/CONVERT_WORKFLOW.md). For a guided
first run with a ready-made workflow, run `canyonos quickstart`; it needs Docker
only on Windows, and its first workflow, Hello World, needs no key.

To use CanyonOS from Claude Code, Codex or Cursor, install the [MCP server](guides/MCP.md).
<!-- Until CanyonOS Desktop is released:
To use CanyonOS from Claude Code, Codex or Cursor, install the [MCP server](guides/MCP.md),
or the [desktop app](guides/DESKTOP_APP.md), which connects your AI tools for you.
-->

## Upgrade

```bash
canyonos upgrade      # if you installed with uv; otherwise it prints the command to run
```

The [release notes](https://github.com/CanyonCodeCoreAI/canyonos/releases) list what
changed in each release.

## Uninstall

```bash
canyonos clean --all          # remove every workflow group and everything CanyonOS added
uv tool uninstall canyonos    # or pip uninstall, brew uninstall
rm ~/.local/bin/canyonos      # if you used the install script
```

`clean --all` asks before it deletes anything; add `-y` to skip the question in a
script.
