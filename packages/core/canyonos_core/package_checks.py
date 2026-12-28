# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The packages each agent's image installs, checked before anything is built.

`check_packages` reads each agent's `requirements` and the code its entrypoint
imports, and reports what would otherwise surface only as a failed build or a
replica that won't start: a pin below what the CanyonOS runtime needs, agents of a
toy bundle asking for different versions of one package, Bedrock calls from an
image that can't import boto3, a git requirement that can move, a GPU package on
an agent with no GPU, and an import no requirement installs.

With `compile_packages`, it also has uv resolve each agent's packages for its
image's Python on Linux x86_64 and arm64 from ready-built wheels alone, as
`canyonos validate --packages` asks. That reads the package index, so it needs the
network, but it builds and installs nothing.
"""

import ast
import os
import re
import shutil
import subprocess
import sys
import tempfile
from itertools import combinations
from typing import NamedTuple

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from canyonos_core.schema import CONFIG_PATH
from canyonos_core.stub_generator import (
    BASE_AGENT_REQUIREMENTS,
    platform_overrides,
    tested_caps,
    workflow_python_version,
    too_new_requirements,
    too_old_requirements,
)
from canyonos_shared.agent_image import FLAT_FILES
from canyonos_shared.uv_version import UV_VERSION

# The Linux machines agent images run on, as uv names them. The images are Debian's
# python:<version>-slim, with glibc 2.41, so wheels up to manylinux_2_40 install.
LINUX_PLATFORMS = {
    "x86_64": "x86_64-manylinux_2_40",
    "arm64": "aarch64-manylinux_2_40",
}
# How long one uv command may take to fetch what it reads.
UV_TIMEOUT = 300

# Packages built for GPUs, which an agent with no `resources.gpu` runs on the CPU.
GPU_PACKAGES = ("torch", "tensorflow")

# boto3's client names for Bedrock's APIs, and litellm's prefix for Bedrock models.
BEDROCK_STRINGS = ("bedrock-runtime", "bedrock-agent-runtime")
BEDROCK_MODEL_PREFIX = "bedrock/"
# Packages that install boto3, which the LLM gateway in an image needs to take its
# Bedrock calls, with the extra that does it, or None for the package itself.
BOTO3_PACKAGES = {
    "boto3": None,
    "langchain-aws": None,
    "strands-agents": None,
    "pydantic-ai": None,
    "pydantic-ai-slim": "bedrock",
    "anthropic": "bedrock",
    "llama-index-llms-bedrock": None,
    "llama-index-llms-bedrock-converse": None,
    "amazon-bedrock-haystack": None,
}

# Modules every agent image has without a requirement: the runtime CanyonOS copies in,
# the generated gRPC modules, and the base packages, by the name each imports as.
IMAGE_MODULES = frozenset(
    {
        *(os.path.splitext(name)[0] for name in FLAT_FILES),
        "canyonos_core",
        "canyonos_shared",
        "local_controller_pb2",
        "local_controller_pb2_grpc",
    }
)

# Import names that differ from the packages that install them, by the import's
# dotted name or its start. Any other import is looked up as its own name, then with
# each dotted part joined by `-`: `google.cloud.storage` is `google-cloud-storage`.
# A package named for any dotted start of an import also installs it:
# `azure-storage-blob` installs `azure.storage.blob`.
IMPORT_PACKAGES = {
    "PIL": ("pillow",),
    "cv2": (
        "opencv-python",
        "opencv-python-headless",
        "opencv-contrib-python",
        "opencv-contrib-python-headless",
    ),
    "sklearn": ("scikit-learn",),
    "skimage": ("scikit-image",),
    "yaml": ("pyyaml",),
    "bs4": ("beautifulsoup4",),
    "dotenv": ("python-dotenv",),
    "dateutil": ("python-dateutil",),
    "jwt": ("pyjwt",),
    "jose": ("python-jose",),
    "docx": ("python-docx",),
    "pptx": ("python-pptx",),
    "fitz": ("pymupdf",),
    "pdfminer": ("pdfminer.six",),
    "Crypto": ("pycryptodome",),
    "Cryptodome": ("pycryptodomex",),
    "OpenSSL": ("pyopenssl",),
    "nacl": ("pynacl",),
    "git": ("gitpython",),
    "github": ("pygithub",),
    "gitlab": ("python-gitlab",),
    "magic": ("python-magic",),
    "multipart": ("python-multipart",),
    "slugify": ("python-slugify",),
    "attr": ("attrs",),
    "dns": ("dnspython",),
    "socks": ("pysocks",),
    "serial": ("pyserial",),
    "zmq": ("pyzmq",),
    "MySQLdb": ("mysqlclient",),
    "psycopg2": ("psycopg2", "psycopg2-binary"),
    "bson": ("pymongo",),
    "kafka": ("kafka-python",),
    "faiss": ("faiss-cpu", "faiss-gpu"),
    "tensorflow": ("tensorflow", "tensorflow-cpu"),
    "umap": ("umap-learn",),
    "Bio": ("biopython",),
    "talib": ("ta-lib",),
    "telegram": ("python-telegram-bot",),
    "websocket": ("websocket-client",),
    "socketio": ("python-socketio",),
    "speech_recognition": ("speechrecognition",),
    "googleapiclient": ("google-api-python-client",),
    "vertexai": ("google-cloud-aiplatform",),
    "agents": ("openai-agents",),
    "haystack": ("haystack-ai",),
    "whisper": ("openai-whisper",),
    "llama_cpp": ("llama-cpp-python",),
    "tavily": ("tavily-python",),
    "weaviate": ("weaviate-client",),
    "pinecone": ("pinecone", "pinecone-client"),
    "finnhub": ("finnhub-python",),
    "pkg_resources": ("setuptools",),
    "opentelemetry": ("opentelemetry-api", "opentelemetry-sdk"),
    "grpc": ("grpcio",),
    "google.protobuf": ("protobuf",),
    "google.oauth2": ("google-auth",),
}

# Namespaces whose subpackages are packages of their own: `google.genai` is
# `google-genai`, `llama_index.llms.openai` is `llama-index-llms-openai`.
NAMESPACE_PACKAGES = frozenset(
    {
        "google",
        "google.cloud",
        "azure",
        "azure.ai",
        "azure.keyvault",
        "azure.mgmt",
        "azure.search",
        "azure.storage",
        "llama_index",
        "llama_index.llms",
        "llama_index.embeddings",
        "llama_index.vector_stores",
        "llama_index.readers",
        "llama_index.tools",
    }
)

_GIT_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# The package in uv's explanation of a failed resolve, e.g. `Because numpy==1.24.0 has
# no usable wheels` or `has no wheels with a matching Python ABI tag`.
_NO_WHEELS = re.compile(r"(\S+) has no (?:usable )?wheels")


def check_packages(report, root, workflow, toy=False, compile_packages=False):
    """Add to `report` what the packages of each agent of `workflow`, the parsed config
    of the workflow folder `root`, would do in its image. `toy` when the workflow group
    runs in toy mode, which installs all of a workflow's agents' packages together;
    `compile_packages` to also resolve them with uv, which needs the network."""
    config_path = os.path.join(root, CONFIG_PATH)
    local_modules = _local_modules(root, workflow.agents)
    for agent_spec in workflow.agents:
        _check_requirements(report, config_path, agent_spec)
        # In this agent's image every other agent's entrypoint is a generated stub.
        stubs = {
            os.path.join(root, other.entrypoint)
            for other in workflow.agents
            if other.entrypoint != agent_spec.entrypoint
        }
        imports, bedrock = _imports(
            root, agent_spec.entrypoint, local_modules, seen=stubs
        )
        _check_bedrock(report, agent_spec, bedrock)
        _check_missing(report, agent_spec, imports)
    if toy:
        _check_toy_clashes(report, config_path, workflow.agents)
    if compile_packages:
        _check_wheels(report, root, config_path, workflow.agents, toy)


# ------------------------------------------------------------------ #
#  Requirements                                                        #
# ------------------------------------------------------------------ #


def _requirement_line(agent_spec, index):
    lines = agent_spec.requirement_lines
    return lines[index] if index < len(lines) else 0


def _names(agent_spec):
    """The canonical name of each package the agent's image installs by name: its
    requirements' and the base packages'."""
    return {
        canonicalize_name(Requirement(requirement).name)
        for requirement in (*BASE_AGENT_REQUIREMENTS, *agent_spec.requirements)
    }


def _check_requirements(report, config_path, agent_spec):
    """Each requirement on its own: pins the runtime can't run on or wasn't tested on,
    a git ref that can move, and a GPU package on an agent with no GPU."""
    for index, requirement in enumerate(agent_spec.requirements):
        line = _requirement_line(agent_spec, index)
        for asked, supported in too_old_requirements([requirement]):
            report.add(
                "CANYON-REQUIREMENT-FLOOR",
                config_path,
                line,
                f"`{agent_spec.name}` requires `{asked}`, but CanyonOS only supports "
                f"`{supported}`",
                "The CanyonOS runtime in every agent image needs at least that "
                f"version, so the image build would fail. Allow `{supported}`.",
            )
        for asked, tested in too_new_requirements([requirement]):
            report.warn(
                "CANYON-REQUIREMENT-UNTESTED",
                config_path,
                line,
                f"`{agent_spec.name}` requires `{asked}`, but CanyonOS has only "
                f"tested `{tested}`",
                "The image installs it, but the CanyonOS runtime in it has not run "
                "on that version, so it may not work.",
            )
        parsed = Requirement(requirement)
        if parsed.url and parsed.url.startswith("git+"):
            ref = _git_ref(parsed.url)
            if ref is None or not _GIT_SHA.fullmatch(ref):
                report.warn(
                    "CANYON-REQUIREMENT-GIT",
                    config_path,
                    line,
                    f"`{agent_spec.name}` installs `{parsed.name}` from git at "
                    + (f"`{ref}`" if ref else "its default branch")
                    + ", not at a commit",
                    "A branch or tag can move, so two builds of the same workflow "
                    "can install different code. Pin the full commit SHA: "
                    f"`{parsed.name} @ git+https://<repository>@<40-character SHA>`.",
                )
        if (
            canonicalize_name(parsed.name) in GPU_PACKAGES
            and not agent_spec.resources.gpu
        ):
            report.warn(
                "CANYON-REQUIREMENT-GPU",
                config_path,
                line,
                f"`{agent_spec.name}` installs `{parsed.name}` but asks for no GPU",
                "Without `resources.gpu` its replicas get no GPU, so "
                f"`{parsed.name}` runs on the CPU. Set `resources.gpu` to the number "
                "of GPUs it needs.",
            )


def _git_ref(url):
    """The branch, tag or commit a `git+` URL asks for, or None for the default branch."""
    path = url.split("://", 1)[-1].split("#", 1)[0]
    # The `@` of `git@host` is in the host part, before the first `/`.
    _, _, path = path.partition("/")
    return path.rpartition("@")[2] if "@" in path else None


def _exact_versions(requirement):
    """The versions an `==` or `===` pin of `requirement` names, without wildcards."""
    versions = []
    for specifier in requirement.specifier:
        if specifier.operator in ("==", "===") and not specifier.version.endswith(".*"):
            try:
                versions.append(Version(specifier.version))
            except InvalidVersion:
                continue
    return versions


def _clash(first, second):
    """Whether no one version of a package satisfies both requirements: two URLs, or
    a version one pins that the other rules out."""
    if first.url or second.url:
        return bool(first.url and second.url and first.url != second.url)
    return any(
        not other.specifier.contains(version, prereleases=True)
        for pinned, other in ((first, second), (second, first))
        for version in _exact_versions(pinned)
    )


def _check_toy_clashes(report, config_path, agent_specs):
    """In toy mode a workflow's agents share one replica, so their requirements
    install together: two agents asking for different versions of one package fail it."""
    by_package = {}
    for agent_spec in agent_specs:
        for index, requirement in enumerate(agent_spec.requirements):
            parsed = Requirement(requirement)
            # A marker can keep both from applying at once.
            if parsed.marker is None:
                by_package.setdefault(canonicalize_name(parsed.name), []).append(
                    (agent_spec, index, parsed)
                )
    for asks in by_package.values():
        for first, second in combinations(asks, 2):
            if first[0] is second[0] or not _clash(first[2], second[2]):
                continue
            report.add(
                "CANYON-REQUIREMENT-TOY",
                config_path,
                _requirement_line(second[0], second[1]),
                f"`{second[0].name}` requires `{second[2]}`, but `{first[0].name}` "
                f"requires `{first[2]}`",
                "In toy mode a workflow's agents run in one replica, which installs "
                "all their requirements together, so it fails to start. Ask for the "
                "same version in each agent.",
            )
            break


# ------------------------------------------------------------------ #
#  What the agent's code imports                                       #
# ------------------------------------------------------------------ #


class _Import(NamedTuple):
    """An import of a module that is not the workflow's own: the dotted module it
    loads, and where."""

    module: str
    path: str
    line: int


def _tree(path):
    """The parsed file at `path`, or None when it can't be read or parsed."""
    try:
        with open(path, "rb") as handle:
            return ast.parse(handle.read(), filename=path)
    except (OSError, SyntaxError, ValueError):
        return None


