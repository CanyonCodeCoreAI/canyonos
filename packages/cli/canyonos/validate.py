# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
Logic for `canyonos validate`: check the workflow root against the CanyonOS contract,
with `canyonos_core.validate` run in process when core is installed beside the CLI (a
dev checkout or the Global Controller image), else inside the core image.
"""

import json
import os
import shutil
import subprocess
import textwrap
import uuid

from canyonos import env, records, ui
from canyonos.constants import (
    CANYON_DIR,
    WORKFLOW_GROUP_CONFIG,
    read_config,
    workflow_config_path,
    workflow_root,
)
from canyonos.docker_cmd import DOCKER_PULL_TIMEOUT, cleanup_docker, docker_is_local
from canyonos.init import docker_running
from canyonos_shared.findings import ERROR, LEVELS, WARNING

# Distinct from 1 (findings) the way grep and diff use it: trouble, not a result.
UNCHECKED = 2
CORE_MODULE = "canyonos_core.validate"
WORKSPACE = "/workspace"
# How long the core image may take with `--packages`, which also fetches uv and each
# agent's package metadata, for two platforms.
PACKAGES_TIMEOUT = 1800
WRAP_WIDTH = 78
# What the renderer reads out of a finding, and the type it reads it as.
FINDING_FIELDS = {
    "code": str,
    "path": str,
    "line": int,
    "summary": str,
    "mechanism": str,
}


def _import_validate_root():
    """Core's validator, or None when core isn't installed, as in the released CLI."""
    try:
        from canyonos_core.validate import validate_root
    except ImportError:
        return None
    return validate_root


def _in_process(root, toy, packages):
    """Findings from the imported validator, or None when it is not there. The
    validator imports the workflow's `.env`, which is not this CLI's to keep."""
    validate_root = _import_validate_root()
    if validate_root is None:
        return None
    environ = dict(os.environ)
    try:
        return [
            dict(finding._asdict())
            for finding in validate_root(root, toy=toy, packages=packages)
        ]
    finally:
        os.environ.clear()
        os.environ.update(environ)


def _mounts(root):
    """The `docker run` volumes and working directory that show the validator `root`
    and the `.env` deploy ships with it: beside a `.canyon` root, the one in the
    folder holding it, mounted where the Global Controller has it."""
    root = os.path.abspath(root)
    env_path = os.path.join(os.path.dirname(root), ".env")
    if os.path.basename(root) != CANYON_DIR or not os.path.isfile(env_path):
        return ["-v", f"{root}:{WORKSPACE}:ro"], WORKSPACE
    workdir = f"{WORKSPACE}/{CANYON_DIR}"
    return [
        "-v",
        f"{root}:{workdir}:ro",
        "-v",
        f"{env_path}:{WORKSPACE}/.env:ro",
    ], workdir


def _docker_argv(root, name, toy, packages):
    """The `docker run` that validates `root` in the core image, with `validate_root`'s
    `toy` and `packages`, replacing the image's entrypoint, which starts the server."""
    mounts, workdir = _mounts(root)
    return [
        "docker",
        "run",
        "--rm",
        "--name",
        name,
        *mounts,
        "-w",
        workdir,
        "--entrypoint",
        "python",
        env.core_image,
        "-m",
        CORE_MODULE,
        ".",
        "--json",
        *(["--toy"] if toy else []),
        *(["--packages"] if packages else []),
    ]


def _is_finding(finding):
    return (
        isinstance(finding, dict)
        and all(
            isinstance(finding.get(field), kind)
            for field, kind in FINDING_FIELDS.items()
        )
        and finding.get("level", ERROR) in LEVELS
    )


def _findings_from(stdout):
    """The findings in the container's reply, each with its level, or None when it is
    not one. A core image from before levels sends none: each of its findings is an
    error."""
    try:
        findings = json.loads(stdout)["findings"]
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(findings, list) or not all(map(_is_finding, findings)):
        return None
    return [{"level": ERROR, **finding} for finding in findings]


def _count(findings, level):
    return sum(finding["level"] == level for finding in findings)


