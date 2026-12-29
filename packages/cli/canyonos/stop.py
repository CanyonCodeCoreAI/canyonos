# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""
Logic for `canyonos stop`: tear down the deploys of the workflow groups it is given or
picks, or every one with --all, keeping images and `.canyon`. `canyonos deploy` and
`canyonos clean` reuse it.
"""

import os
import shutil
import time
from dataclasses import replace

from canyonos import records, selection, ui, workflow_group
from canyonos.api import (
    UNKNOWN_WORKFLOW_GROUP,
    ApiError,
    delete_workflow_group,
    list_workflow_groups,
    workflow_group_status,
)
from canyonos.docker_cmd import (
    DOCKER_CLEANUP_TIMEOUT,
    DOCKER_QUICK_TIMEOUT,
    cleanup_docker,
    run_docker,
)
from canyonos.errors import CommandError
from canyonos.stack import (
    COMPOSE_PROJECT,
    LEGACY_COMPOSE_PROJECT,
    api_https,
    leave_workflow_group_network,
    running_web_port,
    stop_stack,
    teardown_stack,
)
from canyonos.init import docker_env, load_state
from canyonos.routers import tell_routers
from canyonos.serve import ensure_api, warn_of_lost_telemetry
from canyonos.usage.consent import is_interactive
from utils.tui import select_menu

_REMOVE_TREE_TRIES = 5


def _container_state(container_id, env):
    """(exists, running) as Docker reports it; (True, True) when Docker can't answer."""
    try:
        result = run_docker(
            ["docker", "inspect", "--format", "{{.State.Running}}", container_id],
            timeout=DOCKER_QUICK_TIMEOUT,
            action=f"Inspecting Docker container {container_id[:12]}",
            env=env,
        )
    except RuntimeError:
        return True, True
    if result.returncode != 0:
        return False, False
    return True, result.stdout.strip() == "true"


def ensure_api_for_stop():
    """Bring up the CanyonOS API, which stops a workflow group's Global Controller;
    raise RuntimeError when it can't start. It serves HTTPS as it last did."""
    ensure_api(api_https())


def _status(state):
    """The CanyonOS API's status of the workflow group `state` records, or None when the
    API knows no such workflow group. Raises ApiError when the API can't say."""
    return workflow_group_status(state)


def _delete(state):
    """Have the CanyonOS API stop the workflow group `state` records and forget it;
    returns why it couldn't, or None. A workflow group the API doesn't know is already
    stopped as far as it goes."""
    try:
        delete_workflow_group(state)
    except ApiError as e:
        if e.code != UNKNOWN_WORKFLOW_GROUP:
            return f"Stopping the workflow group failed: {e}"
    return None


def stop_workflow_group(state, name=None):
    """Stop workflow group `name`, by default this folder's: unregister it from its
    routers, have the API stop it, and remove its containers, networks and volumes,
    keeping the state file while anything is left. Returns what it couldn't remove."""
    name = name or workflow_group.workflow_group_name()
    tell_routers("/unregister", name)
    env = docker_env(state)
    with ui.status(f"Tearing down {name}..."):
        try:
            status = _status(state)
        except ApiError as e:
            failures = [str(e)]
        else:
            # First: it stops a running deploy and forgets the group either way.
            failure = _delete(state)
            failures = [failure] if failure else []
            if status is not None and status["running"]:
                failures += _tear_down(name, state, env)
            else:
                failures += _remove_workflow_group_resources(
                    [name], env
                ) or _remove_state_files([name])
    if failures:
        ui.fail(f"Teardown of {name} incomplete:\n- " + "\n- ".join(failures))
        ui.hint(
            f"State was preserved at {workflow_group.state_path(name)}, so "
            f"`canyonos stop {name}` can be retried."
        )
    else:
        ui.ok(f"{name} torn down")
    return failures