def _local_modules(root, agent_specs):
    """The top-level names the workflow's own files import as: what sits at its root,
    and each agent's stub, which the image also copies there under its basename."""
    names = {os.path.splitext(os.path.basename(a.entrypoint))[0] for a in agent_specs}
    for entry in os.listdir(root):
        if entry.endswith(".py") or os.path.isdir(os.path.join(root, entry)):
            names.add(os.path.splitext(entry)[0])
    return names


def _module_file(root, parts):
    """The workflow file the dotted module `parts` is, or None."""
    base = os.path.join(root, *parts)
    for candidate in (base + ".py", os.path.join(base, "__init__.py")):
        # The image copy follows no symlink, so a linked file never reaches it.
        if os.path.isfile(candidate) and not os.path.islink(candidate):
            return candidate
    return None


def _guarded(node):
    """Whether an import inside `node`, an `if` or a `try`, may fail without harm:
    under `if TYPE_CHECKING:`, or in a `try` that catches ImportError."""
    if isinstance(node, ast.If):
        test = node.test
        return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
            isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
        )
    for handler in node.handlers:
        caught = handler.type
        names = caught.elts if isinstance(caught, ast.Tuple) else [caught]
        for name in names:
            if name is None or (
                isinstance(name, ast.Name)
                and name.id
                in ("ImportError", "ModuleNotFoundError", "Exception", "BaseException")
            ):
                return True
    return False


