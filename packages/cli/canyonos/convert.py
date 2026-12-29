# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Logic for `canyonos convert`: install the CanyonOS skill on a coding agent, run it on
this workflow, then check the result with `canyonos validate`."""

import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

from canyonos import env, ui, workflow_group
from canyonos.constants import CANYON_DIR
from canyonos.errors import CommandError
from canyonos.os_support import is_terminal
from canyonos.validate import UNCHECKED, run_validate
from canyonos_shared.workflow_files import is_inside
from utils.tui import can_prompt, select_menu

SKILL_OWNER = "CanyonCodeCoreAI"
SKILL_REPO = "canyonos"
SKILL_REF = env.PROD_SKILL_REF
SKILL_NAME = "converting-to-canyonos"
SKILL_PATH = f"skills/{SKILL_NAME}"

# The skill's source: the ref above for a released CLI, or a checkout's directory.
SKILL_SOURCE = env.skill_source

REPO_URL = f"https://github.com/{SKILL_OWNER}/{SKILL_REPO}"
RAW_URL = f"https://raw.githubusercontent.com/{SKILL_OWNER}/{SKILL_REPO}"


def _tree_url(ref):
    return f"{REPO_URL}/tree/{ref}/{SKILL_PATH}"


def _tarball_url(ref):
    # A bare ref: codeload resolves a branch, tag or commit; refs/heads/ 404s for a tag.
    return f"https://codeload.github.com/{SKILL_OWNER}/{SKILL_REPO}/tar.gz/{ref}"


SCOPES = ("local", "global")
DEFAULT_AGENT = "claude"
DEFAULT_SCOPE = "local"

CONVERT_PROMPT = (
    f"Use the CanyonOS {SKILL_NAME} skill to convert the codebase in this directory to a "
    "canyonos-compatible format. Put every conversion result in a new .canyon folder and "
    "leave the application's own source untouched. The only file outside .canyon that is "
    "yours to update is .gitignore, which the skill's own preparation step writes."
)

UNATTENDED_NOTE = (
    " This conversion is unattended: there is no terminal and nobody can answer you. "
    "Do not ask questions or request approval. Use the skill's documented unattended "
    "defaults and report the choices you made. Complete the whole porting checklist: "
    "the port is done only when `canyonos validate` exits 0. Stop after reporting the "
    "validation result; canyonos convert never deploys or asks whether to deploy. If a "
    "required decision has no safe documented default, report it as a blocker and stop "
    "without a question."
)

# The leaf name of every install path must match the skill's own `name:`
# frontmatter or the agent won't resolve it.

AGENTS = {
    "claude": {
        "label": "Claude Code",
        "cli": "claude",
        "attended": [],
        "unattended": [
            "-p",
            "--verbose",
            "--output-format",
            "stream-json",
            "--permission-mode",
            "bypassPermissions",
        ],
        "skill_dirs": {
            "local": f".claude/skills/{SKILL_NAME}",
            "global": os.path.expanduser(f"~/.claude/skills/{SKILL_NAME}"),
        },
    },
    "codex": {
        "label": "Codex",
        "cli": "codex",
        "attended": ["-c", "sandbox_workspace_write.network_access=true"],
        "unattended": [
            "exec",
            "--sandbox",
            "workspace-write",
            "-c",
            "sandbox_workspace_write.network_access=true",
        ],
        "skill_dirs": {
            "local": f".codex/skills/{SKILL_NAME}",
            "global": os.path.expanduser(f"~/.codex/skills/{SKILL_NAME}"),
        },
    },
    "gemini": {
        "label": "Gemini CLI",
        "cli": "gemini",
        "attended": [],
        "unattended": ["--yolo", "-p"],
        "skill_dirs": {
            "local": f".gemini/skills/{SKILL_NAME}",
            "global": os.path.expanduser(f"~/.gemini/skills/{SKILL_NAME}"),
        },
    },
    "opencode": {
        "label": "OpenCode",
        "cli": "opencode",
        "attended": ["--prompt"],
        "unattended": ["run", "--auto"],
        "skill_dirs": {
            "local": f".opencode/skills/{SKILL_NAME}",
            "global": os.path.expanduser(f"~/.config/opencode/skills/{SKILL_NAME}"),
        },
    },
    "pi": {
        "label": "Pi",
        "cli": "pi",
        "attended": [],
        "unattended": ["-p"],
        "skill_dirs": {
            "local": f".pi/skills/{SKILL_NAME}",
            "global": os.path.expanduser(f"~/.pi/agent/skills/{SKILL_NAME}"),
        },
    },
    "copilot": {
        "label": "GitHub Copilot CLI",
        "cli": "copilot",
        "attended": ["-i"],
        "unattended": ["--allow-all", "-p"],
        "skill_dirs": {
            "local": f".github/skills/{SKILL_NAME}",
            "global": os.path.expanduser(f"~/.copilot/skills/{SKILL_NAME}"),
        },
    },
    "cursor": {
        "label": "Cursor CLI",
        "cli": "cursor-agent",
        "attended": [],
        "unattended": ["-p", "--force"],
        "skill_dirs": {
            "local": f".cursor/skills/{SKILL_NAME}",
            "global": os.path.expanduser(f"~/.cursor/skills/{SKILL_NAME}"),
        },
    },
    "droid": {
        "label": "Factory Droid",
        "cli": "droid",
        "attended": [],
        "unattended": ["exec", "--auto", "high"],
        "skill_dirs": {
            "local": f".factory/skills/{SKILL_NAME}",
            "global": os.path.expanduser(f"~/.factory/skills/{SKILL_NAME}"),
        },
    },
    "grok": {
        "label": "Grok Build",
        "cli": "grok",
        "attended": [],
        "unattended": ["--always-approve", "--trust", "-p"],
        "skill_dirs": {
            "local": f".grok/skills/{SKILL_NAME}",
            "global": os.path.expanduser(f"~/.grok/skills/{SKILL_NAME}"),
        },
    },
    "devin": {
        "label": "Devin for Terminal",
        "cli": "devin",
        "attended": ["--"],
        "unattended": [
            "--permission-mode",
            "dangerous",
            "--respect-workspace-trust",
            "false",
            "-p",
        ],
        "skill_dirs": {
            "local": f".devin/skills/{SKILL_NAME}",
            "global": os.path.expanduser(f"~/.config/devin/skills/{SKILL_NAME}"),
        },
    },
    "mastra": {
        "label": "Mastra Code",
        "cli": "mastracode",
        "attended": ["--tui-prompt"],
        "unattended": ["-p"],
        "skill_dirs": {
            "local": f".mastracode/skills/{SKILL_NAME}",
            "global": os.path.expanduser(f"~/.mastracode/skills/{SKILL_NAME}"),
        },
    },
    "deepagents": {
        "label": "Deep Agents",
        "cli": "dcode",
        "attended": ["-m"],
        "unattended": ["-S", "all", "-n"],
        "skill_dirs": {
            "local": f".deepagents/skills/{SKILL_NAME}",
            "global": os.path.expanduser(f"~/.deepagents/agent/skills/{SKILL_NAME}"),
        },
    },
    "vibe": {
        "label": "Mistral Vibe",
        "cli": "vibe",
        "attended": [],
        "unattended": ["--auto-approve", "-p"],
        "skill_dirs": {
            "local": f".vibe/skills/{SKILL_NAME}",
            "global": os.path.expanduser(f"~/.vibe/skills/{SKILL_NAME}"),
        },
    },
    "cline": {
        "label": "Cline",
        "cli": "cline",
        "attended": ["-i"],
        "unattended": ["--auto-approve", "true"],
        "skill_dirs": {
            "local": f".cline/skills/{SKILL_NAME}",
            "global": os.path.expanduser(f"~/.cline/skills/{SKILL_NAME}"),
        },
    },
}


def _prompt_agent():
    options = [(key, spec["label"]) for key, spec in AGENTS.items()]
    return select_menu(
        options, title="Which coding agent should convert this workflow?"
    )


def _prompt_scope(agent):
    dirs = AGENTS[agent]["skill_dirs"]
    options = [
        ("local", f"This workflow only ({dirs['local']})"),
        ("global", f"Globally ({dirs['global']})"),
    ]
    return select_menu(options, title="Where should the CanyonOS skill be installed?")


def _replace_dir(source, dest):
    """Move `source` onto `dest`, replacing whatever was there."""
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    if os.path.isdir(dest):
        shutil.rmtree(dest)
    shutil.move(source, dest)


def _copy_from_directory(source, dest):
    """Install the skill straight from a checkout. Copies rather than moves, so
    the source survives -- including when it *is* `dest`, e.g. converting inside
    this repo."""
    with tempfile.TemporaryDirectory() as tmp:
        staged = os.path.join(tmp, SKILL_NAME)
        shutil.copytree(source, staged)
        _replace_dir(staged, dest)


def _fetch_with_git(dest, ref):
    """Sparse-checkout just the skill path -- no full-repo download, no Node."""
    if not shutil.which("git"):
        return False

    with tempfile.TemporaryDirectory() as tmp:
        clone = os.path.join(tmp, "repo")
        cloned = subprocess.run(
            [
                "git",
                "clone",
                "--depth",
                "1",
                "--filter=blob:none",
                "--sparse",
                "--branch",
                ref,
                REPO_URL,
                clone,
            ],
            capture_output=True,
        )
        if cloned.returncode != 0:
            return False

        sparse = subprocess.run(
            ["git", "-C", clone, "sparse-checkout", "set", SKILL_PATH],
            capture_output=True,
        )
        skill = os.path.join(clone, SKILL_PATH)
        if sparse.returncode != 0 or not os.path.isdir(skill):
            return False

        _replace_dir(skill, dest)
    return True


def _fetch_with_tarball(dest, ref):
    prefix = f"{SKILL_PATH}/"
    with tempfile.TemporaryDirectory() as tmp:
        archive = os.path.join(tmp, "repo.tar.gz")
        try:
            with urllib.request.urlopen(_tarball_url(ref), timeout=60) as response:
                with open(archive, "wb") as out:
                    shutil.copyfileobj(response, out)
        except OSError:
            return False

        staged = os.path.join(tmp, "skill")
        found = False
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar.getmembers():
                # Drop the archive's top folder, named by how GitHub mangles the ref.
                _, _, path = member.name.partition("/")
                if not path.startswith(prefix) or not member.isfile():
                    continue
                relative = os.path.relpath(path, SKILL_PATH)
                target = os.path.join(staged, relative)
                # Never let an archive entry write outside the staging dir.
                if relative == os.curdir or not is_inside(
                    staged, target, follow_symlinks=False
                ):
                    continue
                extracted = tar.extractfile(member)
                if extracted is None:
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "wb") as out:
                    shutil.copyfileobj(extracted, out)
                found = True

        if not found:
            return False
        _replace_dir(staged, dest)
    return True


def _pin_doc_links(dest, ref):
    """Point the skill's links at the docs of `ref`, the release it came from,
    rather than at whatever `main` says by the time it is read."""
    for root, _, files in os.walk(dest):
        for name in files:
            if not name.endswith(".md"):
                continue
            path = os.path.join(root, name)
            # newline="": the skill's own line endings, the same on every OS.
            with open(path, encoding="utf-8", newline="") as source:
                text = source.read()
            pinned = text.replace(f"{RAW_URL}/main/", f"{RAW_URL}/{ref}/")
            if pinned == text:
                continue
            with open(path, "w", encoding="utf-8", newline="") as target:
                target.write(pinned)


FETCH_STRATEGIES = (
    ("git", _fetch_with_git),
    ("tarball", _fetch_with_tarball),
)


def _install_skill(dest, source=SKILL_SOURCE):
    """Install the skill into `dest` from `source` -- an existing directory to
    copy, otherwise a git ref to fetch. Raises when it can't."""
    # Not `isdir` alone: a workflow may have a folder named like the production ref.
    if source != SKILL_REF and os.path.isdir(source):
        try:
            _copy_from_directory(source, dest)
        except OSError as error:
            raise CommandError(
                f"Could not copy the CanyonOS skill from {source} to {dest}: {error}"
            ) from None
        ui.ok(f"Copied the CanyonOS skill from {source}.")
        return

    for name, fetch in FETCH_STRATEGIES:
        try:
            if fetch(dest, source):
                _pin_doc_links(dest, source)
                ui.ok(f"Fetched the CanyonOS skill via {name}.")
                return
        except OSError:
            pass
        ui.hint(f"{name} fetch unavailable, trying the next option...")

    raise CommandError(
        f"Could not fetch the CanyonOS skill from {_tree_url(source)}. Install git, or "
        "check network access, then run `canyonos convert` again.",
        "unreachable",
    )