def _safe_to_stop(state, status):
    """True when the API says the deploy runs, or its Global Controller container is
    still there and never started or ended cleanly; False when what it started may
    still be left behind."""
    if status is None:
        return False
    if status["running"]:
        return True
    exists = _container_state(state["container_id"], docker_env(state))[0]
    return exists and status.get("error_code") != "controller_exited"


def stop_if_safe(state, name=None):
    """`stop_workflow_group` for workflow group `name`, by default this folder's, unless
    its Global Controller is gone or exited without finishing: then only naming the
    group stops it. Returns what it couldn't stop."""
    name = name or workflow_group.workflow_group_name()
    try:
        status = _status(state)
    except ApiError as e:
        ui.fail(str(e))
        return [str(e)]
    if _safe_to_stop(state, status):
        return stop_workflow_group(state, name)
    failure = (
        f"Could not stop `{name}`: its Global Controller is not running, so removing "
        f"its replicas and Redis is not safe. Run `canyonos stop {name}` to force it."
    )
    ui.fail(failure)
    return [failure]


def stopper(choice):
    """How to stop the workflow groups of `choice`: `stop_workflow_group` when the user
    named or ticked them, else `stop_if_safe`."""
    return stop_workflow_group if choice.confirmed else stop_if_safe


def _tear_down(name, state, env):
    """Remove the Global Controller container of workflow group `name`, which the
    CanyonOS API has stopped, the workflow group's network and volume, and the state
    files; returns what it couldn't."""
    container_id = state["container_id"]
    failures = []
    # The API's stop already removed the replica and Redis containers beside the GC.
    failure = cleanup_docker(
        ["docker", "stop", container_id],
        action=f"Stopping Global Controller {container_id[:12]}",
        missing_text="No such container",
        timeout=DOCKER_CLEANUP_TIMEOUT,
        env=env,
    )
    if failure:
        failures.append(failure)

    failure = cleanup_docker(
        ["docker", "rm", container_id],
        action=f"Removing Global Controller {container_id[:12]}",
        missing_text="No such container",
        timeout=DOCKER_CLEANUP_TIMEOUT,
        env=env,
    )
    if failure:
        failures.append(failure)

    network = workflow_group.docker_group(name)
    leave_workflow_group_network(network)
    failure = cleanup_docker(
        ["docker", "network", "rm", network],
        action=f"Removing Docker network {network}",
        missing_text="not found",
        timeout=DOCKER_CLEANUP_TIMEOUT,
        env=env,
    )
    if failure:
        failures.append(failure)

    # Only after the container is gone: Docker refuses to remove a volume still in use.
    for volume, what in (
        (workflow_group.workspace_volume(name), "workspace volume"),
        (workflow_group.redis_login_volume(name), "Redis login volume"),
    ):
        failure = cleanup_docker(
            ["docker", "volume", "rm", volume],
            action=f"Removing {what} {volume}",
            missing_text="No such volume",
            timeout=DOCKER_CLEANUP_TIMEOUT,
            env=env,
        )
        if failure:
            failures.append(failure)

    if not failures:
        # state.json goes last so a failed removal can be retried.
        path = workflow_group.state_path(name)
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError as e:
            failures.append(f"Removing CanyonOS state at {path} failed: {e}")
    return failures


def _list_docker(argv, action, env=None):
    """The lines a Docker listing prints, or the failure as a string."""
    try:
        result = run_docker(argv, timeout=DOCKER_QUICK_TIMEOUT, action=action, env=env)
    except RuntimeError as e:
        return str(e)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        return f"{action} failed: {detail or f'exit code {result.returncode}'}"
    return result.stdout.splitlines()


def _recorded_ids(workflow_groups):
    """The workflow group of each of `workflow_groups` this machine records, by its
    `workflow_group_id`."""
    recorded = {}
    for name in workflow_groups:
        state_path = os.path.join(workflow_group.records_dir(), name, "state.json")
        try:
            state = load_state(state_path)
        except (FileNotFoundError, RuntimeError):
            continue
        if state.get("workflow_group_id"):
            recorded[state["workflow_group_id"]] = name
    return recorded