def _statements(tree):
    """Every import statement and string constant in `tree`, in no set order, leaving
    out the imports whose failure the code expects."""
    pending = [(tree, False)]
    while pending:
        node, guarded = pending.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if not guarded:
                yield node
        elif isinstance(node, ast.Constant):
            yield node
        elif isinstance(node, ast.Try) or type(node).__name__ == "TryStar":
            body_guarded = guarded or _guarded(node)
            pending += [(child, body_guarded) for child in node.body]
            pending += [
                (child, guarded)
                for child in (*node.handlers, *node.orelse, *node.finalbody)
            ]
        elif isinstance(node, ast.If) and _guarded(node):
            pending += [(child, True) for child in node.body]
            pending += [(child, guarded) for child in (node.test, *node.orelse)]
        else:
            pending += [(child, guarded) for child in ast.iter_child_nodes(node)]


def _loaded_modules(root, path, node):
    """`(parts, names)` for each module an import statement loads: its dotted parts,
    from the workflow root for a relative import, and the names it takes from it."""
    if isinstance(node, ast.Import):
        return [(alias.name.split("."), []) for alias in node.names]
    parts = node.module.split(".") if node.module else []
    if node.level:
        package = os.path.dirname(os.path.relpath(path, root))
        base = package.split(os.sep) if package else []
        parts = base[: len(base) - node.level + 1] + parts
    names = [alias.name for alias in node.names if alias.name != "*"]
    # `from google.cloud import storage` loads the distribution `storage` names.
    if ".".join(parts) in NAMESPACE_PACKAGES:
        return [([*parts, name], []) for name in names]
    return [(parts, names)]


