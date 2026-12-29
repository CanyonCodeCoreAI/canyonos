# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Check that a value the CLI, core and agent images share is written once, in
canyonos_shared, and that each value written in two places, where no import can share
it, is still the same in both. Run by `bun run copied-values:check`, part of `bun run
check`.

Python, TypeScript, Go, shell and YAML cannot import each other, and the usage API
ships apart from the CLI, so some values stay copied. Each pair below names a value by
its file and its name, never by line, and the check fails when the two differ or a name
is gone. A list, tuple or set equals another holding the same items, in any order, and
a dict's keys stand for it beside one.

How a name is found in each kind of file:

- Python: a module-level `NAME = value`. The value may use the module's own earlier
  names and those it imports from core or canyonos_shared, in f-strings too, products
  such as `24 * 3600`, `|` between two sets, and frozenset(), set(), tuple() or list().
- TypeScript: `const NAME = value;`, exported or not, with a number, a product of
  numbers, a string, or an array of them.
- Go: `NAME = value` (a const, alone or in a block), with a number, a product of
  numbers or a string, or `var NAME = []string{...}`.
- Shell: `NAME="value"`, or `NAME="${OVERRIDE:-value}"`, whose default is the value.
- YAML: a dotted path of keys, `*` for every key or list item at that level; every
  value it reaches must be the same.
- Dockerfile: a stage's image, `FROM image AS NAME`.
- pyproject.toml: the version a `[project]` dependency is pinned to, `NAME==version`.

Values two artifacts can both import belong in canyonos_shared
(packages/core/shared), not here, and the check fails on any copy no pair covers:

- the CLI or core writes a canyonos_shared string as a literal, or has a function with
  the body of one of its functions: import it instead;
- two module-level functions in core have the same body, whatever their parameters are
  called, and it uses one of them: keep one and import it, from canyonos_shared when a
  flat module needs it;
- the CLI, core's flat modules (agent_image.FLAT_SOURCES) and the rest of core each
  write the same string as a module-level constant: move it into canyonos_shared;
- the TypeScript or Go of the CanyonOS API, the dashboard, the usage API or the
  operator writes a canyonos_shared string: name it, and pair it below;
- that TypeScript or Go gives a constant the name and value of a number in core or
  canyonos_shared, such as `MaxObjectName` for MAX_OBJECT_NAME: pair it below, or rename
  it when it is another limit.