def _stop_listed_workflow_groups(workflow_groups):
    """Have the CanyonOS API stop every workflow group it holds, with what each started
    elsewhere (EC2 machines). Returns (failures, those of `workflow_groups` it couldn't
    stop): all of them when the API could not list them."""
    try:
        listed = list_workflow_groups()
    except ApiError as e:
        return [f"Listing the workflow groups failed: {e}"], set(workflow_groups)
    recorded = _recorded_ids(workflow_groups)
    failures, kept = [], set()
    for held in listed:
        failure = _delete(held)
        if failure:
            name = recorded.get(held["workflow_group_id"])
            failures.append(f"{name or held['name'] or 'A workflow group'}: {failure}")
            kept.add(name)
    return failures, kept


# Containers first: Docker refuses to remove a volume or network still in use.
_WORKFLOW_GROUP_RESOURCES = (
    # -v takes each container's anonymous volumes (Redis's /data) with it.
    (["docker", "ps", "-a"], "Names", ["docker", "rm", "-f", "-v"], "containers"),
    (["docker", "volume", "ls"], "Name", ["docker", "volume", "rm"], "volumes"),
    (["docker", "network", "ls"], "Name", ["docker", "network", "rm"], "networks"),
)
# The unlabelled network older CLIs shared across workflow groups.
LEGACY_NETWORK = "canyonos-local"


def _workflow_group_resources(workflow_groups, env):
    """Yield, for containers, volumes and networks, the kind, the command that removes it
    and the names labelled with one of `workflow_groups` on the Docker engine `env`
    points at, or the failure to list them as a string."""
    groups = {f"canyonos-{name}" for name in workflow_groups}
    for listing, field, remove, kind in _WORKFLOW_GROUP_RESOURCES:
        listed = _list_docker(
            [
                *listing,
                "--filter",
                f"label={workflow_group.PROJECT_LABEL}",
                "--format",
                f'{{{{.{field}}}}} {{{{.Label "{workflow_group.PROJECT_LABEL}"}}}}',
            ],
            f"Listing CanyonOS {kind}",
            env,
        )
        if isinstance(listed, str):
            yield kind, remove, listed
            continue
        yield (
            kind,
            remove,
            [
                line.split()[0]
                for line in listed
                if len(line.split()) == 2
                and line.split()[1] in groups
                and line.split()[1] not in {COMPOSE_PROJECT, LEGACY_COMPOSE_PROJECT}
            ],
        )


def report_workflow_group_resources(workflow_groups, env=None):
    """For `--dry-run`: report each of `workflow_groups` and the containers, volumes and
    networks stopping them removes; False when Docker couldn't list some."""
    for name in workflow_groups:
        ui.would_remove(f"workflow group {name} and its replicas on every machine")
    ok = True
    for kind, _, names in _workflow_group_resources(workflow_groups, env):
        if isinstance(names, str):
            ui.fail(names)
            ok = False
            continue
        for name in names:
            ui.would_remove(f"{kind.removesuffix('s')} {name}")
    return ok


def _remove_workflow_group_resources(workflow_groups, env=None):
    """Remove every container, volume and network labelled with one of
    `workflow_groups`, whether or not its folder still exists, on the Docker engine
    `env` points at; returns what it couldn't."""
    failures = []
    for kind, remove, names in _workflow_group_resources(workflow_groups, env):
        if isinstance(names, str):
            failures.append(names)
            continue
        if kind == "networks":
            # Else the stack's API, on this network, won't restart once it's gone.
            for network in names:
                leave_workflow_group_network(network)
        if names:
            failure = cleanup_docker(
                [*remove, *names],
                action=f"Removing CanyonOS {kind}",
                missing_text="not found" if kind == "networks" else "No such",
                timeout=DOCKER_CLEANUP_TIMEOUT,
                env=env,
            )
            if failure:
                failures.append(failure)
    return failures