def _imports(root, entrypoint, local_modules, seen):
    """`(imports, bedrock)` for the code the agent at `entrypoint` runs, its own file
    and the workflow files it imports, apart from those in `seen`: each `_Import` of a
    module the workflow doesn't have, and the first sign of a Bedrock call found, as
    (what, path, line), or None."""
    imports = []
    bedrock = None
    seen = {os.path.normpath(path) for path in seen}
    pending = [os.path.join(root, entrypoint)]
    while pending:
        path = os.path.normpath(pending.pop())
        tree = None if path in seen else _tree(path)
        seen.add(path)
        if tree is None:
            continue
        for node in _statements(tree):
            if isinstance(node, ast.Constant):
                value = node.value
                if bedrock is None and isinstance(value, str):
                    if value in BEDROCK_STRINGS or value.startswith(
                        BEDROCK_MODEL_PREFIX
                    ):
                        bedrock = (f'"{value}"', path, node.lineno)
                continue
            for parts, names in _loaded_modules(root, path, node):
                if not parts:
                    continue
                relative = isinstance(node, ast.ImportFrom) and node.level > 0
                if relative or parts[0] in local_modules:
                    pending += filter(
                        None,
                        [
                            *(
                                _module_file(root, parts[:n])
                                for n in range(1, len(parts) + 1)
                            ),
                            *(_module_file(root, [*parts, name]) for name in names),
                        ],
                    )
                    continue
                if parts[0] in sys.stdlib_module_names or parts[0] in IMAGE_MODULES:
                    continue
                imports.append(_Import(".".join(parts), path, node.lineno))
                named = [*parts, *names]
                if bedrock is None and any("bedrock" in n.lower() for n in named):
                    bedrock = (f"`{'.'.join(named)}`", path, node.lineno)
    return imports, bedrock


