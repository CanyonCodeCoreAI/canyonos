# Style

Rules for code and docs that reviewers check. CI enforces the formatting and lint
rules; see [Testing](TESTING.md#checks).

## Names

- **CanyonOS** in prose. `canyonos` only for the command, package, or image name, in
  code formatting: `canyonos deploy`, `canyonos-core`.
- **Canyon Code** for the company. Never "CanyonCode" or "Canyon OS".
- Components are capitalized: Global Controller, Local Controller, LLM Gateway,
  Reconciler.
- One word per thing, in code, comments, logs and docs:
    - _machine_: a computer, this one or a cloud VM. Never "instance" or "node".
    - _agent_: one entry under `agents:` in `workflow_config.yaml`. Never "service".
      Its config is an _agent spec_: `agent_spec` for one, `agent_specs` for the list,
      `agent_specs_by_name` for the lookup.
    - _replica_: one running copy of an agent; an agent has N. Its ID is
      `<agent>-<8 hex characters>`, the first 8 of a UID its orchestrator gives it,
      e.g. `Alpha-1a2b3c4d`. Never "instance".
    - _container_: the Docker container itself (`container_name`, `container_port`,
      `docker` commands). Redis, the metrics collector and the Global Controller run in
      containers too, so not every container is a replica.
    - _orchestrator_: what starts, replaces and removes an agent's replicas; on Docker
      and EC2, CanyonOS's own reconciler; on Kubernetes, the operator and Kubernetes.
      The Global Controller decides how many replicas each agent should have and asks
      `gc.orchestrator` (`controller/orchestrator.py`) to run them. Never "replica
      manager" or "backend", and never call it "replicas", which are the running
      copies.
    - _workflow_: one folder deployed with `canyonos deploy`, keyed by its
      `workflow_id`. Never "project" or "folder".
    - _workflow group_: the workflows deployed together, keyed by `workflow_group_id`;
      `workflow_group` in code. Never "deployment".
    - _CanyonOS API_: the Bun API in `packages/api`, on `8080`, the one HTTP door to
      CanyonOS; its Postgres is _the database_. _dashboard_: only the optional web app
      in `packages/web`, one client of the API like any other. Never call the API or
      the database part of the dashboard.
    - Names that predate this and stay: stored Redis keys such as `agent_instance:*` and
      `agent:<name>:instances`, AWS API names such as `run_instances` or
      `InstanceType`, and Kubernetes and operator names such as the `CanyonProject`
      resource, its `project_id` and `apply-project`.
- Name a variable for what it holds, with its subject: `memory_per_call`, not
  `per_call`. If the code already has a word for that thing, use it rather than a new
  one: the cap on one replica's calls is `max_workers`, not `replica_limit`.

## Files and folders

- Markdown files: `UPPER_SNAKE_CASE.md` (`LLM_GATEWAY.md`, `CONTRIBUTING.md`), except
  where a tool fixes the name: `docs/index.md`, `.github/pull_request_template.md`.
- Folders: lowercase (`docs/guides/`, not `docs/GUIDES/`).
- Architecture docs: `docs/architecture/<COMPONENT>.md`.
- Every folder a reader browses to has a `README.md`.

## Docstrings

Write a docstring only when it says something reading the code can't: how the piece
fits with other functions, or what it touches outside the code, such as files, Redis,
Docker or a cloud API. Write it for someone who has never seen the code and has no
patience for filler.

- **Add what the name can't say.** Say where it's used (the command or process it
  serves), what it returns, and what it changes. `"""Table of the configured agents."""`
  on `_agents_table` says nothing new.
- **Stay high level.** Describe the whole ("each agent's settings"), not its fields,
  columns, keys, or options. For a command dispatcher, say it runs the given command;
  don't list what each command does.
- **Say where output ends up.** "shows in the terminal", "writes a file under
  `~/.canyonos`", "logs". Not "prints". Spell out flows in words ("when you choose View
  in `canyonos config`"), not shorthand like "config → View".
- **Use the product's words, not the code's.** "one section of the config", not "a
  flat-ish dict". Don't use internal names like "sync manifest"; say what the thing is,
  and name files by their real names (`workflow_config.yaml`).
- **Write a sentence with a verb.** "Find the config file…; if it doesn't exist, show an
  error in the terminal and return None." Not "Resolved config path, or None after
  reporting that it's missing."
- **Entry points say what they do,** not just who runs them. A process's `main` says
  what the process does while it runs.
- **Format:** one line when it fits, two when needed. Lines stay within 88 columns, and
  a wrapped docstring shouldn't leave one word or a lone `"""` on its last line.
- **Don't grow it with each change.** When you change a function, class or file, edit
  its docstring only when the change alters what it is for, and keep it short.

Examples from the CLI:

```python
def _agents_table(agent_specs):
    """Build a read-only table of agent settings, shown in the terminal when you choose
    View in `canyonos config`."""

def _redis_outlived_its_password():
    """True when this workflow group's Redis container still runs on the active Docker
    engine but its password file under `~/.canyonos/workflows/` is gone, so a new
    password would not open it."""
```

## Comments

No comments that explain or justify a decision, a workaround or past behavior. If one is
really needed, it goes in a short docstring on the file or on a large class or function.

## License header

Every new source file starts with this two-line SPDX header, in the file's comment style
(shown with `#`; use `//` in TypeScript and Protobuf, `--` in SQL):

```text
# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only
```

Markdown, JSON and the other files listed in `REUSE.toml` get their license from there
instead.

## Docs

- Describe what the code does now. A feature that is not merged yet is documented in
  its own pull request.
- Say each fact once, on the page that owns it, and link to it from the others.
- Commands, flags, file names, config keys, and ports go in code formatting:
  `canyonos query`, `--json`, `workflow_config.yaml`, `replicas`, `8080`.
- Commands and requests a reader will run go in fenced blocks with a language tag
  (`bash`, `yaml`, `python`).
- Keep fenced blocks out of lists. The docs site renders a block inside a list item
  outside the list and breaks its numbering, so end the list, or write the steps as
  paragraphs with the blocks between them.
- Use the real default ports and paths, the same in every doc.
- Use a table for content with the same fields per row, and pad its columns.
- Wrap prose at 88 characters.
- Write the docs in `docs/` by hand; see the [AI policy](README.md#ai-policy).
- Build them with `mkdocs build --strict` before a pull request; see
  [Testing](TESTING.md#docs).
