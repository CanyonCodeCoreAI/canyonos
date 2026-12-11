# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
Environments a person set up in the CanyonOS desktop app, such as Stage or Production,
and the commands that act on them: `canyonos context` (list, `--set-env`, `--delete`), and
`deploy`, `list`, `status` and `stop` when an environment other than Development is in
effect. Those four then run the desktop app's binary, `canyonos-app`, which does the
work. Every other command runs on Development, this machine.

The environment in effect is, highest first: a command's `--env`, the
CANYONOS_ENVIRONMENT variable, the `environment` that `context --set-env` saved in
`~/.canyonos/context.json`, else `local`. The desktop app sets
CANYONOS_ENVIRONMENT=local on every `canyonos` it runs, because `canyonos-app deploy`
runs `canyonos deploy` itself. Honouring the variable keeps that inner call on this
machine instead of forwarding it back to the app.

`context --delete` runs `canyonos-app environments delete <name>`. An older app ignores
the extra words and only lists, so the CLI lists again afterwards and checks the
environment is gone.

The app is found at CANYONOS_APP when set, else as `canyonos-app` on PATH, else in
CanyonOS.app under /Applications or ~/Applications on macOS.
"""

import json
import urllib.parse
import os
import shutil
import subprocess
import sys
from pathlib import Path

from canyonos import context, ui

APP_VAR = "CANYONOS_APP"
ENVIRONMENT_VAR = "CANYONOS_ENVIRONMENT"
APP_NAME = "canyonos-app"
_MACOS_APP = Path("Applications") / "CanyonOS.app" / "Contents" / "MacOS" / APP_NAME

LOCAL = "local"
DEVELOPMENT = "Development"
_LOCAL_NAMES = frozenset({LOCAL, "development"})

INSTALL_APP = "Install the CanyonOS desktop app to deploy to other environments."
BACK_TO_DEVELOPMENT = "Run `canyonos context --set-env local` to use Development."

# Commands that run `canyonos-app` when an environment other than Development is in effect.
FORWARDED_COMMANDS = ("deploy", "list", "status", "stop")
# Commands that act on one workflow group of this machine and always run on Development.
DEVELOPMENT_ONLY_COMMANDS = (
    "test",
    "curl",
    "chat",
    "logs",
    "sync",
    "remove",
    "serve",
    "doctor",
    "clean",
    "config",
)


def _executable(path):
    return path.is_file() and os.access(path, os.X_OK)


def find_app():
    """The path of `canyonos-app`, or None when the desktop app is not installed. A
    CANYONOS_APP that names no program means none, without looking further."""
    configured = os.environ.get(APP_VAR, "").strip()
    if configured:
        path = Path(configured).expanduser()
        return str(path) if _executable(path) else None
    found = shutil.which(APP_NAME)
    if found:
        return found
    if sys.platform == "darwin":
        for root in (Path("/"), Path.home()):
            if _executable(root / _MACOS_APP):
                return str(root / _MACOS_APP)
    return None


def normalize(name):
    """`name` as the CLI keeps it: `local` for Development, whichever way it is typed."""
    name = name.strip()
    return LOCAL if name.lower() in _LOCAL_NAMES else name


def in_effect(flag=None):
    """The name of the environment a command acts on: `flag` (its `--env`), else
    CANYONOS_ENVIRONMENT, else the selected one, else `local`."""
    if flag and flag.strip():
        return normalize(flag)
    variable = os.environ.get(ENVIRONMENT_VAR, "").strip()
    if variable:
        return normalize(variable)
    selected = context.selected_environment()
    return normalize(selected) if selected else LOCAL


def _run_app(app, args, capture=False, quiet=False):
    """Run `canyonos-app` with `args`. Its stderr reaches the user unless `quiet`. Its
    stdout is returned when `capture`, else it reaches the user too."""
    try:
        return subprocess.run(
            [app, *args],
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.DEVNULL if quiet else None,
            text=True,
            check=False,
        )
    except OSError as e:
        raise RuntimeError(
            f"Could not run the CanyonOS desktop app at {app}. {e}."
        ) from None


def _read_json(done, what):
    try:
        return json.loads(done.stdout)
    except ValueError:
        raise RuntimeError(
            f"The CanyonOS desktop app sent {what} the CLI cannot read."
        ) from None


def app_environments(app, quiet=False):
    """The environments set up in the desktop app, each as `name`, `label` and `kind`."""
    done = _run_app(app, ["environments", "--json"], capture=True, quiet=quiet)
    if done.returncode != 0:
        raise RuntimeError(
            "The CanyonOS desktop app could not list its environments. "
            f"It exited with code {done.returncode}."
        )
    listed = _read_json(done, "an environment list")
    try:
        return [
            {
                "name": str(entry["name"]),
                "label": str(entry.get("label") or entry["name"]),
                "kind": str(entry.get("kind") or ""),
                # Where the app found it: the IT file, a platform or controller, your file, or
                # built in. Apps before canyonos.conf don't say.
                **({"source": str(entry["source"])} if entry.get("source") else {}),
            }
            for entry in listed
            if normalize(str(entry["name"])) != LOCAL
        ]
    except (KeyError, TypeError, AttributeError):
        raise RuntimeError(
            "The CanyonOS desktop app sent an environment list the CLI cannot read."
        ) from None


def label_of(name):
    """What people call environment `name`: Development for local, else its label in
    the desktop app, else the name itself when the app cannot say."""
    if name == LOCAL:
        return DEVELOPMENT
    app = find_app()
    if app is None:
        return name
    try:
        environments = app_environments(app, quiet=True)
    except RuntimeError:
        return name
    return next((e["label"] for e in environments if e["name"] == name), name)


def describe_in_effect():
    """`<label> (<name>)` of the environment in effect, for `canyonos whoami`."""
    try:
        name = in_effect()
    except RuntimeError:
        name = LOCAL
    return f"{label_of(name)} ({name})"


def source_label(source):
    """Where an environment comes from, in a few words: "from your IT team", "built in",
    "from app.canyonos.ai". Empty when the app doesn't say."""
    if not source:
        return ""
    kind, _, where = source.partition(":")
    host = urllib.parse.urlparse(where).netloc or where
    return {
        "it": "from your IT team",
        "user": "added by you",
        "builtin": "built in",
        "platform": f"from {host}",
        "controller": f"from the controller at {host}",
    }.get(kind, source)


