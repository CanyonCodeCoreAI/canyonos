# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The custom help screen `canyonos -h` shows."""

from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from canyonos import ui
from canyonos.theme import GREEN, WHITE

# The single source of truth for command descriptions: cli.py registers every
# subparser through this table, so a command can't be added to one and missed
# in the other.
DEPLOY = (
    "deploy",
    "Build and launch workflows as one workflow group, then open the dashboard",
)

SECTIONS = (
    (
        "Build and set up",
        (
            (
                "quickstart",
                "Guided first run, from a starter workflow to your first request",
            ),
            ("new-app", "Create a starter CanyonOS workflow with two agents"),
            ("convert", "Optional: convert an existing workflow with a coding agent"),
            ("validate", "Check the workflow against the CanyonOS contract"),
            (
                "context",
                "List, pick or delete the environment to deploy to, or pick the workflow group",
            ),
            (
                "provision",
                "Make or tear down what you deploy to: an EC2 machine, a local cluster, a ROSA cluster",
            ),
            ("upgrade", "Upgrade the canyonos CLI to the latest release"),
        ),
    ),
    (
        "Run",
        (
            (
                "config",
                "View or change the workflow group's settings, or rotate its Redis passwords",
            ),
            (
                "sync",
                "Apply workflow changes to the running workflow group; code changes restart it",
            ),
            (
                "serve",
                "Start the CanyonOS API and the dashboard if they're down, and open it signed in",
            ),
            (
                "stop",
                "Stop the workflow group and remove its containers, keeping its images",
            ),
            (
                "clean",
                "Stop and delete the workflow group, or one of its workflows with --workflow",
            ),
        ),
    ),
    (
        "Use",
        (
            (
                "query",
                "Send a prompt or a JSON body to your running workflows and show the answers",
            ),
            (
                "chat",
                "Send queries to your running workflows and answer their questions",
            ),
        ),
    ),
    (
        "Inspect",
        (
            (
                "status",
                "Check whether a workflow group is running and healthy, and where it answers",
            ),
            ("list", "List the workflow groups on this machine and the selected one"),
            ("logs", "Follow the running workflow group's logs"),
        ),
    ),
    (
        "Account",
        (
            (
                "login",
                "Sign in to the Canyon Code platform, sharing the session with the desktop app",
            ),
            (
                "logout",
                "Sign out of the Canyon Code platform on this machine and the desktop app",
            ),
            (
                "whoami",
                "Show who is signed in to the Canyon Code platform and in which org",
            ),
        ),
    ),
    (
        "Usage and feedback",
        (
            ("usage", "See or change whether the CLI shares usage with Canyon Code"),
            ("feedback", "Send a message to Canyon Code"),
        ),
    ),
)

_ALL_COMMANDS = (DEPLOY, *(command for _, commands in SECTIONS for command in commands))
DESCRIPTIONS = dict(_ALL_COMMANDS)