It reads only the files those packages ship: not tests, which pin values on purpose,
nor YAML, shell or JSON. A string under four characters, a plain lowercase word such
as "agent" or "docker", or a string in COINCIDENCES can match by chance, so it never
counts as a copy.
"""

import ast
import json
import math
import re
import subprocess
import sys
import tomllib
from copy import deepcopy
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent

CLI = "packages/cli/canyonos"
CORE = "packages/core/canyonos_core"
SHARED = "packages/core/shared/canyonos_shared"
USAGE_API = "packages/cli-usage-api/src"
API = "packages/api/src/modules"
OPERATOR = "packages/operator/internal"
WORKFLOWS = ".github/workflows"

# (file, name, file, name): the value under the first name must equal the second's.
PAIRS = [
    # The CLI's targets, a literal `bun run interfaces:check` reads, and core's.
    (f"{SHARED}/targets.py", "TARGETS", f"{CLI}/targets/__init__.py", "TARGETS"),
    # The CLI and the usage API, which ship apart.
    (f"{CLI}/feedback.py", "MAX_MESSAGE_LENGTH",
     f"{USAGE_API}/feedback.contract.ts", "MAX_FEEDBACK_MESSAGE_LENGTH"),
    (f"{CLI}/usage/delivery.py", "MAX_EVENTS_PER_REQUEST",
     f"{USAGE_API}/usage.contract.ts", "MAX_EVENTS_PER_BATCH"),
    (f"{CLI}/usage/outbox.py", "REPORTED_COMMANDS",
     f"{USAGE_API}/usage.contract.ts", "REPORTED_COMMANDS"),
    # The CLI's labels on a Global Controller container, which the CanyonOS API finds it by.
    (f"{CLI}/workflow_group.py", "ROLE_LABEL", f"{API}/registry/registry.network.ts", "ROLE_LABEL"),
    (f"{CLI}/workflow_group.py", "GC_ROLE", f"{API}/registry/registry.network.ts", "CONTROLLER_ROLE"),
    (f"{CLI}/workflow_group.py", "WORKFLOW_GROUP_LABEL",
     f"{API}/registry/registry.network.ts", "WORKFLOW_GROUP_LABEL"),
    # What core writes and the CanyonOS API reads.
    (f"{SHARED}/failure_codes.py", "FAILURE_CODES", f"{API}/requests/requests.types.ts", "FAILURE_CODES"),
    (f"{SHARED}/failure_codes.py", "SEND_FAILED", f"{API}/runtime/runtime.requests.ts", "SEND_FAILED"),
    (f"{SHARED}/failure_codes.py", "INPUT_TOO_LARGE",
     f"{API}/runtime/runtime.requests.ts", "INPUT_TOO_LARGE"),
    (f"{SHARED}/endpoint.py", "IDENTITY_KEY",
     f"{API}/registry/registry.contract.ts", "CONTROLLER_IDENTITY_KEY"),
    (f"{SHARED}/routing.py", "ROUTING_UP_KEY", f"{API}/registry/registry.contract.ts", "UP_AGENTS_KEY"),
    (f"{SHARED}/routing.py", "ROUTING_REPLICAS_KEY",
     f"{API}/registry/registry.contract.ts", "ROUTING_REPLICAS_KEY"),
    (f"{SHARED}/routing.py", "ROUTING_ADDRESSES_KEY",
     f"{API}/runtime/runtime.contract.ts", "ROUTING_ADDRESSES_KEY"),
    (f"{SHARED}/redis_keys.py", "COMPLETED_REQUESTS_KEY",
     f"{API}/runtime/runtime.contract.ts", "COMPLETED_REQUESTS_KEY"),
    *(
        (f"{SHARED}/redis_keys.py", name, f"{API}/registry/registry.contract.ts", name)
        for name in (
            "LLMS_CONFIG_KEY",
            "ON_MAX_COST_KEY",
            "PROMPTS_CONFIG_KEY",
            "SCALING_CONFIG_KEY",
        )
    ),
    (f"{CORE}/endpoint/__init__.py", "FINISHING_KEY",
     f"{API}/runtime/runtime.contract.ts", "FINISHING_KEY"),
    (f"{CORE}/controller/utils/otel_writer.py", "OUTPUT_SOURCE",
     f"{API}/telemetry/telemetry.contract.ts", "REPLICA_OUTPUT_SOURCE"),
    (f"{SHARED}/agent_image.py", "AGENT_START_ERROR",
     f"{API}/workflow-groups/workflow-groups.kubernetes.ts", "AGENT_START_ERROR"),
    (f"{CORE}/controller/scaling.py", "METRICS", f"{API}/scaling/scaling.types.ts", "SCALING_METRICS"),
    (f"{CORE}/controller/scaling.py", "MIN_REPLICAS_FLOOR",
     f"{API}/scaling/scaling.types.ts", "MIN_REPLICAS_FLOOR"),
    *(
        (f"{CORE}/controller/governance.py", name, f"{API}/governance/governance.types.ts", name)
        for name in (
            "REVIEW_TIMEOUT_DEFAULT_SECONDS",
            "REVIEW_TIMEOUT_MIN_SECONDS",
            "REVIEW_TIMEOUT_MAX_SECONDS",
            "REVIEWERS_MAX_LENGTH",
        )
    ),
    # The workflow group's Docker label and config file, which the CanyonOS API finds and
    # writes too.
    (f"{SHARED}/docker_names.py", "PROJECT_LABEL",
     f"{API}/workflow-groups/workflow-groups.controller.ts", "PROJECT_LABEL"),
    (f"{SHARED}/workflow_files.py", "WORKFLOW_GROUP_CONFIG",
     f"{API}/workflow-groups/workflow-groups.apply.ts", "WORKFLOW_GROUP_CONFIG"),
    (f"{SHARED}/workflow_files.py", "WORKFLOW_GROUP_CONFIG",
     f"{API}/workflow-groups/workflow-groups.kubernetes.ts", "WORKFLOW_GROUP_CONFIG"),
    # Where the API finds the Redis it reads at start, which the CLI sets on venv.
    *(
        (f"{SHARED}/redis_address.py", name, f"{API}/core/env.ts", name)
        for name in ("REDIS_HOST_ENV", "REDIS_PORT_ENV", "DEFAULT_REDIS_PORT")
    ),
    # What the operator hands core's pods, and the Redis keys it writes for them.
    (f"{SHARED}/auth.py", "API_KEY_HASH_ENV", f"{OPERATOR}/builders/auth.go", "EnvAPIKeyHash"),
    (f"{SHARED}/internal_tls.py", "CA_CERT_ENV", f"{OPERATOR}/builders/tls.go", "envTLSCACert"),
    (f"{SHARED}/internal_tls.py", "CERT_ENV", f"{OPERATOR}/builders/tls.go", "envTLSCert"),
    (f"{SHARED}/internal_tls.py", "KEY_ENV", f"{OPERATOR}/builders/tls.go", "envTLSKey"),
    (f"{SHARED}/routing.py", "ROUTING_ADDRESSES_KEY", f"{OPERATOR}/redisstate/redisstate.go", "AddressesKey"),
    (f"{SHARED}/routing.py", "ROUTING_STATEFUL_KEY", f"{OPERATOR}/redisstate/redisstate.go", "StatefulKey"),
    (f"{SHARED}/routing.py", "ROUTING_REPLICAS_KEY", f"{OPERATOR}/redisstate/redisstate.go", "ReplicasKey"),
    (f"{SHARED}/routing.py", "AGENTS_SET_KEY", f"{OPERATOR}/redisstate/redisstate.go", "AgentsKey"),
    (f"{SHARED}/routing.py", "ROUTING_UP_KEY", f"{OPERATOR}/redisstate/redisstate.go", "UpKey"),
    (f"{SHARED}/docker_names.py", "DOCKER_PROJECT_ENV", f"{OPERATOR}/builders/build.go", "envDockerProject"),
    (f"{SHARED}/redis_address.py", "REDIS_HOST_ENV", f"{OPERATOR}/builders/gc.go", "envRedisHost"),
    (f"{SHARED}/redis_address.py", "REDIS_PORT_ENV", f"{OPERATOR}/builders/gc.go", "envRedisPort"),
    (f"{SHARED}/redis_address.py", "DEFAULT_REDIS_PORT", f"{OPERATOR}/builders/redis.go", "RedisPort"),
    (f"{SHARED}/redis_users.py", "USERNAME_ENV", f"{OPERATOR}/builders/gc.go", "envRedisUsername"),
    (f"{SHARED}/redis_users.py", "PASSWORD_ENV", f"{OPERATOR}/builders/gc.go", "envRedisPassword"),
    (f"{CORE}/controller/utils/internal_tls.py", "REDIS_TLS_ENV", f"{OPERATOR}/builders/gc.go", "envRedisTLS"),
    (f"{CORE}/controller/utils/container_names.py", "CONTAINER_PORT",
     f"{OPERATOR}/redisstate/redisstate.go", "ReplicaPort"),
    # The CA bundle variables the operator points at the LLM proxy's bundle, and the
    # names their .env values reach a replica under, which the proxy reads.
    (f"{CORE}/llm_gateway/hooks.py", "CA_BUNDLE_ENVS", f"{OPERATOR}/builders/agent.go", "caBundleEnvs"),
    (f"{CORE}/llm_gateway/hooks.py", "APP_CA_BUNDLE_ENV_PREFIX",
     f"{OPERATOR}/builders/agent.go", "appCABundleEnvPrefix"),
    # The Redis users the Docker target and the operator both have, and where the
    # Global Controller holds their passwords, which the CanyonOS API reads.
    (f"{SHARED}/redis_users.py", "CONTROLLER", f"{OPERATOR}/builders/redis_acl.go", "RedisUserController"),
    (f"{SHARED}/redis_users.py", "AGENT", f"{OPERATOR}/builders/redis_acl.go", "RedisUserAgent"),
    (f"{SHARED}/redis_users.py", "DASHBOARD", f"{OPERATOR}/builders/redis_acl.go", "RedisUserDashboard"),
    # The keys an agent may write, and may only read.
    (f"{CORE}/controller/utils/redis_users.py", "AGENT_WRITE_KEYS",
     f"{OPERATOR}/builders/redis_acl.go", "redisAgentWriteKeys"),
    (f"{CORE}/controller/utils/redis_users.py", "AGENT_READ_KEYS",
     f"{OPERATOR}/builders/redis_acl.go", "redisAgentReadKeys"),
    (f"{SHARED}/redis_users.py", "LOGIN_DIR", f"{API}/registry/registry.network.ts", "REDIS_LOGIN_DIR"),
    # The one uv: the one the CLI bundles, the agent base image's and the kind E2E's.
    (f"{SHARED}/uv_version.py", "UV_VERSION", "scripts/kind/e2e.sh", "UV_VERSION"),
    (f"{SHARED}/uv_version.py", "UV_VERSION", "packages/cli/pyproject.toml", "uv"),
    (f"{SHARED}/uv_version.py", "UV_IMAGE", f"{CORE}/agent_base/Dockerfile", "uv"),
    # Tool versions and images the CLI runs, as CI and the kind scripts run them.
    (f"{CLI}/tools.py", "HELM_VERSION", f"{WORKFLOWS}/operator.yml", "jobs.chart.env.HELM_VERSION"),
    (f"{CLI}/tools.py", "HELM_VERSION", f"{WORKFLOWS}/release.yml", "jobs.chart.env.HELM_VERSION"),
    (f"{CLI}/kubernetes_local.py", "HELM_IMAGE", f"{WORKFLOWS}/operator.yml", "jobs.chart.container"),
    (f"{CLI}/kubernetes_local.py", "HELM_IMAGE", f"{WORKFLOWS}/release.yml", "jobs.chart.container"),
    (f"{CLI}/kubernetes_local.py", "HELM_IMAGE", "scripts/kind/operator.sh", "HELM_IMAGE"),
    (f"{CLI}/kubernetes_local.py", "HELM_IMAGE", "scripts/kind/chart-e2e.sh", "HELM_IMAGE"),
    (f"{CLI}/kubernetes_local.py", "NODE_IMAGE", "scripts/kind/up.sh", "NODE_IMAGE"),
    (f"{CLI}/kubernetes_local.py", "REGISTRY_IMAGE", "scripts/kind/up.sh", "REGISTRY_IMAGE"),
    (f"{CLI}/kubernetes_local.py", "REGISTRY_NAME", "scripts/kind/up.sh", "REGISTRY_NAME"),
    (f"{CLI}/kubernetes_local.py", "REGISTRY_PORT", "scripts/kind/up.sh", "REGISTRY_PORT"),
    (f"{CLI}/kubernetes_local.py", "CALICO_VERSION", "scripts/kind/up.sh", "CALICO_VERSION"),
    (f"{CLI}/kubernetes_local.py", "METRICS_SERVER_VERSION", "scripts/kind/up.sh", "METRICS_SERVER_VERSION"),
    # The Pythons agent images run, as CI builds and tests them.
    (f"{CORE}/stub_generator.py", "IMAGE_PYTHON_VERSIONS",
     f"{WORKFLOWS}/agent-base.yml", "jobs.publish.strategy.matrix.python"),
    (f"{CORE}/stub_generator.py", "IMAGE_PYTHON_VERSIONS",
     f"{WORKFLOWS}/e2e.yml", "jobs.python.strategy.matrix.python"),
    # Limits core shares with the CanyonOS API or the operator.
    (f"{CORE}/controller/utils/grpc_options.py", "MAX_MESSAGE_BYTES",
     f"{API}/runtime/runtime.grpc.ts", "MAX_MESSAGE_BYTES"),
    (f"{CORE}/controller/governance.py", "DEFAULT_MAX_INPUT_BYTES",
     f"{API}/runtime/runtime.requests.ts", "DEFAULT_MAX_INPUT_BYTES"),
    (f"{CORE}/controller/utils/redis_client.py", "REQUEST_KEY_TTL_SECONDS",
     f"{API}/runtime/runtime.requests.ts", "REQUEST_KEY_TTL_SECONDS"),
    (f"{CORE}/controller/utils/redis_memory.py", "REFUSE_RATIO",
     f"{API}/runtime/runtime.requests.ts", "REFUSE_RATIO"),
    (f"{CORE}/kubernetes/receiver.py", "MAX_UPLOAD_BYTES",
     f"{API}/workflow-groups/workflow-groups.routes.ts", "MAX_UPLOAD_BYTES"),
    (f"{CORE}/controller_status.py", "UNKNOWN_AGENT_EXIT_CODE",
     f"{API}/workflow-groups/workflow-groups.docker.ts", "UNKNOWN_AGENT_EXIT_CODE"),
    (f"{CORE}/controller_status.py", "UNKNOWN_AGENT_EXIT_CODE",
     f"{API}/workflow-groups/workflow-groups.venv.ts", "UNKNOWN_AGENT_EXIT_CODE"),
    (f"{CORE}/kubernetes/names.py", "MAX_OBJECT_NAME",
     f"{OPERATOR}/builders/names.go", "MaxObjectName"),
    # The folders CanyonOS writes at a workflow's root, which the convert skill refuses in
    # an import root.
    (f"{CORE}/stub_generator.py", "ROOT_SKIPPED_DIRS",
     "skills/converting-to-canyonos/prepare.py", "RESERVED_NAMES"),
]  # fmt: skip


class Missing(Exception):
    """The name is not in the file, or not in a form this check reads."""


# ---- Python ------------------------------------------------------------------------

_COLLECTIONS = {"frozenset": frozenset, "set": set, "tuple": tuple, "list": list}
_PACKAGES = {"canyonos_core": CORE, "canyonos_shared": SHARED}


def _python_value(node, names):
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name) and node.id in names:
        return names[node.id]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
        return _python_value(node.left, names) * _python_value(node.right, names)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        items = [_python_value(item, names) for item in node.elts]
        return {ast.Tuple: tuple, ast.List: list, ast.Set: set}[type(node)](items)
    if isinstance(node, ast.Dict) and None not in node.keys:
        return {
            _python_value(key, names): _python_value(value, names)
            for key, value in zip(node.keys, node.values)
        }
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in _COLLECTIONS
        and len(node.args) == 1
        and not node.keywords
    ):
        return _COLLECTIONS[node.func.id](_python_value(node.args[0], names))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        left = _python_value(node.left, names)
        right = _python_value(node.right, names)
        if isinstance(left, (set, frozenset)) and isinstance(right, (set, frozenset)):
            return left | right
    if isinstance(node, ast.JoinedStr):
        parts = []
        for part in node.values:
            if isinstance(part, ast.FormattedValue):
                if part.conversion != -1 or part.format_spec is not None:
                    raise ValueError(ast.unparse(node))
                part = part.value
            parts.append(str(_python_value(part, names)))
        return "".join(parts)
    raise ValueError(ast.unparse(node))


def python_values(text, imported=()):
    names = dict(imported)
    for statement in ast.parse(text).body:
        if isinstance(statement, ast.Assign):
            targets, value = statement.targets, statement.value
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            targets, value = [statement.target], statement.value
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                try:
                    names[target.id] = _python_value(value, names)
                except ValueError:
                    names.pop(target.id, None)
    return names


def _imported_values(text):
    """The values a module imports by name from core or canyonos_shared."""
    names = {}
    for statement in ast.parse(text).body:
        if not isinstance(statement, ast.ImportFrom) or not statement.module:
            continue
        package, *parts = statement.module.split(".")
        file = ROOT.joinpath(_PACKAGES.get(package, ""), *parts).with_suffix(".py")
        if package in _PACKAGES and file.is_file():
            values = python_values(file.read_text(encoding="utf-8"))
            for alias in statement.names:
                if alias.name in values:
                    names[alias.asname or alias.name] = values[alias.name]
    return names


def python_value(text, name):
    names = python_values(text, _imported_values(text))
    if name not in names:
        raise Missing
    return names[name]


# ---- TypeScript and Go --------------------------------------------------------------

_TOKEN = re.compile(
    r"""\s*(?:(?P<comment>//[^\n]*|/\*.*?\*/)|(?P<string>'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")"""
    r"""|(?P<number>-?\d[\d_]*(?:\.\d+)?)|(?P<punct>[\[\],])|(?P<other>\S+))""",
    re.S,
)


# A number, or a product of numbers, written in TypeScript or Go.
_NUMBER = r"[\d_.]+(?:\s*\*\s*[\d_.]+)*"


def _literal(source):
    """A number, a product of numbers, a string or an array of them, written in
    TypeScript or Go."""
    if "*" in source and re.fullmatch(_NUMBER, source):
        return math.prod(_literal(factor) for factor in source.split("*"))
    items, stack = [], [[]]
    for match in _TOKEN.finditer(source):
        kind = match.lastgroup
        token = match.group(kind)
        if kind == "comment":
            continue
        if kind == "string":
            body = token[1:-1]
            if token[0] == "'":
                body = body.replace('\\"', '"').replace('"', '\\"').replace("\\'", "'")
            stack[-1].append(json.loads(f'"{body}"'))
        elif kind == "number":
            number = token.replace("_", "")
            stack[-1].append(float(number) if "." in number else int(number))
        elif token == "[":
            stack.append([])
        elif token == "]":
            done = stack.pop()
            stack[-1].append(done)
        elif token == ",":
            continue
        else:
            raise ValueError(token)
    items = stack[0]
    if len(stack) != 1 or len(items) != 1:
        raise ValueError(source)
    return items[0]


def typescript_value(text, name):
    match = re.search(
        rf"^(?:export\s+)?const\s+{re.escape(name)}\b(?:\s*:[^=]+)?\s*=\s*(.*?);",
        text,
        re.M | re.S,
    )
    if not match:
        raise Missing
    source = re.sub(r"\s+as\s+const\s*$", "", match.group(1).strip())
    return _literal(source)


def go_value(text, name):
    slices = re.findall(
        rf"^\s*(?:var\s+)?{re.escape(name)}\s*=\s*\[\]string\{{(.*?)\}}",
        text,
        re.M | re.S,
    )
    if len(slices) > 1:
        raise ValueError(f"{name} is set more than once")
    if slices:
        return _literal(f"[{slices[0]}]")
    found = {
        match.group(1).strip()
        for match in re.finditer(
            rf"^\s*(?:const\s+)?{re.escape(name)}\s*=\s*(.+?)\s*(?://.*)?$", text, re.M
        )
    }
    if not found:
        raise Missing
    if len(found) > 1:
        raise ValueError(f"{name} is set more than once: {', '.join(sorted(found))}")
    return _literal(found.pop())


# ---- Shell and YAML -----------------------------------------------------------------


def shell_value(text, name):
    match = re.search(rf"^{re.escape(name)}=(.*)$", text, re.M)
    if not match:
        raise Missing
    value = match.group(1).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1]
    default = re.fullmatch(r"\$\{\w+:-(.*)\}", value)
    return default.group(1) if default else value