def run_contexts(as_json=False):
    """Run `canyonos context`: list Development and each environment the desktop app
    has, marking the one in effect. With `as_json`, print one JSON object instead."""
    selected = in_effect()
    app = find_app()
    listed = [{"name": LOCAL, "label": DEVELOPMENT, "kind": LOCAL}]
    if app is not None:
        listed += app_environments(app)
    entries = [{**entry, "selected": entry["name"] == selected} for entry in listed]
    if as_json:
        print(json.dumps({"environments": entries, "selected": selected}, indent=2))
        return True
    width = max(len(entry["label"]) for entry in entries)
    for entry in entries:
        mark = "  (selected)" if entry["selected"] else ""
        source = source_label(entry.get("source"))
        source = f"  {source}" if source else ""
        ui.say(f"* {entry['label']:<{width}}  {entry['name']}{mark}{source}")
    if app is None:
        ui.hint(INSTALL_APP)
    elif selected not in {entry["name"] for entry in entries}:
        ui.warn(
            f"The selected environment `{selected}` is not set up in the CanyonOS "
            "desktop app. Pick another with `canyonos context --set-env <name>`."
        )
    return True


def run_select_environment(name):
    """Run `canyonos context --set-env`: keep `name` as the environment `deploy`,
    `list`, `status` and `stop` act on, or go back to Development for `local`. Returns
    False when the desktop app is missing or has no environment `name`."""
    name = normalize(name)
    if name == LOCAL:
        context.save_environment(None)
        ui.ok(f"Selected {DEVELOPMENT}. Commands run on this machine.")
        _warn_when_overridden(LOCAL)
        return True
    app = find_app()
    if app is None:
        ui.fail(INSTALL_APP)
        return False
    picked = _find(app_environments(app), name)
    if picked is None:
        return False
    context.save_environment(picked["name"])
    ui.ok(f"Selected {picked['label']} ({picked['name']}).")
    ui.hint(
        f"deploy, list, status and stop now run on {picked['label']}. "
        f"Other commands still run on {DEVELOPMENT}."
    )
    _warn_when_overridden(picked["name"])
    return True


def _find(environments, name):
    """The environment of `environments` named `name`, by name or label. Says which
    names there are and returns None when there is none."""
    picked = next((e for e in environments if e["name"] == name), None) or next(
        (e for e in environments if e["label"].lower() == name.lower()), None
    )
    if picked is None:
        names = ", ".join([LOCAL] + [e["name"] for e in environments])
        ui.fail(f"No environment is named `{name}`. The environments are {names}.")
    return picked