def _remove_state_files(workflow_groups):
    """Delete the state files of each of `workflow_groups` whose Global Controller is
    gone from the Docker engine it was deployed on; returns what it couldn't."""
    failures = []
    for name in workflow_groups:
        state_path = os.path.join(workflow_group.records_dir(), name, "state.json")
        try:
            state = load_state(state_path)
        except FileNotFoundError:
            continue
        except RuntimeError as e:
            failures.append(str(e))
            continue
        if _container_state(state["container_id"], docker_env(state))[0]:
            failures.append(
                f"`{name}` is still deployed, on another Docker engine. Make that "
                "engine the active one and run this again."
            )
            continue
        try:
            os.remove(state_path)
        except FileNotFoundError:
            pass
        except OSError as e:
            failures.append(f"Removing CanyonOS state at {state_path} failed: {e}")
    return failures


def _unlabelled_leftovers():
    """Names of unlabelled `canyonos-` containers, as older CLIs started. They are only
    reported: a name alone can't tell them from someone else's."""
    listed = _list_docker(
        [
            "docker",
            "ps",
            "-a",
            "--format",
            f'{{{{.Names}}}}\t{{{{.Label "{workflow_group.PROJECT_LABEL}"}}}}\t'
            '{{.Label "io.x-k8s.kind.cluster"}}',
        ],
        "Listing containers",
    )
    if isinstance(listed, str):
        return []
    return [
        line.split("\t")[0]
        for line in listed
        if line.startswith("canyonos-") and not line.partition("\t")[2].strip()
    ]


# The images CanyonOS ships, under any tag: built from a checkout, or pulled.
_OWN_IMAGES = tuple(
    f"{registry}canyonos-{image}"
    for registry in ("", "ghcr.io/canyoncodecoreai/")
    for image in ("core", "api", "web")
)


def agent_images(name):
    """The `docker images` reference every agent image of workflow group `name` matches."""
    return f"canyonos-{name}-*"


def _list_images(references):
    """The images matching `references`, by name and tag, or the failure to list them as
    a string."""
    listed = _list_docker(
        [
            "docker",
            "images",
            *(
                arg
                for reference in references
                for arg in ("--filter", f"reference={reference}")
            ),
            "--format",
            "{{.Repository}}:{{.Tag}}",
        ],
        "Listing CanyonOS images",
    )
    if isinstance(listed, str):
        return listed
    return [image for image in listed if not image.endswith(":<none>")]


def report_images(references):
    """For `--dry-run`: report the images `remove_images` would remove; False when Docker
    couldn't list them."""
    images = _list_images(references)
    if isinstance(images, str):
        ui.fail(images)
        return False
    for image in images:
        ui.would_remove(f"image {image}")
    return True


def remove_images(references):
    """Remove the images matching `references`; returns what it couldn't. Removed by
    name and tag, so another name for the same image (a registry copy) keeps it."""
    images = _list_images(references)
    if isinstance(images, str):
        return [images]
    if not images:
        return []
    failure = cleanup_docker(
        ["docker", "image", "rm", *images],
        action="Removing CanyonOS images",
        missing_text="No such image",
        timeout=DOCKER_CLEANUP_TIMEOUT,
    )
    return [failure] if failure else []


def remove_tree(folder):
    """Delete `folder`, if it is there, even while another process, such as the
    background usage sender, deletes files in it; raises OSError when it stays."""
    for tries_left in reversed(range(_REMOVE_TREE_TRIES)):
        try:
            shutil.rmtree(folder)
            return
        except FileNotFoundError:
            if not os.path.exists(folder):
                return
            if not tries_left:
                raise
        time.sleep(0.1)


def _remove_home():
    """Delete `~/.canyonos`; returns what it couldn't."""
    home = os.path.dirname(workflow_group.records_dir())
    try:
        remove_tree(home)
    except OSError as e:
        return [f"Removing {home} failed: {e}"]
    return []