def _in_image(root, toy, packages):
    """Findings from the validator run inside the core image."""
    if not shutil.which("docker"):
        raise RuntimeError(
            "`canyonos validate` needs either canyonos-core installed here or "
            "Docker to run it in the core image; neither is available."
        )
    if not docker_running():
        raise RuntimeError("Docker isn't running. Start it, then rerun.")
    if not docker_is_local():
        raise RuntimeError(
            "Docker is running on another machine (DOCKER_HOST or the active context "
            "is tcp:// or ssh://), so the workflow cannot be bind-mounted into the "
            "core image."
        )

    name = f"canyonos-validate-{uuid.uuid4().hex[:12]}"
    # Bounded by the pull timeout: `docker run` pulls a missing image first.
    timeout = PACKAGES_TIMEOUT if packages else DOCKER_PULL_TIMEOUT
    try:
        result = subprocess.run(
            _docker_argv(root, name, toy, packages),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        # Killing `docker run` leaves the container up, so this run removes it.
        failure = cleanup_docker(
            ["docker", "rm", "-f", name],
            action=f"Removing validator container {name}",
            missing_text="No such container",
        )
        raise RuntimeError(
            f"The validator in {env.core_image} did not finish within "
            f"{timeout}s." + (f" {failure}" if failure else "")
        ) from None
    findings = _findings_from(result.stdout)
    if findings is None:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise RuntimeError(
            f"The validator in {env.core_image} returned no findings: "
            f"{detail[-1] if detail else f'exit {result.returncode}'}"
        )
    return findings


def collect_findings(root, toy=False, packages=False):
    """Return every contract the folder `root` breaks, or may, each with its `level`,
    checked here when core is installed, else inside the core image, as for a workflow
    group in toy mode when `toy`; with `packages`, also whether uv can install each
    agent's packages on Linux from wheels alone. Raises RuntimeError when it can't be
    checked."""
    findings = _in_process(root, toy, packages)
    return _in_image(root, toy, packages) if findings is None else findings


def _toy_mode():
    """Whether the workflow group this folder deploys in runs in toy mode, as `deploy`
    reads it: from the record of the one it belongs to, else from the
    `workflow_group.yaml` its first deploy would start from, here or in the workflow
    group folder above."""
    here = records.matching_cwd()
    if len(here) == 1:
        mode = records.deploy_mode(here[0])
    else:
        found = [
            path
            for path in (
                WORKFLOW_GROUP_CONFIG,
                os.path.join(os.pardir, WORKFLOW_GROUP_CONFIG),
            )
            if os.path.isfile(path)
        ]
        config = read_config(found[0]) if found else {}
        mode = config.get("deploy_mode") if isinstance(config, dict) else None
    return str(mode).casefold() == "toy"


def _say_wrapped(text, indent):
    for line in textwrap.wrap(text, width=WRAP_WIDTH - len(indent)):
        ui.say(indent + line)


def _print_findings(findings, root):
    for finding in findings:
        where = finding["path"]
        if where and finding["line"]:
            where = f"{where}:{finding['line']}"
        label = "warning: " if finding["level"] == WARNING else ""
        ui.say(f"{label}{finding['code']}  {where}".rstrip())
        _say_wrapped(finding["summary"], "    ")
        _say_wrapped(finding["mechanism"], "      ")
        ui.blank()

    errors, warnings = _count(findings, ERROR), _count(findings, WARNING)
    tally = f"{warnings} warning(s)"
    if errors:
        ui.fail(f"{errors} error(s)" + (f", {tally}." if warnings else "."))
    elif warnings:
        ui.warn(f"{root}: no errors, {tally}.")
    else:
        ui.ok(f"{root}: clean.")


def run_validate(root=None, as_json=False, packages=False):
    """Report every contract the given folder, or the workflow root, breaks, or may;
    with `packages`, also whether uv can install each agent's packages on Linux from
    wheels alone, which needs the network. Returns the exit status: 1 when it has an
    error, 0 when it has none, warnings or not, and 2 when there is no workflow here
    to check."""
    ui.set_quiet(as_json)
    checks_workflow = root is None
    if checks_workflow:
        root = workflow_root()
    try:
        try:
            if checks_workflow and not os.path.isfile(workflow_config_path(root)):
                raise RuntimeError(
                    f"No {workflow_config_path(root)} here. Run `canyonos convert` "
                    "first, or rerun from your workflow folder."
                )
            if not os.path.isdir(root):
                # Checked before either path: `docker run -v` would create it.
                raise RuntimeError(f"{root} is not a directory.")
            findings = collect_findings(root, _toy_mode(), packages)
        except RuntimeError as e:
            if as_json:
                ui.write(
                    json.dumps(
                        {
                            "ok": False,
                            "code": "failed",
                            "root": os.path.abspath(root),
                            "errors": None,
                            "warnings": None,
                            "error": str(e),
                            "findings": [],
                        },
                        indent=2,
                    )
                    + "\n"
                )
            else:
                ui.fail(str(e))
            return UNCHECKED

        errors = _count(findings, ERROR)
        if as_json:
            ui.write(
                json.dumps(
                    {
                        "ok": not errors,
                        "code": "workflow_invalid" if errors else None,
                        "root": os.path.abspath(root),
                        "errors": errors,
                        "warnings": _count(findings, WARNING),
                        "findings": findings,
                    },
                    indent=2,
                )
                + "\n"
            )
        else:
            _print_findings(findings, root)
        return 1 if errors else 0
    finally:
        ui.set_quiet(False)