def _yaml_find(node, keys):
    if not keys:
        yield node
        return
    key, rest = keys[0], keys[1:]
    if isinstance(node, dict):
        children = node.values() if key == "*" else [node[key]] if key in node else []
    elif isinstance(node, list) and key == "*":
        children = node
    else:
        children = []
    for child in children:
        yield from _yaml_find(child, rest)


def yaml_value(text, path):
    found = []
    for value in _yaml_find(yaml.safe_load(text), path.split(".")):
        if value not in found:
            found.append(value)
    if not found:
        raise Missing
    if len(found) > 1:
        raise ValueError(f"{path} holds different values: {found}")
    return found[0]


# ---- Dockerfile and pyproject.toml ---------------------------------------------------


def dockerfile_value(text, name):
    match = re.search(
        rf"^FROM\s+(?:--\S+\s+)*(\S+)\s+AS\s+{re.escape(name)}\s*$", text, re.M | re.I
    )
    if not match:
        raise Missing
    return match.group(1)


def pyproject_value(text, name):
    for requirement in tomllib.loads(text).get("project", {}).get("dependencies", []):
        match = re.fullmatch(
            rf"{re.escape(name)}\s*==\s*([^\s;]+)\s*(?:;.*)?", requirement
        )
        if match:
            return match.group(1)
    raise Missing