def _packages_for(module):
    """The canonical names of the packages that may install the dotted `module`, the
    one to suggest first."""
    parts = module.split(".")
    for length in range(len(parts), 0, -1):
        known = IMPORT_PACKAGES.get(".".join(parts[:length]))
        if known:
            return [canonicalize_name(package) for package in known]
    # A namespace package's distribution is named after its part below the namespace.
    length = 1
    while ".".join(parts[:length]) in NAMESPACE_PACKAGES and length < len(parts):
        length += 1
    return [canonicalize_name("-".join(parts[:length]))]


def _named_for(module):
    """The canonical name of a package named for each dotted start of `module`, which
    installs it: `azure.storage.blob` is installed by `azure-storage-blob`, and by
    `azure-storage` or `azure`."""
    parts = module.split(".")
    return {
        canonicalize_name("-".join(parts[:length]))
        for length in range(1, len(parts) + 1)
    }


def _check_bedrock(report, agent_spec, bedrock):
    """Bedrock calls reach the LLM gateway only from an image that can import boto3."""
    if bedrock is None:
        return
    for requirement in agent_spec.requirements:
        parsed = Requirement(requirement)
        name = canonicalize_name(parsed.name)
        if name in BOTO3_PACKAGES and (
            BOTO3_PACKAGES[name] is None or BOTO3_PACKAGES[name] in parsed.extras
        ):
            return
    what, path, line = bedrock
    report.add(
        "CANYON-REQUIREMENT-BEDROCK",
        path,
        line,
        f"`{agent_spec.name}` calls Bedrock ({what}), but its `requirements` don't "
        "install `boto3`",
        "The LLM gateway in an agent's image takes Bedrock calls only when the app "
        "can import boto3, so every Bedrock call from this agent fails. Add `boto3` "
        "to its `requirements`.",
    )


def _check_missing(report, agent_spec, imports):
    """An import no requirement installs fails when the replica starts, unless a
    requirement happens to bring its package in."""
    installed = _names(agent_spec)
    reported = set()
    for found in sorted(imports, key=lambda i: (i.path, i.line)):
        packages = _packages_for(found.module)
        if packages[0] in reported or installed.intersection(
            {*packages, *_named_for(found.module)}
        ):
            continue
        reported.add(packages[0])
        report.warn(
            "CANYON-REQUIREMENT-IMPORT",
            found.path,
            found.line,
            f"`{agent_spec.name}` imports `{found.module}`, which no package in its "
            "`requirements` is named for",
            "The image installs only the agent's `requirements` and what they depend "
            "on, so unless one of them brings it in, the import fails when the "
            f"replica starts. Add `{packages[0]}` to its `requirements`.",
        )


# ------------------------------------------------------------------ #
#  Wheels (`canyonos validate --packages`)                             #
# ------------------------------------------------------------------ #


def _uv(scratch):
    """A uv to run: this machine's, else the build's own version installed into
    `scratch`, as in the core image, which has none."""
    found = shutil.which("uv")
    if found:
        return found
    target = os.path.join(scratch, "uv")
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--quiet",
            "--disable-pip-version-check",
            "--no-cache-dir",
            "--target",
            target,
            f"uv=={UV_VERSION}",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=UV_TIMEOUT,
    )
    return os.path.join(target, "bin", "uv")