def confirm_clean_all():
    """Ask before `clean --all` deletes images, the CanyonOS database and `~/.canyonos`;
    True only on a yes."""
    if not is_interactive():
        raise CommandError(
            "`clean --all` deletes every CanyonOS image, the CanyonOS database and "
            "~/.canyonos, with every workflow group's API key, so it asks first. Add --yes to "
            "run it without a terminal.",
            "needs_terminal",
        )
    ui.say(
        "This removes every CanyonOS workflow group, the CanyonOS API, its database and "
        "the dashboard, "
        "CanyonOS's images and ~/.canyonos, which holds every workflow group's records, "
        "their API keys, this machine's deploy key and your usage settings."
    )
    answer = select_menu(
        [(True, "Yes, remove everything"), (False, "No, keep it")],
        title="Remove CanyonOS from this machine?",
    )
    return answer is True


def _stop_stack(remove_everything):
    """Stop the stack, keeping its database, or with `remove_everything` remove it and
    its data; returns what it couldn't."""
    if remove_everything:
        return [] if teardown_stack() else ["Removing the CanyonOS stack failed"]
    return [] if stop_stack() else ["Stopping the CanyonOS stack failed"]


def _report_all(workflow_groups, remove_everything):
    """`canyonos stop --all`, or `canyonos clean --all` with `remove_everything`: tear
    down every workflow group on this machine; True when everything was removed."""
    ok = report_workflow_group_resources(workflow_groups)
    if not remove_everything:
        ui.hint("The CanyonOS API, its database and the dashboard would stop, not go.")
        return ok
    ui.would_remove("the CanyonOS API, its database with its data, and the dashboard")
    images = [*_OWN_IMAGES, *(agent_images(name) for name in workflow_groups)]
    ok = report_images(images) and ok
    ui.would_remove(os.path.dirname(workflow_group.records_dir()))
    return ok


def stop_all(remove_everything=False, dry_run=False):
    """`canyonos stop --all`: tear down every CanyonOS workflow group on this machine, from
    any folder, each unregistered from its routers first, and stop the stack, keeping
    its database. With `remove_everything`, for `canyonos clean --all`, also remove the
    stack and its data, CanyonOS's images and `~/.canyonos`, leaving only the CLI to
    uninstall. The CanyonOS API stops each Global Controller, so the stack goes last,
    and stays when one could not be stopped. Returns True when everything was
    removed. `dry_run` only reports what would be."""
    workflow_groups = records.names()
    ui.json_result["workflow_groups"] = workflow_groups
    if dry_run:
        return _report_all(workflow_groups, remove_everything)
    for name in _recorded_ids(workflow_groups).values():
        tell_routers("/unregister", name)
    ensure_api_for_stop()
    with ui.status("Tearing down every CanyonOS workflow group..."):
        failures, kept = _stop_listed_workflow_groups(workflow_groups)
        # Whatever the API could not stop keeps the API, and so the stack, it needs.
        stack_needed = bool(failures)
        workflow_groups = [name for name in workflow_groups if name not in kept]
        failures += _remove_workflow_group_resources(workflow_groups)
        failure = cleanup_docker(
            ["docker", "network", "rm", LEGACY_NETWORK],
            action=f"Removing Docker network {LEGACY_NETWORK}",
            missing_text="not found",
            timeout=DOCKER_CLEANUP_TIMEOUT,
        )
        if failure:
            failures.append(failure)
        if not failures:
            failures += _remove_state_files(workflow_groups)
        if not stack_needed:
            failures += _stop_stack(remove_everything)
        if remove_everything and not failures:
            failures += remove_images(
                [*_OWN_IMAGES, *(agent_images(name) for name in workflow_groups)]
            )
            listed = _list_docker(["docker", "volume", "ls", "-q"], "Listing volumes")
            if isinstance(listed, str):
                failures.append(listed)
            else:
                for volume in [name for name in listed if name.startswith("canyonos")]:
                    failure = cleanup_docker(
                        ["docker", "volume", "rm", volume],
                        action=f"Removing Docker volume {volume}",
                        missing_text="No such volume",
                        timeout=DOCKER_CLEANUP_TIMEOUT,
                    )
                    if failure:
                        failures.append(failure)
        if remove_everything and not failures:
            failures += _remove_home()
    command = "clean --all" if remove_everything else "stop --all"
    if failures:
        ui.fail("Teardown incomplete:\n- " + "\n- ".join(failures))
        ui.hint(f"Run `canyonos {command}` again to retry.")
    elif remove_everything:
        ui.ok("CanyonOS is removed from this machine")
        ui.hint(
            "Uninstall the CLI the way you installed it, such as "
            "`uv tool uninstall canyonos`."
        )
    else:
        ui.ok(
            "Every CanyonOS workflow group is torn down and the CanyonOS stack stopped"
        )
    leftovers = _unlabelled_leftovers()
    if leftovers:
        ui.hint(
            "These containers look like an older CanyonOS's but carry no workflow group "
            "label, so they were left in place. If they are, remove them with "
            f"`docker rm -f {' '.join(leftovers)}`."
        )
    return not failures