# By file name, else by suffix.
READERS = {
    "Dockerfile": dockerfile_value,
    "pyproject.toml": pyproject_value,
    ".py": python_value,
    ".ts": typescript_value,
    ".go": go_value,
    ".sh": shell_value,
    ".yml": yaml_value,
    ".yaml": yaml_value,
}


def read(path, name):
    """The value of `name` in the file at `path`, relative to the repository."""
    file = ROOT / path
    if not file.is_file():
        raise Missing
    reader = READERS.get(file.name) or READERS[file.suffix]
    return reader(file.read_text(encoding="utf-8"), name)


_COLLECTIONS_READ = (list, tuple, set, frozenset)


def _keys_beside_collection(left, right):
    """A dict compared with a list, tuple or set stands for its keys."""
    if isinstance(left, dict) and isinstance(right, _COLLECTIONS_READ):
        left = tuple(left)
    if isinstance(right, dict) and isinstance(left, _COLLECTIONS_READ):
        right = tuple(right)
    return left, right


def _same(left, right):
    left, right = _keys_beside_collection(left, right)
    if isinstance(left, _COLLECTIONS_READ) and isinstance(right, _COLLECTIONS_READ):
        return set(left) == set(right)
    if isinstance(left, str) != isinstance(right, str):
        return str(left) == str(right)
    return left == right