def _log_path() -> str:
    """Name the file under `~/.canyonos/convert/` that an unattended run writes the
    agent's output to, after the folder it runs in. It is not in a workflow group's
    record, since the folder may belong to no workflow group yet."""
    name = workflow_group.normalise(workflow_group.folder_name())
    return os.path.join(os.path.expanduser("~/.canyonos"), "convert", f"{name}.log")


def _launch_agent(agent: str, prompt: str, log_path: str | None) -> int:
    spec = AGENTS[agent]
    if not shutil.which(spec["cli"]):
        raise CommandError(
            f"`{spec['cli']}` not found on PATH; install {spec['label']} first, or pick "
            "another agent with --agent.",
            "tool_missing",
        )

    if log_path:
        prompt += UNATTENDED_NOTE
    argv = [spec["cli"], *spec["unattended" if log_path else "attended"], prompt]
    if not log_path:
        return subprocess.run(argv, check=False).returncode
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    ui.say(f"{spec['label']} is running unattended; its output goes to {log_path}")
    with open(log_path, "wb") as log:
        return subprocess.run(argv, stdout=log, stderr=log, check=False).returncode


def _report_port() -> bool:
    if not os.path.isdir(CANYON_DIR):
        ui.fail(f"Conversion incomplete: no {CANYON_DIR}/ was produced.")
        return False

    status = run_validate(CANYON_DIR)
    if status == 0:
        ui.ok(f"Conversion complete: {CANYON_DIR}/ passed validation.")
        return True
    if status == UNCHECKED:
        ui.fail(f"Conversion unverified: {CANYON_DIR}/ could not be validated.")
        return False

    ui.fail(
        f"Conversion incomplete: {CANYON_DIR}/ did not pass validation. See why with "
        f"`canyonos validate {CANYON_DIR}`, then run `canyonos convert` again."
    )
    return False


