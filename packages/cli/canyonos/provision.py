# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
Logic for `canyonos provision`: make or tear down a machine or cluster to deploy with.
Each kind has a provisioner module whose `provision(answers)` and `teardown(answers)`
return True once done, False if stopped. The prompts they all share are here too.
"""

from dataclasses import dataclass
from types import ModuleType
from typing import Callable

from canyonos import ui
from canyonos.errors import CommandError
from canyonos.usage.consent import is_interactive
from utils.tui import input_line, select_menu

PROVISION = "provision"
TEAR_DOWN = "teardown"
# Tags on everything provisioned; teardown removes only what its run's ID tags.
CREATED_BY = "canyonos provision"
PROVISION_ID_TAG = "canyonos-provision"


class Cancelled(Exception):
    """You backed out of a menu or prompt."""


def numbered(entries):
    """Turn (value, title, detail) entries into menu options labelled `1. title`, with
    the detail, if any, on the line under it."""
    return [
        (value, f"{n}. {title}" + (f"\n   {detail}" if detail else ""))
        for n, (value, title, detail) in enumerate(entries, 1)
    ]


def pick(entries, title):
    """The value of the (value, title, detail) entry you choose. Raises Cancelled when
    you back out."""
    choice = select_menu(numbered(entries), title)
    if choice is None:
        raise Cancelled
    return choice


def ask(prompt):
    """A line you type, asked again while it is empty. Raises Cancelled when you back
    out."""
    while True:
        value = input_line(prompt, hint="enter next · esc back")
        if value is None:
            raise Cancelled
        if value:
            return value


@dataclass(frozen=True)
class Provisioner:
    title: str
    provision_detail: str
    teardown_detail: str
    load: Callable[[], ModuleType]
    # What `canyonos provision <name>` calls it; without one, only the menus reach it.
    name: str | None = None
    asks_questions: bool = True


# Imported by name, not by a string, so the release build (Nuitka) bundles them.
def _aws_provision():
    from canyonos import aws_provision

    return aws_provision


def _rosa_provision():
    from canyonos import rosa_provision

    return rosa_provision


def _local_cluster():
    from canyonos import kubernetes_local

    return kubernetes_local


PROVISIONERS = (
    Provisioner(
        "AWS EC2 machine",
        "Launch an EC2 machine to deploy from. Agents then run on EC2 too.",
        "Remove a machine you provisioned, with the security group and key pair made "
        "for it.",
        _aws_provision,
        name="aws",
    ),
    Provisioner(
        "Red Hat OpenShift on AWS (ROSA) cluster",
        "Make a ROSA cluster with CanyonOS on it, in a VPC of its own, and point "
        "kubectl at it.",
        "Delete a ROSA cluster you provisioned from this machine, with its workflows, "
        "VPC and IAM roles.",
        _rosa_provision,
    ),
    Provisioner(
        "Local Kubernetes cluster",
        "Make a cluster on this machine with kind, with CanyonOS on it.",
        "Delete the local cluster and every workflow group on it.",
        _local_cluster,
        name="local",
        asks_questions=False,
    ),
)


def _choose_action():
    return pick(
        [
            (PROVISION, "Provision", "Make a machine or cluster to deploy with."),
            (
                TEAR_DOWN,
                "Tear down",
                "Remove one you provisioned, with what was made for it.",
            ),
        ],
        "What do you want to do?",
    )


def _choose_provisioner(action):
    making = action == PROVISION
    return pick(
        [
            (p, p.title, p.provision_detail if making else p.teardown_detail)
            for p in PROVISIONERS
        ],
        "What should be provisioned?" if making else "What should be torn down?",
    )


@dataclass(frozen=True)
class Answers:
    """Answers given as flags, so their questions aren't asked. With `yes`, every other
    question takes its default and nothing is confirmed, for runs without a terminal
    such as the desktop app's."""

    region: str | None = None
    vpc: str | None = None
    subnet: str | None = None
    # A security group's ID, or "new".
    security_group: str | None = None
    machine_type: str | None = None
    # A key pair's name, or "new".
    key_pair: str | None = None
    # An instance profile's name, "new" for the canyonos-controller role, or "none".
    role: str | None = None
    # Teardown: the Global Controller machine to remove.
    machine: str | None = None
    # Teardown, and a run that stops partway: remove the key pairs made for the machine.
    remove_key_pair: bool = False
    # The local cluster: its worker nodes, and whether k3d makes it instead of kind.
    workers: int | None = None
    k3d: bool = False
    # Teardown: remove the local registry too.
    all: bool = False
    yes: bool = False
    # Teardown: only report what would be removed.
    dry_run: bool = False

    @classmethod
    def from_args(cls, args):
        return cls(
            **{
                name: getattr(args, name, None)
                for name in (
                    "region",
                    "vpc",
                    "subnet",
                    "security_group",
                    "machine_type",
                    "key_pair",
                    "role",
                    "machine",
                    "workers",
                )
            },
            remove_key_pair=bool(getattr(args, "remove_key_pair", False)),
            k3d=bool(getattr(args, "k3d", False)),
            all=bool(getattr(args, "all", False)),
            yes=bool(getattr(args, "yes", False) or getattr(args, "json", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
        )


def run_provision(args):
    """Run `canyonos provision`: make what `args.what` names, or with `teardown` remove
    what `args.torn_down` names, asking for what is left out unless --yes (or --json).
    Returns True once done, False if it stopped."""
    answers = Answers.from_args(args)
    action = {None: None, "teardown": TEAR_DOWN}.get(args.what, PROVISION)
    name = args.torn_down if action == TEAR_DOWN else args.what
    provisioner = next((p for p in PROVISIONERS if name and p.name == name), None)
    if provisioner is None and answers.yes:
        raise CommandError(
            "Name what to tear down: `canyonos provision teardown aws` or "
            "`canyonos provision teardown local`."
            if action == TEAR_DOWN
            else "Say what to provision: `canyonos provision aws`, `canyonos provision "
            "local` or `canyonos provision teardown <aws|local>`.",
            "invalid_input",
        )
    if (
        (provisioner is None or provisioner.asks_questions)
        and not answers.yes
        and not is_interactive()
    ):
        raise CommandError(
            "`canyonos provision` asks questions, so it needs a terminal. To run it "
            "without one, pass `aws`, `local` or `teardown <aws|local>`, and --yes.",
            "needs_terminal",
        )
    try:
        action = action or _choose_action()
        provisioner = provisioner or _choose_provisioner(action)
    except Cancelled:
        ui.say("Nothing provisioned.")
        return False
    if answers.dry_run and action == PROVISION:
        raise CommandError(
            "--dry-run only works when tearing down: "
            "`canyonos provision teardown --dry-run`.",
            "invalid_input",
        )
    module = provisioner.load()
    return (module.teardown if action == TEAR_DOWN else module.provision)(answers)