def run_delete_environment(name, yes=False):
    """Run `canyonos context --delete`: delete environment `name` from the desktop app,
    after asking unless `yes`. The app refuses while deployments run there, and never
    removes what the environment left on its target. Selects Development when the
    deleted environment was selected. Returns False when nothing was deleted."""
    name = normalize(name)
    if name == LOCAL:
        ui.fail(f"{DEVELOPMENT} is this machine. It can't be deleted.")
        return False
    app = find_app()
    if app is None:
        ui.fail(INSTALL_APP)
        return False
    picked = _find(app_environments(app), name)
    if picked is None:
        return False
    label = f"{picked['label']} ({picked['name']})"
    if not yes:
        if not sys.stdin.isatty():
            ui.fail(f"Pass --yes to delete {label} without asking.")
            return False
        answer = ui.ask(f"Delete {label} from the CanyonOS desktop app? [y/N]")
        if answer.lower() not in {"y", "yes"}:
            ui.say(f"{label} was not deleted.")
            return False
    done = _run_app(app, ["environments", "delete", picked["name"]], capture=True)
    if done.returncode != 0:
        ui.fail(
            f"The CanyonOS desktop app did not delete {label}. "
            f"It exited with code {done.returncode}."
        )
        return False
    if any(e["name"] == picked["name"] for e in app_environments(app)):
        ui.fail(
            f"Your CanyonOS desktop app can't delete environments yet. Update it, or "
            f"delete {picked['label']} in the app under Deployments."
        )
        return False
    ui.ok(f"Deleted {label}.")
    try:
        selected = context.selected_environment()
    except RuntimeError:
        selected = None
    if selected and normalize(selected) == picked["name"]:
        context.save_environment(None)
        ui.hint(f"It was the selected environment. {DEVELOPMENT} is selected now.")
    return True


def _warn_when_overridden(name):
    variable = os.environ.get(ENVIRONMENT_VAR, "").strip()
    if variable and normalize(variable) != name:
        ui.warn(
            f"{ENVIRONMENT_VAR} is set to `{variable}` in this shell. "
            "Commands here use it instead of the selected environment."
        )


def environment_for(args):
    """The environment a command forwards to `canyonos-app`, or None when it runs here.
    A command that only runs on Development says so when another one is selected."""
    if args.command in FORWARDED_COMMANDS:
        name = in_effect(getattr(args, "environment", None))
        return None if name == LOCAL else name
    if args.command in DEVELOPMENT_ONLY_COMMANDS:
        try:
            name = in_effect()
        except RuntimeError:
            return None
        if name != LOCAL:
            ui.notice(
                f"This command runs on {DEVELOPMENT}. "
                f"The selected environment is {label_of(name)}."
            )
    return None


# The JSON shape of the app's answers this CLI reads (`canyonos-app version --json`).
APP_SCHEMA = 1
# What each forwarded command needs the app to support.
_NEEDS = {
    "deploy": "deploy.env",
    "list": "deployments.json",
    "status": "deployments.json",
    "stop": "stop.env",
}
_capabilities_by_app = {}


def app_capabilities(app):
    """What `canyonos-app` says it supports: `(schema, capabilities)`, or None for an app
    from before `version --json`, which supports every forwarded command. Asked once per
    app per command."""
    if app not in _capabilities_by_app:
        done = _run_app(app, ["version", "--json"], capture=True, quiet=True)
        answer = None
        if done.returncode == 0:
            try:
                parsed = json.loads(done.stdout)
                answer = (int(parsed["schema"]), set(parsed["capabilities"]))
            except (ValueError, KeyError, TypeError):
                answer = None
        _capabilities_by_app[app] = answer
    return _capabilities_by_app[app]


def _unsupported(app, command, name):
    """Why `canyonos-app` can't run `command` for this CLI, or None when it can."""
    known = app_capabilities(app)
    if known is None:
        return None
    schema, capabilities = known
    if schema > APP_SCHEMA:
        return (
            "This canyonos CLI is too old for the installed CanyonOS desktop app. "
            "Run `canyonos upgrade`."
        )
    if _NEEDS[command] not in capabilities:
        return (
            f"The installed CanyonOS desktop app can't {command} on {label_of(name)}. "
            "Update the app, then try again."
        )
    return None


def run_on_environment(name, args):
    """Run `deploy`, `list`, `status` or `stop` on environment `name` through
    `canyonos-app`. Returns the exit code."""
    app = find_app()
    if app is None:
        ui.fail(INSTALL_APP)
        ui.hint(BACK_TO_DEVELOPMENT)
        return 1
    problem = _unsupported(app, args.command, name)
    if problem:
        ui.fail(problem)
        ui.hint(BACK_TO_DEVELOPMENT)
        return 1
    if args.command == "deploy":
        return _deploy(app, name, args)
    if args.command == "stop":
        return _stop(app, name, args)
    return _list(app, name, args)


