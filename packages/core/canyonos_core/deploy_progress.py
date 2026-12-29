# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Read a deploy's output lines into its progress: the phase it is in, the steps it
finished, and why it failed. `run-deploy` writes it to the Global Controller
container's progress file. The deploy logs each line read here with its constant."""

import re
import threading
import time
from collections import deque

from canyonos_shared.agent_image import AGENT_START_ERROR

_TRACEBACK = "Traceback (most recent call last):"

# Substrings of a fatal deploy line; not `WARNING:`, which most runs log harmlessly.
_ERROR_MARKERS = (
    "ERROR:",
    "CRITICAL:",
    _TRACEBACK,
    "ERROR: failed to solve",
    "process did not complete successfully",
)

# The global controller and the reconciler bracket each failed container's log with
# these (`dump_container_log`). What sits between them is another process's output
# quoted verbatim -- its own ERROR lines and tracebacks -- so `_ERROR_MARKERS`
# must not be applied to it: the deploy's verdict belongs to the summary that
# follows the block, not to a line the block is quoting.
CONTAINER_LOG_BEGIN = "--- begin container log: %s (%s:%s) status=%s ---"
CONTAINER_LOG_END = "--- end container log: %s ---"

# Starts each line a venv build step prints, which is never the deploy's own verdict.
VENV_BUILD_OUTPUT = "venv build: "
# The deploy's verdict when a build step failed.
BUILD_FAILED = "Could not build the agent images; the build output above says why."

COMPILING_PROTO = "Compiling gRPC proto: %s"
GENERATING_STUB = "Generating stub: %s -> %s"
GENERATING_CONTEXT = "Generating Docker context for '%s'"
NO_IMAGES = "No Docker images to build."
BUILDING_IMAGES = "Building %d Docker image(s) via %s."
BUILD_COMPLETE = "Build complete."
DEPLOYING = "Deploying %s"
REMOVING_STALE = "Checking for stale containers from previous runs..."
REDIS_READY = "Redis ready on %d machine(s); %d owned by this controller."
WAITING_FOR_REPLICAS = "Waiting for %d replica(s) to become healthy (timeout=%ds)..."
REPLICA_READY = "Controller %s (%s) is ready."
# The global controller logs this once, when the workflow is up.
WORKFLOW_UP = "Global controller started, polling every %ds..."

# The global controller's verdict when a replica never came up; the log above says why.
READINESS_FAILED = "failed to become healthy"
# Its verdict when a replica's launch failed, e.g. an EC2 replica that never answered.
LAUNCH_FAILED = "could not start:"

# What the global controller logs of an agent that is slow to start, and once it has.
STILL_STARTING = "Agent %s is still starting after %ds."
SLOW_STARTED = "Agent %s took %ds to start."

# What the deploy process logs after a SIGHUP or SIGUSR1, and once the reload is done.
RELOADING = "Received %s, reloading config..."
RELOADED = "Config reloaded."
RELOAD_FAILED = "Reload failed: %s"

# uv's explanation of a failed install, `error: No solution found ...` and its `cause:`
# and `hint:` lines, and the `error:` line the install command prints for a package
# that needs another version of a package CanyonOS forces.
_UV_DETAIL = re.compile(r"(?:error|cause|hint): .*")
# The same inside a buildx step, e.g. `#22 0.419 error: No solution found`.
_STEP_DETAIL = re.compile(rf"#(\d+) [\d.]+\s+({_UV_DETAIL.pattern})")
# Any output line of a buildx step, e.g. `#22 0.419 Resolved 5 packages in 1.2s`.
_STEP_OUTPUT = re.compile(r"#(\d+) [\d.]+ ?(.*)")
# The output lines of a step kept to explain its failure; a package build's own
# output can run long, but what names the cause sits near its end.
_KEPT_STEP_LINES = 400

# uv building a package from source, which it does only when no wheel fits, and
# failing: `error: Failed to build `numpy==1.24.0``.
_SOURCE_BUILD_FAILED = re.compile(r"Failed to build `([^`]+)`")
# The Python the image installs into: `Using Python 3.12.8 environment at: /usr/local`.
_IMAGE_PYTHON = re.compile(r"Using Python (3\.\d+)")
# What a package's build says when a system library it compiles against is missing:
# its header, its config tool, its pkg-config name, or the library the linker wants.
_MISSING_LIBRARY = (
    re.compile(r"fatal error: ([\w./+-]+\.h): No such file or directory"),
    re.compile(r"\b([\w.+-]+[-_]config)(?: executable)?:? not found"),
    re.compile(r"Package '?([\w.+-]+)'? was not found in the pkg-config search path"),
    re.compile(r"cannot find -l([\w.+-]+)"),
)
# Packages whose ready-built variant carries the system library they build against.
_PREBUILT_VARIANTS = {
    "psycopg2": "psycopg2-binary",
    "opencv-python": "opencv-python-headless",
    "opencv-contrib-python": "opencv-contrib-python-headless",
}

