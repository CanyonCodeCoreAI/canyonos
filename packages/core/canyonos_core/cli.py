# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The `canyonos_core` commands the core image runs. On Docker, the Global Controller
container runs `run-deploy`, which runs `deploy`; the CanyonOS API runs the commands that
read the running deploy inside that container and the ones that change its workspace in
a one-off container, each showing one JSON object on stdout and logging to stderr. On
Kubernetes, the CanyonOS API pod's `core` container runs `job-worker`, which runs those
that change a workspace, and the Kubernetes ones, for the API."""

import argparse
import json
import logging
import os
import socket
import subprocess
import sys
import threading

from canyonos_core import controller_status, deploy_runner, job_worker, workspace_jobs
from canyonos_core.agent_build import normalize_requirements
from canyonos_core.controller.utils.config_env import resolve_env_file
from canyonos_core.controller.orchestrator import runtime
from canyonos_core.reconciler import providers, state
from canyonos_core.schema import (
    DEPLOYMENT_CONFIG,
    CONFIG_PATH,
    check_deployment,
    load_deployment_config,
    render_violation,
    workflow_names,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("canyonos_core")

BUILD_FAILED = "Could not build the agent images; the build output above says why."


# ------------------------------------------------------------------ #
#  Helpers                                                             #
# ------------------------------------------------------------------ #


def _reject(violations, summary):
    """Log each violation on its own line, then exit.

    The host CLI reads the first `ERROR:` line out of this process's output as
    the root cause, so a violation is never split across lines.
    """
    for violation in violations:
        logger.error("%s", render_violation(violation))
    logger.error(summary, len(violations))
    sys.exit(1)


def _validate_or_exit(workspace):
    """Reject the workflow group before anything is generated; return the parsed manifest."""
    manifest, violations = check_deployment(workspace)
    if violations:
        _reject(
            violations,
            "Configuration rejected: %d problem(s) found; nothing was built.",
        )
    return manifest


# ------------------------------------------------------------------ #
#  Image build (run by canyonos deploy)                              #
# ------------------------------------------------------------------ #


def _checked_config(workspace):
    """The parsed manifest and the loaded config, once the schema accepts the workflow group
    and every agent's requirements are ones CanyonOS supports; exits otherwise."""
    # Nothing below runs against a workflow group the schema rejects. Validate before
    # loading so non-YAML files render as violations too, and so an agent with missing
    # code fails here instead of being skipped from a "successful" deploy.
    manifest = _validate_or_exit(workspace)

    config = load_deployment_config(workspace)

    from canyonos_core.stub_generator import (
        too_new_requirements,
        too_old_requirements,
    )

    too_old = []
    for agent_spec in config.get("agents", []):
        requirements = normalize_requirements(agent_spec)
        too_old += [
            f"{agent_spec['name']} currently requires {asked}, but CanyonOS only supports {supported}"
            for asked, supported in too_old_requirements(requirements)
        ]
        for asked, tested in too_new_requirements(requirements):
            logger.warning(
                "%s currently requires %s, but CanyonOS has only tested %s; it may not work",
                agent_spec["name"],
                asked,
                tested,
            )
    for message in too_old:
        logger.error("%s", message)
    if too_old:
        sys.exit(1)
    return manifest, config


def _run_build(workspace):
    """
    Generate stubs, compile gRPC protos and generate Docker contexts. Returns a
    function that, given a list to add its build processes to, builds the agent
    images, or on venv the agents' venvs, so `canyonos deploy` can start the Global
    Controller while they build.

    Invoked as the first phase of `canyonos deploy`.
    """
    manifest, config = _checked_config(workspace)
    return runtime().agent_builder(workspace, manifest, config)


# ------------------------------------------------------------------ #
#  canyonos deploy                                                       #
# ------------------------------------------------------------------ #