def _refuse_local_options(name, options, doing):
    """Fail on the first option in `options`, `(flag, given)` pairs, that was given:
    it only works on Development. Returns whether one was."""
    for flag, given in options:
        if given:
            ui.fail(
                f"{flag} only works on {DEVELOPMENT}. "
                f"Remove it to {doing} on {label_of(name)}."
            )
            return True
    return False


def _print_json_result(code, name, **result):
    ok = code == 0
    print(
        json.dumps(
            {
                "ok": ok,
                "code": None if ok else "failed",
                "errors": ui.failures,
                "environment": name,
                **result,
            },
            indent=2,
        )
    )


def _deploy(app, name, args):
    if _refuse_local_options(
        name,
        (
            ("--target", args.target),
            ("--api-key", args.api_key is not None),
            ("--no-api-key", args.no_api_key),
            ("--serve", args.serve is not None),
            ("--verbose", args.verbose),
            ("--detach", args.detach),
        ),
        "deploy",
    ):
        return 1
    app_args = ["deploy", "--env", name]
    if args.folders:
        folders = [os.path.abspath(folder) for folder in args.folders]
        for folder in folders:
            if not os.path.isdir(folder):
                ui.fail(f"No workflow folder at {folder}.")
                return 1
            if "," in folder:
                ui.fail(
                    f"The path {folder} has a comma. "
                    "Move the workflow to a folder without one to deploy it."
                )
                return 1
        app_args += ["--workflows", ",".join(folders)]
    if args.workflow_group:
        app_args += ["--workflow-group", args.workflow_group]
    if args.upload:
        app_args += ["--upload", "--from", os.getcwd()]
    if args.json:
        app_args.append("--json")
    done = _run_app(app, app_args, capture=args.json)
    if done.returncode != 0:
        ui.fail(f"The deploy to {label_of(name)} failed.")
    if not args.json:
        return done.returncode
    deployment = None
    if done.returncode == 0:
        try:
            deployment = _read_json(done, "a deployment")
        except RuntimeError as e:
            ui.fail(e)
            _print_json_result(1, name, deployment=None)
            return 1
    _print_json_result(done.returncode, name, deployment=deployment)
    return done.returncode


def _stop(app, name, args):
    if args.all:
        ui.fail(
            f"--all only works on {DEVELOPMENT}. "
            f"Name the deployments to stop on {label_of(name)}."
        )
        return 1
    if not args.deployments:
        ui.fail(
            f"Name the deployments to stop on {label_of(name)}. "
            "See their IDs with `canyonos list`."
        )
        return 1
    ids = [part for ref in args.deployments for part in ref.split(",") if part]
    done = _run_app(
        app, ["stop", "--env", name, "--id", ",".join(ids)], capture=args.json
    )
    if done.returncode != 0:
        ui.fail(f"Could not stop the deployments on {label_of(name)}.")
    if args.json:
        if done.stdout:
            sys.stderr.write(done.stdout)
        _print_json_result(
            done.returncode, name, stopped=ids if done.returncode == 0 else []
        )
    return done.returncode


def _deployment_row(deployment):
    return [
        str(deployment.get("id") or ""),
        str(deployment.get("status") or ""),
        str(deployment.get("workflowGroup") or deployment.get("subject") or ""),
        str(deployment.get("version") or ""),
        f"by {deployment['by']}" if deployment.get("by") else "",
    ]


def _list(app, name, args):
    if _refuse_local_options(
        name, (("--no-status", getattr(args, "no_status", False)),), "list deployments"
    ):
        return 1
    done = _run_app(app, ["deployments", "--env", name, "--json"], capture=True)
    if done.returncode != 0:
        ui.fail(f"Could not list the deployments on {label_of(name)}.")
        return done.returncode
    deployments = _read_json(done, "a deployment list")
    if not isinstance(deployments, list) or not all(
        isinstance(d, dict) for d in deployments
    ):
        raise RuntimeError(
            "The CanyonOS desktop app sent a deployment list the CLI cannot read."
        )
    if args.json:
        print(json.dumps({"environment": name, "deployments": deployments}, indent=2))
        return 0
    label = label_of(name)
    if not deployments:
        ui.say(f"No deployments on {label}.")
        return 0
    ui.heading(f"Deployments on {label} ({name})")
    rows = [_deployment_row(d) for d in deployments]
    widths = [max(len(row[column]) for row in rows) for column in range(4)]
    for row in rows:
        cells = [f"{cell:<{widths[i]}}" for i, cell in enumerate(row[:4])] + row[4:]
        ui.say(("* " + "  ".join(cells)).rstrip())
    return 0