def run_convert(
    agent: str | None = None,
    scope: str | None = None,
    yes: bool = False,
    install_only: bool = False,
) -> bool:
    can_ask = can_prompt() and not ui.console.quiet
    if not yes and (agent is None or scope is None) and not can_ask:
        raise CommandError(
            "`canyonos convert` needs a terminal for the agent and scope menus. "
            f"Re-run with --agent {DEFAULT_AGENT} --scope {DEFAULT_SCOPE}, "
            "or with -y to take those defaults.",
            "needs_terminal",
        )

    if agent is None:
        agent = DEFAULT_AGENT if yes else _prompt_agent()
        if agent is None:
            ui.say("Cancelled.")
            return False

    if scope is None:
        scope = DEFAULT_SCOPE if yes else _prompt_scope(agent)
        if scope is None:
            ui.say("Cancelled.")
            return False

    spec = AGENTS[agent]
    dest = spec["skill_dirs"][scope]
    ui.say(f"Installing CanyonOS skill for {spec['label']} into {dest}...")
    _install_skill(dest)
    ui.json_result.update(agent=agent, skill=dest)
    if install_only:
        ui.ok(f"{spec['label']} can use the skill in {dest} to convert this workflow.")
        return True

    # The agent's TUI needs stdin and stdout; without both, or with -y or --json, run
    # unattended.
    attended = (
        not yes
        and not ui.console.quiet
        and is_terminal(sys.stdin)
        and is_terminal(sys.stdout)
    )
    log_path = None if attended else _log_path()
    ui.say(f"Launching {spec['label']}...")
    ui.json_result["log"] = log_path
    status = _launch_agent(agent, CONVERT_PROMPT, log_path)
    if status != 0:
        ui.fail(f"Conversion incomplete: {spec['label']} exited with status {status}.")
    elif _report_port():
        return True
    if log_path:
        with open(log_path, encoding="utf-8", errors="replace") as log:
            ui.hint(f"Last lines of {log_path}:")
            ui.say("".join(log.readlines()[-20:]).rstrip())
    return False