def _mark_images_ready(controller):
    """Let the reconciler launch replicas, once this deploy's images are built, and
    wake it to do so."""
    state.set_images_ready(controller.redis)
    controller._request_reconcile(state.WAKE_ALL)


def _restart_on_failure(controller):
    """Have Docker start this Global Controller's container again when it crashes. Set
    once the deploy is live, so a deploy that fails to start is not retried forever."""
    # Docker names a container's host after its ID.
    container = socket.gethostname()
    result = controller._run_cmd(
        ["docker", "update", "--restart", "on-failure", container], "localhost"
    )
    if result.returncode != 0:
        logger.warning(
            "Docker will not restart this Global Controller if it crashes: %s",
            result.stderr.strip(),
        )


def _cmd_deploy(args):
    """
    Launch the Global Controller, which starts Redis containers,
    agent containers, and enters the health-monitoring loop.
    """
    import signal
    import atexit

    # Ignores reloads while the deploy starts; a reload then would break the deploy.
    def _ignore_reload(sig, frame):
        logger.warning("Reload ignored: the deploy is still starting.")

    signal.signal(signal.SIGHUP, _ignore_reload)
    signal.signal(signal.SIGUSR1, _ignore_reload)

    workspace = os.getcwd()
    if not os.path.isfile(DEPLOYMENT_CONFIG):
        logger.error("%s not found in %s", DEPLOYMENT_CONFIG, workspace)
        sys.exit(1)

    # Stubs, protos and Docker contexts first; the images build while the controller starts.
    try:
        build_images = _run_build(workspace)
    except RuntimeError as e:
        logger.critical("%s", e)
        sys.exit(1)
    except subprocess.CalledProcessError:
        logger.critical(BUILD_FAILED)
        sys.exit(1)

    config = load_deployment_config(workspace)

    # Fail here rather than after a fleet of containers is already up without
    # the API keys they need.
    try:
        for workflow in workflow_names(workspace):
            resolve_env_file(os.path.join(workspace, workflow, CONFIG_PATH))
    except ValueError as e:
        logger.error("%s", e)
        sys.exit(1)

    providers.get(config.get("provider", providers.DEFAULT)).preflight()

    build_failures = []
    build_processes = []

    def _build():
        try:
            build_images(build_processes)
        except subprocess.CalledProcessError:
            build_failures.append(BUILD_FAILED)
        except Exception as e:
            build_failures.append(str(e))

    # Stopped at exit, so an abandoned build never tags images over the next deploy's.
    def _stop_builds():
        for build in build_processes:
            build.terminate()

    atexit.register(_stop_builds)

    # Daemon, so a stop during the build exits without waiting for it to finish.
    builder = threading.Thread(target=_build, daemon=True)
    builder.start()

    from canyonos_core.controller.global_controller import GlobalController

    try:
        controller = GlobalController(workspace)
    except RuntimeError as e:
        # One CRITICAL line, not a traceback, for `canyonos deploy` to report.
        logger.critical("%s", e)
        sys.exit(1)

    # Graceful shutdown on Ctrl+C / SIGTERM
    def _signal_handler(sig, frame):
        logger.info("Received signal %s, shutting down...", signal.Signals(sig).name)
        controller.cleanup()
        sys.exit(0)

    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)
    atexit.register(controller.cleanup)

    # SIGHUP reloads config in place without tearing down any agent. SIGUSR1 also
    # builds the images first, then the reconciler replaces the replicas of the
    # workflows whose code changed; the others keep running.
    def _reload(rebuild):
        try:
            if rebuild:
                # First, so a config that won't load builds and rolls out nothing.
                controller.parse_config()
                _run_build(workspace)(build_processes)
            controller.reload_config()
            logger.info("Config reloaded.")
        except subprocess.CalledProcessError:
            logger.error("Reload failed: %s", BUILD_FAILED)
        except Exception as e:
            logger.error("Reload failed: %s", e)

    def _reload_handler(sig, frame):
        logger.info("Received %s, reloading config...", signal.Signals(sig).name)
        if sig == signal.SIGUSR1:
            # On its own thread: the main loop keeps watching the agents as it builds.
            threading.Thread(target=_reload, args=(True,), daemon=True).start()
        else:
            _reload(False)

    signal.signal(signal.SIGHUP, _reload_handler)
    signal.signal(signal.SIGUSR1, _reload_handler)

    # Joined first, so readiness's timeout does not run during a long build.
    builder.join()
    if build_failures:
        logger.critical("%s", build_failures[0])
        # Not at exit, when venv's reconciler thread can no longer remove replicas.
        controller.cleanup()
        sys.exit(1)
    _mark_images_ready(controller)

    logger.info("Deploying %s", workspace)
    try:
        controller._wait_for_healthy()
    except RuntimeError as e:
        # One CRITICAL line, not a traceback: `canyonos deploy` reports the line
        # that tripped the failure as the root cause, and the cause itself sits in
        # the container logs dumped just above it.
        logger.critical("%s", e)
        controller.cleanup()
        sys.exit(1)
    if runtime().RESTARTS_ON_FAILURE:
        _restart_on_failure(controller)
    controller.run()