def stop_unused_stack(workflow_groups):
    """Stop the stack unless a Global Controller still runs on the Docker engine of
    one of `workflow_groups`, which were just stopped; False when stopping it failed."""
    with ui.status("Stopping the CanyonOS stack..."):
        stack_kept = any(
            workflow_group.other_global_controllers_running(None, docker_env(p.state))
            for p in workflow_groups
        )
        if not stack_kept and not stop_stack():
            ui.fail("Stopping the CanyonOS stack failed")
            return False
    if stack_kept and running_web_port() is not None:
        ui.hint(
            "The CanyonOS API and dashboard were left running because another CanyonOS "
            "workflow group is still deployed."
        )
    return True


def stop_workflow_groups(choice):
    """Stop each workflow group of `choice` as `stopper` says, then stop the stack
    if no other workflow group runs. Returns True when nothing of them is left running."""
    stop = stopper(choice)
    stopped = [not stop(p.state, p.name) for p in choice.workflow_groups]
    return stop_unused_stack(choice.workflow_groups) and all(stopped)


def run_stop(all_workflow_groups=False, refs=(), from_folder=False, dry_run=False):
    """Run `canyonos stop` on the groups `refs` name or `selection.choose` picks, or all
    with `all_workflow_groups`. True when each was found and stopped; a named group not
    deployed fails, unless `from_folder` (it is this folder's, with nothing to stop)."""
    if all_workflow_groups:
        return stop_all(dry_run=dry_run)
    recorded = selection.recorded_workflow_groups()
    deployed = [p for p in recorded if p.state is not None]
    choice = selection.choose("stop", refs, recorded if refs else deployed)
    idle = [p for p in choice.workflow_groups if p.state is None]
    for target in idle:
        report = ui.say if from_folder else ui.fail
        report(f"{target.name} is not deployed, so there is nothing to stop.")
    choice = replace(
        choice,
        workflow_groups=[p for p in choice.workflow_groups if p.state],
        ok=choice.ok and (from_folder or not idle),
    )
    ui.json_result["workflow_groups"] = [p.name for p in choice.workflow_groups]
    if not choice.workflow_groups:
        if choice.ok:
            ui.warn("No workflow group is running.")
        return choice.ok
    if dry_run:
        reported = [
            report_workflow_group_resources([p.name], docker_env(p.state))
            for p in choice.workflow_groups
        ]
        return all(reported) and choice.ok
    ensure_api_for_stop()
    stopped = stop_workflow_groups(choice)
    warn_of_lost_telemetry()
    return stopped and choice.ok