# A buildx step opening (`#22 [agent 5/9] RUN ...`) and closing (`#22 DONE 0.3s`).
_STEP_OPEN = re.compile(r"#(\d+) (\[[^\]]+\] .+)")
_STEP_CLOSE = re.compile(r"#(\d+) (?:DONE|CACHED|ERROR|CANCELED)\b")

# The last line of a Python traceback, e.g. `RuntimeError: boom`.
_EXCEPTION_LINE = re.compile(
    r"[A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt)\b(?::.*)?"
)

# How many slow agents the progress line names.
_SLOW_AGENTS_NAMED = 3

# Strict, so buildx's `ERROR: failed to solve: ...` is not read as a log line.
_LOG_LINE = re.compile(r"[A-Z]+:[^\s:]+:(.*)")


def _log_message(line):
    """The message of a `LEVEL:logger:message` line, or "" for anything else."""
    log = _LOG_LINE.match(line)
    return log.group(1) if log else ""


def _match(log_format, message):
    """Match a message logged with `log_format`; each group is one of its values."""
    pattern = re.escape(log_format).replace("%d", r"(\d+)").replace("%s", "(.*)")
    return re.fullmatch(pattern, message)


# (log format, spinner message, completed message); a None message is skipped.
_PHASES = (
    (GENERATING_STUB, "Generating stubs and Docker contexts...", None),
    (COMPILING_PROTO, "Generating stubs and Docker contexts...", None),
    (GENERATING_CONTEXT, "Generating stubs and Docker contexts...", None),
    (NO_IMAGES, None, "No images to build"),
    (BUILD_COMPLETE, None, "Build complete"),
    (DEPLOYING, "Starting deploy...", None),
    (REMOVING_STALE, "Removing stale containers...", None),
    (REDIS_READY, None, "Redis ready"),
)