# ------------------------------------------------------------------ #
#  canyonos clean                                                        #
# ------------------------------------------------------------------ #


def _cmd_clean(args):
    """
    Remove generated stubs, gRPC files, and Docker build contexts.
    """
    workspace = os.getcwd()

    paths_to_clean = [
        os.path.join(workspace, "stubs"),
        os.path.join(workspace, "grpc_stubs"),
        os.path.join(workspace, "docker_container"),
    ]

    for path in paths_to_clean:
        if os.path.exists(path):
            logger.info("Cleaning %s...", path)
            if os.path.isdir(path):
                import shutil

                shutil.rmtree(path)
            else:
                os.remove(path)

    logger.info("Clean complete.")


# ------------------------------------------------------------------ #
#  Commands the CanyonOS API runs on Docker                            #
# ------------------------------------------------------------------ #


def _cmd_run_deploy(args):
    """Run the deploy of the workflow group in the current folder as the Global
    Controller container's main process, keeping its progress in the container's
    progress file, and exit with its exit code."""
    sys.exit(deploy_runner.run())


def _show_result(command, *command_args):
    """Run `command` with `command_args` and show its result on stdout as one JSON
    object; when it fails, show `{"error": ...}` there instead and exit non-zero. Logs
    go to stderr, so stdout holds only the JSON."""
    try:
        result = command(*command_args)
    except workspace_jobs.CommandError as e:
        print(json.dumps({"error": str(e), **e.fields}))
        sys.exit(e.exit_code)
    except Exception as e:
        logger.exception("%s failed", command.__name__)
        print(json.dumps({"error": f"{type(e).__name__}: {e}"}))
        sys.exit(1)
    print(json.dumps(result))


def _cmd_put_workflow(args):
    """Check an uploaded workflow and unpack it into the workspace in the current
    folder, for the CanyonOS API's upload of a workflow."""
    _show_result(workspace_jobs.put_workflow, os.getcwd(), args.name, args.archive)


def _cmd_remove_workflows(args):
    """Remove uploaded workflows from the workspace in the current folder."""
    _show_result(workspace_jobs.remove_workflows, os.getcwd(), args.names)


def _cmd_write_group_files(args):
    """Write `workflow_group.yaml` and its `.env` into the workspace in the current
    folder, from what the CanyonOS API put in `/tmp/group.json`."""
    _show_result(workspace_jobs.write_group_files, os.getcwd())


def _cmd_check(args):
    """Check the workflow group in the current folder before the CanyonOS API has the
    running deploy reload it."""
    _show_result(controller_status.check, os.getcwd())


def _cmd_health(args):
    """Show the running deploy's health checks, for `canyonos doctor`."""
    _show_result(controller_status.health, os.getcwd())