def _shown(value):
    if isinstance(value, (set, frozenset)):
        value = sorted(value)
    return repr(value)


# ---- Copies no pair covers ----------------------------------------------------------

CLI_SOURCES = (f"{CLI}/", "packages/cli/utils/", "packages/cli/cli.py")
CORE_SOURCES = (f"{CORE}/",)
OTHER_SOURCES = (
    "packages/api/src/",
    "packages/web/src/",
    f"{USAGE_API}/",
    "packages/operator/",
)
NOT_READ = re.compile(
    r"(^|/)(tests?|__tests__|testdata)/|_test\.go$|\.(test|spec)\.tsx?$"
    # Generated from the CanyonOS API's OpenAPI, whose source the pairs check.
    rf"|^{CLI}/sdk/"
)
# Strings other files hold for reasons of their own: the region the default AMI is in is
# also AWS's default region, which the CLI and the LLM gateway fall back to.
COINCIDENCES = {"us-east-1"}


def _counts(value):
    """Whether a string is too particular to match by chance: four characters or more,
    not a plain lowercase word such as "agent", and not in COINCIDENCES."""
    return (
        isinstance(value, str)
        and len(value) >= 4
        and not re.fullmatch(r"[a-z]+", value)
        and value not in COINCIDENCES
    )


def _strings(value):
    """Every string in a value read by READERS, inside collections and dicts too."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.items():
            yield from _strings(item)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            yield from _strings(item)


def _python_strings(tree):
    """Each string literal in a parsed module but its docstrings, with its line."""
    docstrings = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
        ):
            yield node.lineno, node.value


def _python_constants(tree):
    """Each module-level `NAME = "string"`, with its line."""
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            targets = statement.targets
        elif isinstance(statement, ast.AnnAssign):
            targets = [statement.target]
        else:
            continue
        if isinstance(statement.value, ast.Constant):
            for target in targets:
                if isinstance(target, ast.Name):
                    yield statement.lineno, target.id, statement.value.value


def _function_bodies(nodes):
    """Each function in `nodes` as (line, name, body, whether the body uses a parameter).
    The body has no docstring and its parameters are numbered in the order it uses them,
    dumped so equal code compares equal."""
    for node in nodes:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = node.body
        if ast.get_docstring(node) is not None:
            body = body[1:]
        if not body:
            continue
        module = deepcopy(ast.Module(body, []))
        parameters = {
            arg.arg for arg in ast.walk(node.args) if isinstance(arg, ast.arg)
        }
        numbered = {}
        for child in ast.walk(module):
            field = {ast.Name: "id", ast.arg: "arg"}.get(type(child))
            name = field and getattr(child, field)
            if name in parameters:
                setattr(child, field, numbered.setdefault(name, f"${len(numbered)}"))
        yield node.lineno, node.name, ast.dump(module), bool(numbered)


_SOURCE_STRING = re.compile(
    r"""//[^\n]*|/\*.*?\*/|(?P<quote>["'`])(?P<body>(?:\\.|(?!(?P=quote))[^\\])*)(?P=quote)""",
    re.S,
)