# Shown at the end of `canyonos <command> --help`.
EXAMPLES = {
    "deploy": (
        "canyonos deploy ./my-workflow                 # deploy it, open the dashboard",
        "canyonos deploy ./my-workflow --yes --json    # ask nothing, print JSON",
        "canyonos deploy ./my-workflow --yes --detach  # return once it has started",
    ),
    "new-app": (
        "canyonos new-app         # create a starter in this empty folder",
        "canyonos new-app --json  # print the result as JSON",
    ),
    "convert": (
        "canyonos convert                       # convert the workflow in this folder",
        "canyonos convert --yes --agent codex   # ask nothing",
        "canyonos convert --yes --install-only  # only install the skill",
    ),
    "validate": (
        "canyonos validate                       # check this workflow",
        "canyonos validate ./my-workflow --json  # check another folder, print JSON",
    ),
    "context": (
        "canyonos context                          # list the environments",
        "canyonos context --set-group my-workflow  # pick the workflow group to act on",
        "canyonos context --json                   # list them as JSON",
    ),
    "provision": (
        "canyonos provision                           # pick what to make or tear down",
        "canyonos provision local                     # make a local Kubernetes cluster",
        "canyonos provision aws --yes --json          # launch a billed EC2 machine, no menus",
        "canyonos provision teardown local --dry-run  # show what teardown removes",
    ),
    "config": (
        "canyonos config                        # view or change it in a menu",
        "canyonos config set KEY VALUE          # set one value",
        "canyonos config rotate-redis-password  # give each Redis user a new password",
    ),
    "sync": (
        "canyonos sync ./my-workflow         # apply this workflow's changes",
        "canyonos sync ./my-workflow --json  # print the result as JSON",
    ),
    "serve": (
        "canyonos serve            # open the dashboard, starting it if it's down",
        "canyonos serve --restart  # also restart the CanyonOS API",
        "canyonos serve --json     # print the sign-in link as JSON",
    ),
    "stop": (
        "canyonos stop                        # stop this folder's workflow group",
        "canyonos stop my-workflow --dry-run  # show what it would remove",
        "canyonos stop my-workflow --json     # stop it by name, print JSON",
    ),
    "clean": (
        "canyonos clean                         # clean this folder's workflow group",
        "canyonos clean --workflow my-workflow  # clean one workflow, keep the others",
        "canyonos clean my-group --dry-run      # show what it would remove",
        "canyonos clean my-group --json         # clean it by name, print JSON",
    ),
    "query": (
        "canyonos query                            # send each workflow its test query",
        'canyonos query "What can you do?"         # send your own prompt',
        "canyonos query --body '{\"days\": 3}'       # send a JSON body as it is",
        'canyonos query "What can you do?" --json  # print the answers as JSON',
    ),
    "status": (
        "canyonos status              # show this folder's workflow group",
        "canyonos status my-workflow  # show one by name, from any folder",
        "canyonos status --json       # print it as JSON",
    ),
    "list": (
        "canyonos list         # list every workflow group",
        "canyonos list --json  # print them as JSON",
    ),
    "logs": (
        "canyonos logs                        # stream logs until Ctrl-C",
        "canyonos logs my-workflow.MyAgent    # print one agent's logs",
        "canyonos logs --no-follow --tail 50  # print the last 50 lines and exit",
    ),
    "login": (
        "canyonos login           # sign in with your browser",
        "canyonos login --device  # sign in with a code, without a browser",
    ),
    "whoami": (
        "canyonos whoami         # show who is signed in",
        "canyonos whoami --json  # print it as JSON",
    ),
    "usage": (
        "canyonos usage      # see your choice and change it",
        "canyonos usage off  # stop sharing usage, ask nothing",
    ),
    "feedback": ('canyonos feedback "The logs stop early"  # send a message',),
}


_NAME_WIDTH = max(len(name) for name, _ in _ALL_COMMANDS)
_DESCRIPTION_WIDTH = max(len(description) for _, description in _ALL_COMMANDS)


def _command_table(commands, border_style="dim"):
    table = Table(show_header=False, border_style=border_style, padding=(0, 2))
    table.add_column(style=f"bold {GREEN}", width=_NAME_WIDTH)
    table.add_column(style=WHITE, width=_DESCRIPTION_WIDTH)
    for name, description in commands:
        table.add_row(name, description)
    return table


def print_custom_help():
    title = Text("CanyonOS CLI", style=f"bold {GREEN}")
    subtitle = Text(
        "\nBuild, deploy, and manage agentic workflows with ease", style="dim"
    )
    ui.panel(Panel(title + subtitle, border_style=GREEN, padding=(1, 2)))

    ui.console.print(f"\n[bold {GREEN}]Start here[/]")
    ui.console.print(_command_table([DEPLOY], border_style=GREEN))
    ui.console.print(f"\n[bold {GREEN}]Quick Start:[/]")
    ui.console.print(
        "  Converting an existing workflow? Run canyonos convert in its folder "
        "first (opens coding agent)."
    )
    ui.console.print(
        f"  [{GREEN}]canyonos quickstart[/] "
        "(pick a sample workflow, deploy it and send its first request)"
    )

    for title, commands in SECTIONS:
        ui.console.print(f"\n[bold {GREEN}]{title}[/]")
        ui.console.print(_command_table(commands))

    ui.console.print(
        f"\n[dim]For command-specific help: [{GREEN}]canyonos <command> --help[/][/dim]\n"
    )