class PhaseTracker:
    """Turns the deploy's log lines into the few events worth showing; `parse_line()`
    returns (spinner_message, completed_message, is_error), any of which may be None."""

    def __init__(self):
        self.spinner = None
        self.replicas_total = 0
        self.replicas_ready = set()
        self.slow_agents = []
        self.open_steps = {}
        # The controller starts while images build; its steps must not hide the build.
        self.building = False
        self.in_container_log = False
        self.step_details = {}
        self.step_lines = {}
        self.venv_build_error = []
        self.venv_build_output = deque(maxlen=20)
        # (agent, its error) from each quoted container log.
        self.agent_errors = []
        self._quoted_agent = None
        self._quoted_error = None
        self._quoted_details = []
        self._quoted_exception = None
        self._quoted_start_error = None

    def _agent_progress(self):
        if not self.replicas_total:
            return "Starting agents..."
        progress = (
            f"Starting agents ({len(self.replicas_ready)}/{self.replicas_total} ready)"
        )
        if self.slow_agents:
            progress += (
                f", waiting for {', '.join(self.slow_agents[:_SLOW_AGENTS_NAMED])}"
            )
            if len(self.slow_agents) > _SLOW_AGENTS_NAMED:
                progress += f" and {len(self.slow_agents) - _SLOW_AGENTS_NAMED} more"
        return f"{progress}..."

    def parse_line(self, line):
        """Read one deploy log line and return the progress message `canyonos deploy`
        should show in the terminal for it, if any."""
        message = _log_message(line)
        begin = _match(CONTAINER_LOG_BEGIN, message)
        if begin:
            self.in_container_log = True
            self._open_quote(begin.group(1))
            return None, None, False
        if _match(CONTAINER_LOG_END, message):
            self.in_container_log = False
            self._close_quote()
            return None, None, False
        if self.in_container_log:
            self._quote(message.strip())
            return None, None, False

        detail = _STEP_DETAIL.match(line)
        if detail:
            self.step_details.setdefault(detail.group(1), []).append(detail.group(2))
        self._keep_step_line(line)

        if any(marker in line for marker in _ERROR_MARKERS):
            return None, None, True

        opened = _STEP_OPEN.match(line)
        if opened:
            self.open_steps.setdefault(opened.group(1), (opened.group(2), time.time()))
        closed = _STEP_CLOSE.match(line)
        if closed:
            self.open_steps.pop(closed.group(1), None)
        if message == BUILD_COMPLETE:
            self.open_steps.clear()
            self.step_lines.clear()
            self.building = False

        count = _match(BUILDING_IMAGES, message)
        if count:
            self.building = True
            self.spinner = f"Building {count.group(1)} images..."
            return self.spinner, None, False

        replicas = _match(WAITING_FOR_REPLICAS, message)
        if replicas:
            self.replicas_total = int(replicas.group(1))
            self.spinner = self._agent_progress()
            return self.spinner, None, False

        # Matched on the published address, since the name repeats across an agent's replicas.
        ready = _match(REPLICA_READY, message)
        if ready:
            self.replicas_ready.add(ready.groups())
            self.spinner = self._agent_progress()
            return self.spinner, None, False

        slow = _match(STILL_STARTING, message)
        if slow:
            self.slow_agents.append(slow.group(1))
            self.spinner = self._agent_progress()
            return self.spinner, None, False
        started = _match(SLOW_STARTED, message)
        if started:
            agent, seconds = started.groups()
            self.slow_agents = [a for a in self.slow_agents if a != agent]
            self.spinner = self._agent_progress()
            return self.spinner, f"{agent} took {seconds}s to start", False

        for log_format, spinner, done in _PHASES:
            if _match(log_format, message):
                if spinner and spinner != self.spinner and not self.building:
                    self.spinner = spinner
                    return spinner, done, False
                return None, done, False

        return None, None, False

    def _keep_step_line(self, line):
        output = _STEP_OUTPUT.match(line)
        if output:
            kept = self.step_lines.setdefault(
                output.group(1), deque(maxlen=_KEPT_STEP_LINES)
            )
            kept.append(output.group(2).strip())

    def oldest_open_step(self):
        """The buildx step running longest, as (name, wall-clock start), or None."""
        return min(self.open_steps.values(), key=lambda step: step[1], default=None)

    def _open_quote(self, agent_name):
        self._quoted_agent = agent_name
        self._quoted_error = None
        self._quoted_details = []
        self._quoted_exception = None
        self._quoted_start_error = None

    def _quote(self, payload):
        """Note what one line of a quoted container log says went wrong: an agent's start
        error, a logged error, uv's lines from a toy bundle's install at start, or an
        exception."""
        if payload.startswith(AGENT_START_ERROR):
            self._quoted_start_error = payload[len(AGENT_START_ERROR) :]
        elif payload.startswith("ERROR:") and self._quoted_error is None:
            self._quoted_error = _log_message(payload) or payload
        elif _UV_DETAIL.fullmatch(payload):
            self._quoted_details.append(payload)
        elif _EXCEPTION_LINE.fullmatch(payload):
            self._quoted_exception = payload

    def _close_quote(self):
        error = self._quoted_start_error
        if error is None:
            quoted = (
                self._quoted_error
                or "\n".join(self._quoted_details)
                or self._quoted_exception
            )
            if quoted:
                error = f"{self._quoted_agent}: {quoted}"
        if error and (self._quoted_agent, error) not in self.agent_errors:
            self.agent_errors.append((self._quoted_agent, error))

    def read_venv_build_output(self, line):
        """Keep uv's latest `error:` line, and the last lines printed since."""
        if line.startswith("error:"):
            self.venv_build_error = [line]
            self.venv_build_output.clear()
        else:
            self.venv_build_output.append(line)

    def explain_build_failure(self):
        """uv's `error:` line and the last lines the failed venv build step printed;
        BUILD_FAILED when no venv was built."""
        lines = [*self.venv_build_error, *self.venv_build_output]
        return "\n".join(lines) or BUILD_FAILED

    def explain_failure(self, trigger, after):
        """Why the deploy failed, for the Root Cause line: a build step by uv's lines,
        after a sentence on a package it could not build from source, an agent that never
        came up by each distinct error in its replicas' container logs, a traceback by its
        last line in `after`, and any other line by itself, without its log prefix."""
        if BUILD_FAILED in trigger:
            return self.explain_build_failure()
        # Any line of a step can fail the deploy, a package build's traceback too,
        # and the step goes on printing after it.
        step = re.match(r"#(\d+) ", trigger)
        if step:
            number = step.group(1)
            lines = [*self.step_lines.get(number, ())]
            details = [*self.step_details.get(number, ())]
            for line in after:
                output = _STEP_OUTPUT.match(line)
                if output and output.group(1) == number:
                    lines.append(output.group(2).strip())
                detail = _STEP_DETAIL.match(line)
                if detail and detail.group(1) == number:
                    details.append(detail.group(2))
            explained = _explain_package_build(lines)
            if explained or details:
                return "\n".join([explained, *details] if explained else details)
        if READINESS_FAILED in trigger or LAUNCH_FAILED in trigger:
            verdict_words = (_log_message(trigger) or trigger).split()
            errors = [
                error for agent, error in self.agent_errors if agent in verdict_words
            ]
            if errors:
                return "\n".join(errors)
        if _TRACEBACK in trigger:
            for line in after:
                if _EXCEPTION_LINE.fullmatch(line.rstrip()):
                    return line.rstrip()
        return (_log_message(trigger) or trigger).strip()