def _source_strings(text):
    """Each string literal in TypeScript or Go, outside comments, with its line."""
    for match in _SOURCE_STRING.finditer(text):
        if match.group("quote"):
            yield text.count("\n", 0, match.start()) + 1, match.group("body")


# A top-level constant set to a number; Go's may be inside a const block.
_SOURCE_NUMBERS = {
    ".ts": rf"^(?:export\s+)?const\s+(\w+)(?:\s*:[^=\n]+)?\s*=\s*({_NUMBER})\s*;",
    ".go": rf"^\s*(?:const\s+)?(\w+)\s*=\s*({_NUMBER})\s*(?://.*)?$",
}


def _source_numbers(path, text):
    """Each constant set to a number in TypeScript or Go, with its line and value."""
    pattern = _SOURCE_NUMBERS[".go" if path.endswith(".go") else ".ts"]
    for match in re.finditer(pattern, text, re.M):
        line = text.count("\n", 0, match.start(1)) + 1
        yield line, match.group(1), _literal(match.group(2))


def _source_files(prefixes):
    """The files under `prefixes` git tracks or would add, but those NOT_READ matches."""
    listed = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "-z", "--cached", "--others",
         "--exclude-standard", "--", *prefixes],
        capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    return sorted(
        path
        for path in set(listed.split("\0"))
        if path and not NOT_READ.search(path) and (ROOT / path).is_file()
    )