def _compile(uv, scratch, requirements, python_version, platform):
    """uv's lines when it can't resolve `requirements` the way the image build
    installs them, for `python_version` on `platform`, from wheels alone; [] when it
    can. A requirement given as a URL is left out: only building it could check it."""
    requirements = [r for r in requirements if Requirement(r).url is None]
    inputs = {
        "requirements.txt": [*BASE_AGENT_REQUIREMENTS, *requirements],
        "overrides.txt": platform_overrides(requirements),
        "tested.txt": [
            f"{name}{cap}" for name, cap in tested_caps(requirements).items()
        ],
    }
    for name, lines in inputs.items():
        with open(os.path.join(scratch, name), "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    argv = [
        uv,
        "pip",
        "compile",
        os.path.join(scratch, "requirements.txt"),
        "--overrides",
        os.path.join(scratch, "overrides.txt"),
        "--constraints",
        os.path.join(scratch, "tested.txt"),
        "--python-version",
        python_version,
        "--python-platform",
        platform,
        "--only-binary",
        ":all:",
        "--no-header",
        "--quiet",
        # Its own cache, so nothing it fetches stays on this machine.
        "--cache-dir",
        os.path.join(scratch, "cache"),
    ]
    environment = {**os.environ, "UV_PYTHON_DOWNLOADS": "never", "NO_COLOR": "1"}
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=UV_TIMEOUT,
            env=environment,
        )
    except subprocess.TimeoutExpired:
        return [f"uv did not finish within {UV_TIMEOUT}s."]
    if result.returncode == 0:
        return []
    lines = [line.strip() for line in result.stderr.splitlines() if line.strip()]
    return lines or [f"uv exited with code {result.returncode}."]


def _check_wheels(report, root, config_path, agent_specs, toy):
    """Each agent's packages, or in toy mode each workflow's, resolved for its image's
    Python on Linux x86_64 and arm64 from ready-built wheels: what the image build
    would otherwise have to compile, with no compiler in the image."""
    if not agent_specs:
        return
    try:
        python_version = workflow_python_version(root)
    except RuntimeError as error:
        report.add(
            "CANYON-PACKAGES",
            os.path.join(root, ".python-version"),
            1,
            str(error),
            "The image build picks its Python from this file and fails the same way.",
        )
        return
    if toy:
        units = [
            (
                "the toy bundle of " + ", ".join(f"`{a.name}`" for a in agent_specs),
                [r for a in agent_specs for r in a.requirements],
                agent_specs[0],
            )
        ]
    else:
        units = [(f"`{a.name}`", list(a.requirements), a) for a in agent_specs]
    with tempfile.TemporaryDirectory(prefix="canyonos-packages-") as scratch:
        try:
            uv = _uv(scratch)
        except (OSError, subprocess.SubprocessError) as error:
            detail = getattr(error, "stderr", None) or str(error)
            report.add(
                "CANYON-PACKAGES",
                config_path,
                0,
                "the package check could not run: there is no uv here, and "
                f"installing uv {UV_VERSION} to run it failed",
                detail.strip().splitlines()[-1] if detail.strip() else str(error),
            )
            return
        for name, requirements, agent_spec in units:
            failed = {}
            for arch, platform in LINUX_PLATFORMS.items():
                lines = _compile(uv, scratch, requirements, python_version, platform)
                if lines:
                    failed[arch] = lines
            if failed:
                _report_unresolved(
                    report,
                    config_path,
                    _requirement_line(agent_spec, 0),
                    name,
                    python_version,
                    failed,
                )


def _report_unresolved(report, config_path, line, name, python_version, failed):
    where = f"Python {python_version} on Linux {' and '.join(failed)}"
    lines = next(iter(failed.values()))
    detail = " ".join(lines)
    no_wheels = _NO_WHEELS.search(detail)
    if no_wheels:
        summary = (
            f"{name[:1].upper()}{name[1:]} needs `{no_wheels[1]}`, which has no "
            f"build for {where}"
        )
        mechanism = (
            "The image build would have to compile it from source, with no compiler "
            "or system libraries in the image to do it. Add a `.python-version` for "
            "a Python it has builds for, or use a package with ready-built wheels. "
        )
    else:
        summary = f"uv can't resolve the requirements of {name} for {where}"
        mechanism = "The image build resolves them the same way. "
    report.add(
        "CANYON-PACKAGES", config_path, line, summary, mechanism + "uv: " + detail
    )