def _explain_package_build(lines):
    """Say in a sentence why the agent's packages failed to install, from uv's output
    `lines`, when it had to build one from source and that failed: a system library
    the image lacks, or no ready-built wheel for its Python on Linux. None otherwise."""
    text = "\n".join(lines)
    failed = _SOURCE_BUILD_FAILED.search(text)
    if not failed:
        return None
    package = failed.group(1)
    name = re.split(r"[\s=<>!~;@\[]", package, maxsplit=1)[0].lower().replace("_", "-")
    for pattern in _MISSING_LIBRARY:
        missing = pattern.search(text)
        if missing:
            variant = _PREBUILT_VARIANTS.get(name)
            instead = (
                f"Use `{variant}` instead, which has it built in."
                if variant
                else "Use the package's `-binary` or `-headless` variant if it has "
                "one, or a package with ready-built wheels."
            )
            return (
                f"Building `{package}` needs `{missing.group(1)}`, from a system "
                f"library the agent image doesn't have. {instead}"
            )
    python = _IMAGE_PYTHON.search(text)
    version = f"Python {python.group(1)}" if python else "this Python"
    return (
        f"`{package}` has no build for {version} on Linux, and the image can't "
        "compile it. Add `.python-version` or use a package with ready-built wheels."
    )


_KEPT_LINES = 20_000


class DeployProgress:
    """One deploy as its runner sees it: its process, recent output lines, phase, and
    last reload's outcome. A reader thread feeds it each line the process prints, then
    calls `finish` once it exits."""

    def __init__(self, process, deployed):
        self.process = process
        self.tracker = PhaseTracker()
        self.phase = "starting"
        self.message = None
        self.steps = []
        self.error = None
        self.error_code = None
        self.root_cause = None
        self.reload = None
        self.reloading = False
        # Counts the reloads answered, so a caller that sent a SIGHUP sees its answer.
        self.reload_seq = 0
        self.deployed = deployed
        self.lines = deque(maxlen=_KEPT_LINES)
        # Every line added so far, including those `lines` no longer keeps.
        self.line_count = 0
        # Wall-clock seconds of the last line, so another process can tell idle time.
        self.last_output = None
        self.stopping = False
        self.finished = False
        # Held while the fields change; notified on each new line and on finish.
        self.changed = threading.Condition()
        self._trigger = None
        self._after = []

    def add_line(self, line):
        """Record one output line and apply it to the phase and reload outcome."""
        with self.changed:
            self.lines.append(line)
            self.line_count += 1
            self.last_output = time.time()
            self._apply(line)
            self.changed.notify_all()

    def _apply(self, line):
        message = _log_message(line)
        if message.startswith(VENV_BUILD_OUTPUT):
            self.tracker.read_venv_build_output(message[len(VENV_BUILD_OUTPUT) :])
            return
        reload_failed = _match(RELOAD_FAILED, message)
        if _match(RELOADING, message):
            self.tracker, self.message = PhaseTracker(), None
            self.reloading = True
        elif message == RELOADED:
            self._answer_reload({"ok": True, "error": None})
        elif reload_failed:
            error = self.tracker.explain_failure(reload_failed.group(1), [])
            self._answer_reload({"ok": False, "error": error})

        if self._trigger is not None:
            self._after.append(line)
            self.root_cause = self.tracker.explain_failure(self._trigger, self._after)
            return
        if self.phase != "starting" and not self.reloading:
            return
        spinner, done, is_error = self.tracker.parse_line(line)
        if is_error and not self.reloading:
            self.phase, self.error, self._trigger = "failed", "Deploy failed.", line
            self.error_code = "deploy_failed"
            self.root_cause = self.tracker.explain_failure(line, self._after)
            return
        if done:
            self.steps.append(done)
        # A reload has a message only while it waits for agents; the API has one for its build.
        if spinner and (not self.reloading or self.tracker.replicas_total):
            self.message = spinner
        if _match(WORKFLOW_UP, message):
            self.phase, self.message = "up", None
            self.steps.append("Workflow ready")

    def _answer_reload(self, reload):
        self.reload = reload
        self.reload_seq += 1
        self.reloading = False

    def finish(self, returncode):
        """Settle the phase once the deploy process has exited with `returncode`."""
        with self.changed:
            if self.stopping and self.phase != "failed":
                self.phase = "stopped"
            elif self.phase == "starting":
                self.phase = "failed"
                self.error = "The deploy stopped before the workflow came up."
                self.error_code = "deploy_stopped_early"
            elif self.phase == "up":
                self.phase = "failed"
                self.error = f"The Global Controller exited with code {returncode}."
                self.error_code = "controller_exited"
            self.finished = True
            self.changed.notify_all()
