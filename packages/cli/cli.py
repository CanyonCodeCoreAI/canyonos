# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
Parse the `canyonos` command line and run the command it names.
"""

import argparse
import contextlib
import importlib.metadata
import json
import os
import signal
import sys

from canyonos import context, env, environments, records, targets, ui, workflow_group
from canyonos.chat import run_chat
from canyonos.clean import run_clean_workflow
from canyonos.config import run_config
from canyonos.context import run_list, run_select_context
from canyonos.convert import (
    AGENTS as CONVERT_AGENTS,
    DEFAULT_AGENT,
    DEFAULT_SCOPE,
    SCOPES as CONVERT_SCOPES,
    run_convert,
)
from canyonos.crash import report_crash
from canyonos.deploy import preview_deploy, run_deploy
from canyonos.errors import CommandError
from canyonos.feedback import run_feedback
from canyonos.forwards import FORWARD_ARGUMENT, run_forward
from canyonos.api import NoDeployError
from canyonos.login import DEFAULT_CLIENT_ID, DEFAULT_ISSUER, run_login
from canyonos.logout import run_logout
from canyonos.platform import DEFAULT_PLATFORM_URL
from canyonos.whoami import run_whoami
from canyonos.logs import run_logs
from canyonos.new_app import run_new_app
from canyonos.os_support import prepare_console
from canyonos.quickstart import run_quickstart
from canyonos.provision import run_provision
from canyonos.serve import run_serve, run_serve_at_boot
from canyonos.status import _report_status, run_status
from canyonos.sync import run_sync_and_reload
from canyonos.query import DEFAULT_QUERY, REQUEST_TIMEOUT, run_query
from canyonos.upgrade import notify_if_outdated, run_upgrade
from canyonos.usage.command import run_usage
from canyonos.usage.delivery import (
    DELIVERY_ARGUMENT,
    deliver_pending_events,
    start_delivery,
)
from canyonos.usage.outbox import recording_usage
from canyonos.usage.settings import settings_stamp
from canyonos.validate import run_validate
from utils.help_screen import DESCRIPTIONS, EXAMPLES, print_custom_help


def _parse_bool(value):
    if value.lower() in ("true", "1", "yes"):
        return True
    if value.lower() in ("false", "0", "no"):
        return False
    raise argparse.ArgumentTypeError(f"expected true/false, got: {value!r}")


def run_serve_command(args):
    """`canyonos serve`, or with --at-boot the boot command, which serves no folder."""
    if args.at_boot:
        sys.exit(run_serve_at_boot())
    run_serve(args.restart)
    sys.exit(0)


def add_api_key_options(command):
    """Give `command` --api-key and --no-api-key, which set, replace or remove the API
    key of the workflow group it deploys."""
    options = command.add_mutually_exclusive_group()
    options.add_argument(
        "--api-key",
        metavar="KEY",
        help="Set this workflow group's API key, any string you choose, replacing the "
        "one its record keeps (~/.canyonos/workflows/<workflow group>/api_key): its "
        "endpoint and its routes on the CanyonOS API then need `Authorization: Bearer <key>`. "
        "Other workflow groups keep their own keys, and later deploys of this one "
        "reuse it. Default: the recorded key, else none, and anyone who reaches them "
        "is answered",
    )
    options.add_argument(
        "--no-api-key",
        action="store_true",
        help="Remove this workflow group's API key: its endpoint checks no key",
    )
    return command


def _typed_command():
    """The command as typed, such as `canyonos deploy`; `canyonos` when it is none."""
    command = " ".join(word for word in sys.argv[1:2] if word in DESCRIPTIONS)
    return f"canyonos {command}".strip()


class _CommandParser(argparse.ArgumentParser):
    """Says where to look after a mistyped command or flag, and with --json reports it in
    the JSON object every failure prints."""

    def __init__(self, *args, **kwargs):
        # A shortened flag must not run: `stop --al` would stop everything.
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message):
        """Report `message` and exit 2, as argparse does."""
        message = f"{message}. See `{_typed_command()} --help`."
        if "--json" not in sys.argv:
            super().error(message)
        ui.fail(message)
        _print_json_result(2, "invalid_input")
        sys.exit(2)


class _RootParser(_CommandParser):
    """Routes the top-level -h/--help through the custom help screen."""

    def print_help(self, file=None):
        """Show the CanyonOS help screen in the terminal for `canyonos -h`."""
        print_custom_help()


def main():
    """Run the `canyonos` command you typed; a reported command then starts the CLI
    again in the background to send waiting usage events."""
    if sys.argv[1:] == [DELIVERY_ARGUMENT]:
        deliver_pending_events()
        return
    if sys.argv[1:2] == [FORWARD_ARGUMENT]:
        run_forward(sys.argv[2])
        return
    settings_at_start = settings_stamp()
    prepare_console()
    # A coding agent stops a command with SIGTERM: treat it as Ctrl+C so cleanup runs.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        _run_command(settings_at_start)
    except KeyboardInterrupt:
        ui.say("Cancelled.")
        sys.exit(130)
    except BrokenPipeError:
        ui.drop_output()
        sys.exit(1)
    except Exception as e:  # noqa: BLE001
        report_crash(_typed_command(), e)
        try:
            if "--json" in sys.argv:
                _print_json_result(1, "unexpected_error")
            sys.stdout.flush()
        except OSError:
            ui.drop_output()
            if ui.console.quiet:
                ui.write("\n".join(ui.failures) + "\n", stderr=True)
        sys.exit(1)


def _usage_command(args):
    """The name this run has for usage reporting. `clean --all`, which deletes the usage
    settings with the rest of `~/.canyonos`, gets one that is never reported."""
    return "clean --all" if args.command == "clean" and args.all else args.command


def _uses_the_selected_workflow_group(args):
    if args.command in ("stop", "clean"):
        return not args.all and not args.workflow_groups
    return args.command in (
        "status",
        "logs",
        "query",
        "sync",
        "config",
        "chat",
        "serve",
    )


def _enter_workflow_group(args):
    """Act on the workflow group a command that names none acts on: its folder's, else
    the one `canyonos context --set-group` picked. `stop` and `clean` name it; others
    run from its record, their paths made absolute first."""
    cleans_workflow = args.command == "clean" and args.workflow is not None
    if cleans_workflow:
        if args.all or len(args.workflow_groups) > 1:
            raise CommandError(
                "--workflow cleans one workflow of one workflow group", "invalid_input"
            )
        if os.path.isdir(args.workflow):
            args.workflow = os.path.abspath(args.workflow)
        if args.workflow_groups:
            records.enter(records.resolve(args.workflow_groups[0]))
            return
    if args.command == "status" and args.workflow_group:
        records.enter(records.resolve(args.workflow_group))
        return
    if not _uses_the_selected_workflow_group(args):
        return
    if getattr(args, "folders", None):
        args.folders = [os.path.abspath(folder) for folder in args.folders]
    here = records.matching_cwd()
    selected = context.selected_workflow_group() if len(here) != 1 else None
    if args.command in ("stop", "clean") and not cleans_workflow:
        picked = records.pick(here, selected.name if selected else None)
        if picked in here:
            # From its record, so its own `target` picks this machine or the cluster.
            records.enter(picked)
            args.workflow_groups, args.from_folder = [picked], True
        elif picked is not None:
            ui.note(f"Acting on {picked}, the selected workflow group")
            args.workflow_groups = [picked]
        return
    entered = records.enter_for_command(selected.name if selected else None)
    if entered is not None and entered not in here:
        ui.note(f"Acting on {entered}, the selected workflow group")


def _print_json_result(code, failure):
    """Print the `--json` object of a command that exits with `code`: whether it
    succeeded, else `failure` as its `code`, every error it showed and what it put in
    `ui.json_result`."""
    ok = code == 0
    ui.write(
        json.dumps(
            {
                "ok": ok,
                "code": None if ok else (failure or "failed"),
                "errors": ui.failures,
                **ui.json_result,
            },
            indent=2,
            default=str,  # YAML reads dates, which JSON has no type for.
        )
        + "\n"
    )


def _run_command(settings_at_start):
    parser = _RootParser(prog="canyonos")
    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=f"canyonos {importlib.metadata.version('canyonos') if env.is_production else env.environment}",
    )
    # Subcommands keep stock argparse help, so `canyonos <cmd> -h` describes them.
    subparsers = parser.add_subparsers(dest="command", parser_class=_CommandParser)

    def add(name, run=None, parents=()):
        # A KeyError here means the command has no entry on the help screen.
        command = subparsers.add_parser(
            name,
            help=DESCRIPTIONS[name],
            description=DESCRIPTIONS[name],
            epilog="\n  ".join(("Examples:", *EXAMPLES[name]))
            if name in EXAMPLES
            else None,
            formatter_class=argparse.RawDescriptionHelpFormatter,
            parents=list(parents),
        )
        command.set_defaults(func=run)
        return command

    add("quickstart", lambda args: sys.exit(0 if run_quickstart() else 1))
    new_app = add("new-app", lambda args: sys.exit(0 if run_new_app() else 1))
    provision = add("provision", lambda args: sys.exit(0 if run_provision(args) else 1))
    provisioned = provision.add_subparsers(dest="what", metavar="aws|local|teardown")
    provision_aws = provisioned.add_parser(
        "aws", help="Launch an EC2 machine to deploy from"
    )
    provision_local = provisioned.add_parser(
        "local",
        help="Make a Kubernetes cluster on this machine with CanyonOS on it, or bring "
        "the one there to this release",
    )
    teardown = provisioned.add_parser("teardown", help="Remove one you provisioned")
    torn_down = teardown.add_subparsers(dest="torn_down", metavar="aws|local")
    teardown_aws = torn_down.add_parser("aws", help="Remove an EC2 machine")
    teardown_local = torn_down.add_parser("local", help="Delete the local cluster")
    region = ("--region", "The AWS region (--yes: your AWS settings' region)")
    for flag, help_text in (
        region,
        ("--vpc", "The VPC's ID (--yes: the region's default VPC)"),
        (
            "--subnet",
            "The subnet's ID (--yes: the VPC's first subnet that reaches the internet)",
        ),
        (
            "--security-group",
            "A security group's ID, or `new` (--yes: new; reachable from your IP)",
        ),
        ("--machine-type", "The machine type (--yes: t3.large)"),
        ("--key-pair", "A key pair's name, or `new` (--yes: new, saved under ~/.ssh)"),
        (
            "--role",
            "An instance profile, `new` for canyonos-controller, or `none` (--yes: new)",
        ),
    ):
        provision_aws.add_argument(flag, metavar="VALUE", help=help_text)
    for flag, help_text in (
        region,
        ("--machine", "The machine's ID (--yes: the only one there is)"),
    ):
        teardown_aws.add_argument(flag, metavar="VALUE", help=help_text)
    provision_aws.add_argument(
        "--remove-key-pair",
        action="store_true",
        help="If it fails, also remove the key pair it made (default: keep it)",
    )
    teardown_aws.add_argument(
        "--remove-key-pair",
        action="store_true",
        help="Also remove the key pair made for the machine, and its private key under "
        "~/.ssh (default: keep it)",
    )
    provision_local.add_argument(
        "--workers",
        type=int,
        help="Worker nodes of a new cluster (default 1)",
    )
    provision_local.add_argument(
        "--k3d",
        action="store_true",
        help="Make the cluster with k3d instead of kind (teardown deletes either)",
    )
    teardown_local.add_argument(
        "--all",
        action="store_true",
        help="Also remove the local registry and the images in it",
    )
    provision.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Ask nothing: what no flag answers takes its default, and nothing is "
        "confirmed. Uses your default AWS credentials",
    )
    provision_parts = (
        *(provision_aws, provision_local, teardown),
        *(teardown_aws, teardown_local),
    )
    for part in provision_parts:
        # Without defaults, so each keeps a flag given before it.
        part.add_argument(
            "-y",
            "--yes",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Ask nothing, and confirm nothing",
        )
        part.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Print a single JSON object and nothing else; implies --yes",
        )
        part.add_argument(
            "--dry-run",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Show what a teardown would remove, without doing it",
        )

    def deploy_to_target(args):
        """Deploy to the target; with --json, add what `status --json` then prints."""
        if args.upload:
            raise CommandError(
                "--upload only works with an environment. Pass --env <name>, or select "
                "one with `canyonos context --set-env <name>`.",
                "invalid_input",
            )
        # Before entering the record, where relative folders no longer resolve.
        add = set(map(os.path.abspath, args.folders)) if args.add else ()
        if args.dry_run:
            return preview_deploy(
                args.folders,
                args.workflow_group,
                add,
                args.target,
                args.api_key,
                args.no_api_key,
            )
        folders, replaced = records.enter_for_deploy(
            args.folders, args.workflow_group, add=args.add
        )
        if args.target:
            workflow_group.set_target(args.target)
        deployed = run_deploy(
            folders,
            serve=args.serve is not False,
            verbose=args.verbose,
            yes=args.yes or args.json,
            detach=args.detach,
            api_key=args.api_key,
            no_api_key=args.no_api_key,
            add=add,
            replaced=replaced,
        )
        if deployed is not None and args.json:
            ui.json_result["status"] = _report_status()
        return deployed is not None

    deploy = add(
        "deploy",
        lambda args: sys.exit(0 if deploy_to_target(args) else 1),
    )
    deploy.add_argument(
        "--workflow-group",
        metavar="NAME",
        help="The workflow group's name: a recorded one, by name or ID, deploys its "
        "workflows, with the folders given added to them (a folder it already has "
        "replaces that workflow); a new one is made with the folders given (default: the one that has exactly these folders, else "
        "a new one named after them)",
    )
    deploy.add_argument(
        "folders",
        nargs="*",
        metavar="folder",
        help="A workflow's folder, with its config/workflow_config.yaml; a workflow_group.yaml "
        "in the folder this runs from starts a new workflow group",
    )
    deploy.add_argument(
        "--add",
        action="store_true",
        help="Add each folder given as a new workflow, even when the workflow group "
        "already has one from it",
    )
    deploy.add_argument(
        "--serve",
        type=_parse_bool,
        metavar="true|false",
        help="On Docker or Kubernetes, open the dashboard (canyonos serve) once the workflow is up (default: true)",
    )
    deploy.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Stream the container's full build and deploy logs instead of a progress summary",
    )
    add_api_key_options(deploy)
    deploy.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Deploy the resources the config sets, without the resource picker",
    )
    deploy.add_argument(
        "--target",
        choices=targets.TARGETS,
        help="Deploy to this machine without Docker (venv) or with it (docker), or to the "
        "Kubernetes cluster kubectl points at, and keep it as the workflow group's target "
        "(default: the one its workflow_group.yaml sets, else venv, or docker with an EC2 "
        "provider). Kubernetes without a `kubernetes:` "
        "block gets the local cluster's (canyonos provision local)",
    )
    deploy.add_argument(
        "--upload",
        action="store_true",
        help="With an environment: upload the workflows from this folder instead of "
        "deploying them from the desktop app's copy",
    )
    deploy.add_argument(
        "--detach",
        action="store_true",
        help="Return once the deploy has started, without waiting for the workflow "
        "or starting the dashboard",
    )

    def printing_json(run, quiet=True):
        """`run`, or with --json, `run` with its output hidden and then one JSON object:
        whether it succeeded, why not as a `code`, every error it showed and what it put
        in `ui.json_result`. What `run` raises is reported by `_run_command`. Without
        `quiet`, its output goes to stderr instead."""

        def run_maybe_json(args):
            if not args.json:
                return run(args)
            ui.set_quiet(quiet)
            if getattr(args, "dry_run", False):
                ui.json_result.update(dry_run=True, would_remove=[])
            code = 0
            try:
                # Log lines a command prints go to stderr, so stdout holds only the JSON.
                with contextlib.redirect_stdout(sys.stderr):
                    run(args)
            except SystemExit as e:
                code = e.code
            _print_json_result(
                code,
                NoDeployError.error_code if code == NoDeployError.exit_code else None,
            )
            sys.exit(code)

        return run_maybe_json

    def stop_or_clean(command):
        """Run `canyonos stop` or `clean` as `command(args, from_folder)` and exit 0 once
        it returns True, else 1."""

        def run(args):
            if args.all and args.workflow_groups:
                raise CommandError(
                    "Name workflow groups or pass --all, not both", "invalid_input"
                )
            return command(args, getattr(args, "from_folder", False))

        return lambda args: sys.exit(0 if run(args) else 1)

    clean = add(
        "clean",
        stop_or_clean(
            lambda args, from_folder: (
                targets.clean(
                    args.all, args.workflow_groups, from_folder, args.yes, args.dry_run
                )
                if args.workflow is None
                else run_clean_workflow(args.workflow, args.dry_run)
            )
        ),
    )
    clean.add_argument(
        "workflow_groups",
        nargs="*",
        metavar="WORKFLOW_GROUP",
        help="The name, folder name or ID (or its start) of a workflow group to clean. "
        "Without one, cleans the only workflow group or this folder's, or asks "
        "which",
    )
    clean.add_argument(
        "--workflow",
        metavar="WORKFLOW",
        help="Clean only this workflow and keep the workflow group's others running: "
        "its name, its ID or the start of it, or its folder, which asks which when it "
        "has several",
    )
    clean.add_argument(
        "--all",
        action="store_true",
        help="Remove everything CanyonOS put on this machine before uninstalling the "
        "CLI: every workflow group, the CanyonOS API, its database and the dashboard, "
        "CanyonOS's images and "
        "~/.canyonos",
    )
    clean.add_argument(
        "-y", "--yes", action="store_true", help="Don't ask before --all"
    )
    stop = add(
        "stop",
        stop_or_clean(
            lambda args, from_folder: targets.stop(
                args.all, args.workflow_groups, from_folder, args.dry_run
            )
        ),
    )
    stop.add_argument(
        "workflow_groups",
        nargs="*",
        metavar="WORKFLOW_GROUP",
        help="The name, folder name or ID (or its start) of a workflow group to stop. "
        "Without one, stops the only workflow group, or asks which",
    )
    stop.add_argument(
        "--all",
        action="store_true",
        help="Stop every CanyonOS workflow group on this machine and the CanyonOS API, "
        "from any folder, including workflow groups whose folder is gone",
    )
    sync = add(
        "sync",
        lambda args: sys.exit(
            0 if run_sync_and_reload(args.folders, args.dry_run) else 1
        ),
    )
    sync.add_argument(
        "folders",
        nargs="+",
        metavar="folder",
        help="A workflow folder of the running workflow group to copy in again",
    )
    login = add(
        "login",
        lambda args: sys.exit(
            0
            if run_login(args.issuer, args.client_id, args.platform_url, args.device)
            else 1
        ),
    )
    login.add_argument(
        "--platform-url",
        metavar="URL",
        help="The CanyonOS platform whose sign-in to use "
        f"(default: {DEFAULT_PLATFORM_URL})",
    )
    login.add_argument(
        "--issuer",
        metavar="URL",
        help="The sign-in server's OpenID Connect issuer, instead of the platform's "
        f"(e.g. {DEFAULT_ISSUER})",
    )
    login.add_argument(
        "--client-id",
        metavar="ID",
        help="The sign-in client, instead of the platform's "
        f"(default: {DEFAULT_CLIENT_ID})",
    )
    login.add_argument(
        "--device",
        action="store_true",
        help="Sign in with a code on another device, for a machine without a browser",
    )
    logout = add("logout", lambda args: sys.exit(0 if run_logout() else 1))
    whoami = add(
        "whoami", lambda args: sys.exit(0 if run_whoami(args.platform_url) else 1)
    )
    whoami.add_argument(
        "--platform-url",
        metavar="URL",
        help="The CanyonOS platform to ask (default: the one you logged in to)",
    )

    logs = add(
        "logs",
        lambda args: sys.exit(
            0
            if run_logs(
                follow=args.follow and not args.json,
                tail=args.tail,
                agent=args.agent,
            )
            else 1
        ),
    )
    logs.add_argument(
        "agent",
        nargs="?",
        help="An agent, or one replica such as portfolio.IntentAgent-1a2b3c4d, whose logs "
        "to print instead of the Global Controller's",
    )
    logs.add_argument(
        "--no-follow",
        dest="follow",
        action="store_false",
        help="Print the logs and exit instead of streaming them until Ctrl-C",
    )
    logs.add_argument(
        "--tail",
        default="200",
        metavar="N",
        help="Show only the last N lines, or `all` (default: 200)",
    )
    config = add("config", lambda args: sys.exit(0 if run_config(args) else 1))
    config_actions = config.add_subparsers(
        dest="action", metavar="get|set|unset|rotate-redis-password"
    )
    config_key = (
        "A dotted path; a number picks a list item: otel.destinations.0.endpoint"
    )
    config_get = config_actions.add_parser(
        "get", help="Print one value, or the whole config"
    )
    config_get.add_argument("key", nargs="?", metavar="KEY", help=config_key)
    config_set = config_actions.add_parser("set", help="Set one value and save")
    config_set.add_argument("key", metavar="KEY", help=config_key)
    config_set.add_argument(
        "value",
        metavar="VALUE",
        help="Read as YAML: true, 3 and [a, b] get their types",
    )
    config_unset = config_actions.add_parser("unset", help="Remove one value and save")
    config_unset.add_argument("key", metavar="KEY", help=config_key)
    config_rotate = config_actions.add_parser(
        "rotate-redis-password",
        help="Give each user of the running workflow group's Redis a new password, "
        "without restarting it",
    )
    for action in (config_get, config_set, config_unset, config_rotate):
        # Without a default, so it keeps a --json given before the action.
        action.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Print a single JSON object and nothing else",
        )
    usage = add("usage", lambda args: run_usage(args.choice))
    usage.add_argument(
        "choice",
        nargs="?",
        choices=("on", "off"),
        metavar="on|off",
        help="Turn usage reporting on or off without being asked (default: show and ask)",
    )
    feedback = add("feedback", lambda args: run_feedback(args.message, yes=args.yes))
    feedback.add_argument("message", help="What to tell Canyon Code, in quotes")
    feedback.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Send without asking when there is no installation id; it still sends none",
    )

    # With none of its options, convert is the two-menu interactive command.
    convert = add(
        "convert",
        lambda args: sys.exit(
            0
            if run_convert(
                agent=args.agent,
                scope=args.scope,
                yes=args.yes,
                install_only=args.install_only,
            )
            else 1
        ),
    )
    convert.add_argument(
        "--agent",
        choices=sorted(CONVERT_AGENTS),
        help="Coding agent that converts the workflow, instead of asking (default: ask)",
    )
    convert.add_argument(
        "--scope",
        choices=CONVERT_SCOPES,
        help="Where to install the CanyonOS skill, instead of asking (default: ask)",
    )
    convert.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help=(
            f"Never ask: take --agent {DEFAULT_AGENT} and --scope {DEFAULT_SCOPE} "
            "for whichever of them was not given, and run the agent unattended"
        ),
    )
    convert.add_argument(
        "--install-only",
        action="store_true",
        help="Install the CanyonOS skill and exit, without launching the coding agent",
    )
    serve = add("serve", run_serve_command)
    serve.add_argument(
        "--restart",
        action="store_true",
        help="On Docker, start the CanyonOS API in a new container even when it runs",
    )
    # What a provisioned machine runs at each boot.
    serve.add_argument("--at-boot", action="store_true", help=argparse.SUPPRESS)
    upgrade = add("upgrade", lambda args: sys.exit(run_upgrade()))
    listing = add(
        "list",
        lambda args: sys.exit(0 if run_list(args.json, not args.no_status) else 1),
    )
    listing.add_argument(
        "--no-status",
        action="store_true",
        help="Don't ask the CanyonOS API whether each deploy runs (on Kubernetes, a "
        "port-forward each): a deployed one is listed as `unchecked`",
    )
    status = add(
        "status",
        lambda args: sys.exit(run_status()),
    )
    status.add_argument(
        "workflow_group",
        nargs="?",
        metavar="WORKFLOW_GROUP",
        help="The name, folder name or ID (or its start) of a workflow group (default: "
        "this folder's, else the selected one)",
    )
    for command in (deploy, stop, status, listing):
        command.add_argument(
            "--env",
            dest="environment",
            metavar="NAME",
            help="The environment to act on, as `canyonos context` lists it, instead "
            "of the selected one (default: CANYONOS_ENVIRONMENT, else the selected "
            "environment, else local, this machine)",
        )

    def run_context(args):
        """List the environments, or pick one (--set-env), delete one (--delete), pick the
        workflow group (--set-group) or forget it (--clear)."""
        if args.dry_run and args.delete is None:
            raise CommandError("--dry-run only works with --delete.", "invalid_input")
        if args.delete is not None:
            if args.set_env is not None or args.set_group is not None or args.clear:
                raise CommandError(
                    "--delete can't be combined with --set-env, --set-group or --clear.",
                    "invalid_input",
                )
            return environments.run_delete_environment(
                args.delete, yes=args.yes, dry_run=args.dry_run
            )
        if args.set_env is None and args.set_group is None and not args.clear:
            return environments.run_contexts()
        if args.set_env is not None and not environments.run_select_environment(
            args.set_env
        ):
            return False
        if args.set_group is not None or args.clear:
            return run_select_context(args.set_group, clear=args.clear)
        return True

    context_command = add(
        "context", lambda args: sys.exit(0 if run_context(args) else 1)
    )
    context_command.add_argument(
        "--set-env",
        metavar="NAME",
        help="Pick the environment deploy, list, status and stop act on. "
        "`local` is Development, this machine",
    )
    context_command.add_argument(
        "--delete",
        metavar="NAME",
        help="Delete the environment from the CanyonOS desktop app. It must have "
        "no deployments running",
    )
    context_command.add_argument(
        "--yes",
        action="store_true",
        help="Delete without asking",
    )
    context_command.add_argument(
        "--set-group",
        metavar="WORKFLOW_GROUP",
        help="Pick the workflow group to act on from folders that are no workflow "
        "group's: its name, folder name or ID (or its start), as `canyonos list` "
        "shows it",
    )
    context_command.add_argument(
        "--clear",
        action="store_true",
        help="Forget the selected workflow group, keeping the selected environment",
    )
    add("chat", lambda args: sys.exit(run_chat()))
    for command in (
        *(deploy, clean, stop, sync, logs, provision, status, listing),
        *(new_app, logout, whoami, serve),
        *(context_command, config),
        *(login, upgrade, convert, usage, feedback),
    ):
        command.add_argument(
            "--json",
            action="store_true",
            help="Print a single JSON object, whether it succeeded, its errors and "
            "its result, and nothing else",
        )
        # login shows the link or code to sign in with, so it can't be hidden.
        command.set_defaults(
            func=printing_json(command.get_default("func"), quiet=command is not login)
        )
    for command in (
        *(stop, clean, provision, context_command),
        *(deploy, sync),
    ):
        command.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what this would change or remove, without doing it",
        )

    query = add(
        "query",
        lambda args: sys.exit(
            run_query(
                args.prompt,
                body=args.body,
                route=args.route,
                as_json=args.json,
                timeout=args.timeout,
            )
        ),
    )
    sent = query.add_mutually_exclusive_group()
    sent.add_argument(
        "prompt",
        nargs="?",
        help="Prompt sent to every workflow (default: each workflow's "
        f"config/test_query.txt, else {DEFAULT_QUERY!r})",
    )
    sent.add_argument(
        "--body",
        metavar="JSON",
        help="Send this JSON object as it is instead of a prompt, for a method that "
        """takes several arguments, such as '{"city": "Paris", "days": 3}'""",
    )
    query.add_argument(
        "--route",
        metavar="WORKFLOW/AGENT/METHOD",
        help="Query only this route: its URL, <workflow>/<agent>/<method>, "
        "<agent>/<method> or <method> (default: every route; --body needs it when "
        "there are several)",
    )
    query.add_argument(
        "--json",
        action="store_true",
        help="Print a single JSON result object and nothing else (for CI)",
    )
    query.add_argument(
        "--timeout",
        type=int,
        default=REQUEST_TIMEOUT,
        metavar="SECONDS",
        help=(
            "Seconds to wait for the workflow to finish; the wait restarts after each "
            f"answer (default: {REQUEST_TIMEOUT})."
        ),
    )

    validate = add(
        "validate",
        lambda args: sys.exit(
            run_validate(args.root, as_json=args.json, packages=args.packages)
        ),
    )
    validate.add_argument(
        "root",
        nargs="?",
        help="The folder to check (default: the workflow root)",
    )
    validate.add_argument(
        "--packages",
        action="store_true",
        help=(
            "Also check with uv that each agent's packages install on Linux from "
            "ready-built wheels, for its Python; needs the network, builds and "
            "installs nothing"
        ),
    )
    validate.add_argument(
        "--json",
        action="store_true",
        help="Print a single JSON result object and nothing else (for CI)",
    )

    args = parser.parse_args()
    if not getattr(args, "command", None):
        parser.print_help()
        return

    try:
        if env.configuration_error is not None:
            raise CommandError(env.configuration_error, "invalid_input")
        # `upgrade` is the notice's own advice, so repeating it there says nothing.
        if args.command != "upgrade":
            notify_if_outdated()
        environment = environments.environment_for(args)
        if environment is None:
            _enter_workflow_group(args)
        with recording_usage(_usage_command(args)):
            if environment is None:
                args.func(args)
            else:
                sys.exit(environments.run_on_environment(environment, args))
    except RuntimeError as e:
        ui.fail(e)
        code, failure = (
            (e.exit_code, e.error_code) if isinstance(e, CommandError) else (1, None)
        )
        if getattr(args, "json", False):
            _print_json_result(code, failure)
        sys.exit(code)
    finally:
        start_delivery(_usage_command(args), settings_at_start)


if __name__ == "__main__":
    main()