def _cmd_agent_logs(args):
    """Show the last lines of the replicas of the agent, or of the replica, `args.name`
    names, for `canyonos logs <agent>`."""
    _show_result(controller_status.agent_logs, os.getcwd(), args.name, args.tail)


def _cmd_job_worker(args):
    """Run the commands the CanyonOS API puts in the queue folder --queue, each in its
    workflow group's folder of the workspace in the current folder, until stopped
    (job_worker.py), then exit."""
    sys.exit(job_worker.run(os.getcwd(), args.queue))


# ------------------------------------------------------------------ #
#  Main entry point                                                    #
# ------------------------------------------------------------------ #


def main():
    """Run the core command given on the command line: a deploy, a command the CanyonOS
    API runs on Docker, a cleanup, or one of the Kubernetes commands."""
    parser = argparse.ArgumentParser(
        prog="canyonos_core",
        description="CanyonOS — Distributed Agent Orchestration Framework",
    )
    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # canyonos deploy
    deploy = subparsers.add_parser(
        "deploy",
        help="Build stubs/images, then launch agents via the Global Controller",
    )
    deploy.set_defaults(func=_cmd_deploy)

    # The Kubernetes-only subcommands: build, apply-project, receive, run-gc. Imported
    # here, as that module imports from this one.
    from canyonos_core.kubernetes import commands as kubernetes_commands

    kubernetes_commands.add_parsers(subparsers)

    # canyonos clean
    clean = subparsers.add_parser(
        "clean",
        help="Remove generated stubs, compiled protos, and Docker contexts",
    )
    clean.set_defaults(func=_cmd_clean)

    run_deploy = subparsers.add_parser(
        "run-deploy",
        help="Run the deploy as the Global Controller container's main process",
    )
    run_deploy.set_defaults(func=_cmd_run_deploy)

    put_workflow = subparsers.add_parser(
        "put-workflow", help="Check an uploaded workflow and unpack it, as JSON"
    )
    put_workflow.add_argument("name", help="The workflow's name")
    put_workflow.add_argument(
        "--archive", required=True, help="The gzip tar of the workflow's folder"
    )
    put_workflow.set_defaults(func=_cmd_put_workflow)

    remove_workflows = subparsers.add_parser(
        "remove-workflows", help="Remove uploaded workflows, as JSON"
    )
    remove_workflows.add_argument("names", nargs="+", help="The workflows' names")
    remove_workflows.set_defaults(func=_cmd_remove_workflows)

    write_group_files = subparsers.add_parser(
        "write-group-files",
        help="Write workflow_group.yaml and its .env from /tmp/group.json, as JSON",
    )
    write_group_files.set_defaults(func=_cmd_write_group_files)

    check = subparsers.add_parser(
        "check", help="Check the workflow group's config before a reload, as JSON"
    )
    check.set_defaults(func=_cmd_check)

    health = subparsers.add_parser(
        "health", help="Check the running deploy's health, as JSON"
    )
    health.set_defaults(func=_cmd_health)

    agent_logs = subparsers.add_parser(
        "agent-logs", help="Show the last log lines of an agent's replicas, as JSON"
    )
    agent_logs.add_argument("name", help="An agent's name or a replica's ID")
    agent_logs.add_argument(
        "--tail", default="all", help="Lines per replica: a number or `all`"
    )
    agent_logs.set_defaults(func=_cmd_agent_logs)

    job_worker_parser = subparsers.add_parser(
        "job-worker",
        help="Run the CanyonOS API's jobs from a queue folder, on Kubernetes",
    )
    job_worker_parser.add_argument(
        "--queue", required=True, help="The folder the API puts its job requests in"
    )
    job_worker_parser.set_defaults(func=_cmd_job_worker)

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        sys.exit(1)

    args.func(args)


if __name__ == "__main__":
    main()