def unpaired_copies(paired):
    """Every copy of a canyonos_shared value or function, of a function in core, of a
    constant the CLI and core both write, or of a number core names, that no pair covers.
    `paired` holds the strings each file's pairs read there."""
    shared_values, shared_bodies, numbers = {}, {}, {}
    for file in sorted((ROOT / SHARED).glob("*.py")):
        text = file.read_text(encoding="utf-8")
        for name, value in python_values(text).items():
            if type(value) in (int, float):
                numbers.setdefault((name, value), f"{SHARED}/{file.name}")
            for string in _strings(value):
                if _counts(string):
                    shared_values.setdefault(string, f"{file.stem}.{name}")
        for _, name, body, _ in _function_bodies(ast.walk(ast.parse(text))):
            shared_bodies.setdefault(body, f"{file.stem}.{name}")
    flat_sources = python_value(
        (ROOT / SHARED / "agent_image.py").read_text(encoding="utf-8"), "FLAT_SOURCES"
    )
    flat_files = {f"{CORE}/{'/'.join(parts)}" for parts in flat_sources.values()}

    failures, constants, core_bodies = [], {}, {}
    for path in _source_files(CLI_SOURCES + CORE_SOURCES):
        if not path.endswith(".py"):
            continue
        text = (ROOT / path).read_text(encoding="utf-8")
        tree = ast.parse(text)
        if path.startswith(CORE_SOURCES):
            for name, value in python_values(text).items():
                if type(value) in (int, float):
                    numbers.setdefault((name, value), path)
            for line, name, body, uses_parameter in _function_bodies(tree.body):
                if uses_parameter and body not in shared_bodies:
                    core_bodies.setdefault(body, []).append(f"{path}:{line} {name}")
        for line, string in _python_strings(tree):
            if string in shared_values and string not in paired.get(path, ()):
                failures.append(
                    f"{path}:{line}: {string!r} is canyonos_shared's "
                    f"{shared_values[string]}: import it rather than write it again"
                )
        for line, name, body, _ in _function_bodies(ast.walk(tree)):
            if body in shared_bodies:
                failures.append(
                    f"{path}:{line}: {name} has the body of canyonos_shared's "
                    f"{shared_bodies[body]}: import that instead"
                )
        if path.startswith(CLI_SOURCES):
            group = "the CLI"
        elif path in flat_files:
            group = "core's flat modules"
        else:
            group = "core"
        for line, name, value in _python_constants(tree):
            if _counts(value) and value not in shared_values:
                constants.setdefault(value, {}).setdefault(group, []).append(
                    f"{path}:{line} {name}"
                )
    for value, groups in sorted(constants.items()):
        if len(groups) > 1:
            places = " and in ".join(
                f"{group} ({', '.join(found)})" for group, found in groups.items()
            )
            failures.append(
                f"{value!r} is a constant in {places}: put it in canyonos_shared and "
                "import it on both sides"
            )

    for places in core_bodies.values():
        if len(places) > 1:
            failures.append(
                f"{' and '.join(places)} have the same body: keep one and import it, "
                "from canyonos_shared when a flat module needs it"
            )

    paired_names = {pair[side : side + 2] for pair in PAIRS for side in (0, 2)}
    for path in _source_files(OTHER_SOURCES):
        if not path.endswith((".ts", ".tsx", ".go")):
            continue
        text = (ROOT / path).read_text(encoding="utf-8")
        for line, string in _source_strings(text):
            if string in shared_values and string not in paired.get(path, ()):
                failures.append(
                    f"{path}:{line}: {string!r} copies canyonos_shared's "
                    f"{shared_values[string]}: hold it in a constant, and pair that "
                    "with it in scripts/copied-values-check.py"
                )
        for line, name, value in _source_numbers(path, text):
            snake = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).upper()
            number = (snake, value)
            if number in numbers and (path, name) not in paired_names:
                failures.append(
                    f"{path}:{line}: {name} copies {snake} in {numbers[number]}: pair "
                    "them in scripts/copied-values-check.py, or rename it if it is "
                    "another limit"
                )
    return failures


def main():
    failures, paired = [], {}
    for left_path, left_name, right_path, right_name in PAIRS:
        values = []
        for path, name, copy in (
            (left_path, left_name, f"{right_path} {right_name}"),
            (right_path, right_name, f"{left_path} {left_name}"),
        ):
            try:
                values.append(read(path, name))
                paired.setdefault(path, set()).update(_strings(values[-1]))
            except Missing:
                failures.append(
                    f"{path}: no {name}, the copy of {copy}. Fix the pair in "
                    "scripts/copied-values-check.py, or remove it once one side "
                    "imports the other"
                )
            except ValueError as e:
                failures.append(f"{path}: cannot read {name}: {e}")
        if len(values) == 2 and not _same(*values):
            left, right = _keys_beside_collection(*values)
            if isinstance(left, _COLLECTIONS_READ) and isinstance(
                right, _COLLECTIONS_READ
            ):
                left, right = set(left) - set(right), set(right) - set(left)
                failures.append(
                    f"{left_path} {left_name} and {right_path} {right_name} differ: "
                    f"only the first has {_shown(left)}, only the second {_shown(right)}"
                )
                continue
            failures.append(
                f"{left_path} {left_name} = {_shown(left)}, but "
                f"{right_path} {right_name} = {_shown(right)}"
            )
    failures += unpaired_copies(paired)
    for failure in failures:
        print(failure, file=sys.stderr)
    if not failures:
        print(
            f"{len(PAIRS)} copied values match, and nothing else copies a value "
            "canyonos_shared holds or the CLI and core both need, or a function in core"
        )
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
