# Images and dependencies

How CanyonOS builds each agent's image: what it copies and installs, how imports resolve
inside it, and what `canyonos validate` checks first. Read it when an agent fails at
start with an import error or a missing file.

## What `/app` can import

Each image is built on the [Python version](#python-version) the workflow asks for,
copies its build context into `/app`, and starts `python local_controller.py` there, so
Python puts `/app` first on `sys.path`.
Nothing sets `PYTHONPATH` and nothing is installed from your source tree, so every
import resolves from `/app`:

| File in the image      | Imports as                                                    |
| ---------------------- | ------------------------------------------------------------- |
| `/app/tools.py`        | `import tools`                                                |
| `/app/pkg/__init__.py` | `import pkg`                                                  |
| `/app/src/agents/`     | `import src.agents`, including a folder without `__init__.py` |
| `/app/source/pkg/`     | `import source.pkg`, never `import pkg`                       |

The workflow root is the only import root. If your app imports `tools` from a `src/`
folder, make the workflow root a copy of `src/`, not of the repository; each
`entrypoint` is then relative to it. Code that imports both `tools` and `src.tools`
has no single root that serves both.

## Python version

Agent images run Python 3.13 by default, the newest most packages publish wheels
for. For another one, add a `.python-version` file with that version, such as `3.12`,
to the workflow root. `uv init`, `canyonos new-app` and `canyonos quickstart` write
one. CanyonOS tests 3.10 to 3.15. A patch version is ignored: `3.12.4` runs on the
same 3.12 as `3.12`.

The image has no compilers, so a package with no wheel for the agents' Python fails
the build. It does have the shared libraries `opencv-python` and `psycopg` load:
libGL, X11, GLib and libpq. libGL comes without Mesa's drivers, so a package that
draws with OpenGL finds none.

## What gets installed

Each image installs the platform's base list plus that agent entry's `requirements`,
and nothing else. [Per-image requirements](WORKFLOW_CONFIG.md#per-image-requirements)
lists the base packages, the version caps and the floors the build enforces.

- No image runs `pip install -e .` or reads `pyproject.toml` or your app's
  `requirements.txt`. A `pyproject.toml` in the copy is a plain file and puts nothing
  on `sys.path`.
- The generated `*_pb2.py` modules check the `protobuf` floor when imported, so the
  build forces that floor even past a requirement that asks for less.
- After the install, the build runs `uv pip check` and prints what conflicts. It fails
  when a package needs a `protobuf` outside the range the build installs, the forced
  floor up to the cap, and names that package, the version it needs and the range. Ask
  for a release of the package that allows the range. If it needs protobuf 7, list
  `protobuf>=7` yourself instead: that lifts the cap and only warns.
- The LLM Gateway runs from its own Python 3.12 environment in the image, so its pins
  never meet yours. It gets `boto3` only when your code can import it.

A wrong PyPI name, a missing distribution or a package with no build for the image's
Python on Linux fails the image build inside `canyonos deploy`. `canyonos validate
--packages` finds them before the build; see
[What `canyonos validate` checks](#what-canyonos-validate-checks).
On `target: docker` or `target: venv`, `deploy_mode: toy` builds no image: the same
install runs when the workflow's replica starts, or on venv during the deploy, and
its failure fails the deploy too. Either way the `✗ Root Cause:` line names uv's error.

## What the copy includes

The build context starts as a copy of everything under the workflow root, at its
relative path, Python or not: prompt templates, JSON schemas, PDFs, certificates,
framework YAML files. The container starts at `/app`, so a path your code builds from
the repository root or the working directory still has to land inside the copy.

The copy leaves out:

| Left out                                                                               | Where         | Reported as                                                                                                            |
| -------------------------------------------------------------------------------------- | ------------- | ---------------------------------------------------------------------------------------------------------------------- |
| Hidden files and folders, such as `.streamlit/`                                        | Anywhere      | One `Note:` listing up to 5. Nothing for common names such as `.git`, `.venv`, `.env`, `.vscode` and `*_cache` folders |
| Symlinks, which are never followed                                                     | Anywhere      | One `Note:` listing up to 5                                                                                            |
| `node_modules`, `venv`, `site-packages`, `*.egg-info`                                  | Anywhere      | One `Note:` listing up to 5                                                                                            |
| PEM private keys, found by their `PRIVATE KEY` block, and `.p12`, `.pfx`, `.jks` files | Anywhere      | One `Warning:` per file                                                                                                |
| `Dockerfile`, `requirements.txt`                                                       | Workflow root | One `Warning:` per file                                                                                                |
| `config/`, `stubs/`, `grpc_stubs/`, `docker_container/`                                | Workflow root | Nothing                                                                                                                |
| `__pycache__`, `.pyc`, `.pyo`, `.pyd`                                                  | Anywhere      | Nothing                                                                                                                |

A copy over 100 MB gets a warning naming its largest file.

A file behind one of these rules never reaches the image. Move it out of the hidden
path or `config/`, or copy a symlink's target in. Your code can't read `config/` at run
time; agents get what they need from it through CanyonOS.

A file in the image isn't always one your framework finds. A framework that falls back
to an empty configuration when a YAML file is missing fails later, when the first agent
or task is used, not at import.

## What the build writes on top

After the copy, the build writes these into the context, in this order; later writes
win:

1. The platform's runtime modules, at the root: `future.py`, `canyonos_context.py`,
   `canyonos_governance.py`, `canyonos_health.py`, `gateway_headers.py`,
   `local_controller.py`, `local_controller_frontend.py`, `redis_client.py`,
   `canyonos_internal_tls.py`, `canyonos_replica_identity.py`,
   `canyonos_request_end.py`, `grpc_options.py`,
   `log_entry.py`, `gpu_metrics.py`, `log_handler.py`, `human_input.py`,
   `canyonos_lazy.py` and `worker_controller.py`.
2. Every agent's stub, at its `entrypoint` path and at the root under its file name,
   unless another entrypoint has that file name; see
   [Agent functions and stubs](RUNTIME_CONTRACT.md#agent-functions-and-stubs).
3. The generated `*_pb2.py` and `*_pb2_grpc.py` modules, at the root.
4. `canyonos_core/`, holding only the LLM Gateway and an `__init__.py` that sets
   `__version__`.
5. `canyonos_shared/`, the values the runtime modules share with the CLI and core.
6. The agent's own entrypoint, at the root under its file name when its stub is
   there too, else as `canyonos_agent_<name>.py`.

A module of yours at the workflow root with one of those names is replaced.
`canyonos validate` reports it as `CANYON-FLAT-COLLISION`.

## What `canyonos validate` checks

`canyonos validate` reads your code and the workflow config. It never builds an image,
installs a package or serves a request. `canyonos deploy` runs the same checks first,
and stops before building anything if they find an error or can't run. It builds
anyway on warnings, and prints them.

The `CANYON-REQUIREMENT-TOY` check needs the workflow group's `deploy_mode`. Deploy
reads it from the workflow group's record; `canyonos validate` reads it there too when
the folder belongs to one workflow group, else from the `workflow_group.yaml` in the
folder it runs from or the workflow group folder above it.

Unless `canyonos-core` is installed on this machine, `canyonos validate` runs in the
CanyonOS core image, so it needs Docker running here; without it, it exits `2`.

An error is code that fails in its image:

| Code                       | What it checks                                                                        |
| -------------------------- | ------------------------------------------------------------------------------------- |
| `CANYON-SCHEMA`            | The workflow config's schema, and that every `entrypoint` exists                      |
| `CANYON-ADAPTER-CLASS`     | The entrypoint parses and has a module-level class named after the entry              |
| `CANYON-ADAPTER-INIT`      | The class can be built with no arguments                                              |
| `CANYON-ADAPTER-SIGNATURE` | The class has a method for each of its `functions`, taking the declared arguments     |
| `CANYON-ADAPTER-ASYNC`     | Those methods are not `async def`                                                     |
| `CANYON-PACKAGE-REEXPORT`  | No package `__init__.py` re-exports from an entrypoint that is a stub in other images |
| `CANYON-FLAT-COLLISION`    | No module at the workflow root has the name of a runtime module                       |

A warning is code that may fail in its image, or that runs differently there:

| Code                    | What it reports                                                                                                                                               |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `CANYON-RELATIVE-WRITE` | A write to a relative path, or one beside `__file__`. It lands in `/app`, read-only on Kubernetes; see [Where agents write](KUBERNETES.md#where-agents-write) |

`CANYON-RELATIVE-WRITE` reads each entrypoint and the workflow modules it imports,
through any number of files. It skips files nothing imports and the body of an
`if __name__ == "__main__":` block. It reports these writes: `open` in a mode that
writes; `Path`'s `write_text`, `write_bytes`, `mkdir`, `touch` and `open`;
`os.makedirs`, `os.mkdir`, `shutil`'s copies and `move`; `sqlite3.connect`; logging's
file handlers and `basicConfig(filename=...)`; and `to_csv`, `to_excel`, `to_json`,
`to_parquet`, `to_pickle`, `savefig` and `save`. It follows a path through
`os.path.join`, `Path`, `/`, an f-string and a name bound once in the file, and counts
`os.getcwd()` and `Path.cwd()` as relative.

The `CANYON-REQUIREMENT-*` checks read each agent's `requirements` and the code its
`entrypoint` runs: its own file and the workflow files it imports, up to another agent's
`entrypoint`.

| Code                          | Level   | What it checks                                                                                           |
| ----------------------------- | ------- | -------------------------------------------------------------------------------------------------------- |
| `CANYON-REQUIREMENT-FLOOR`    | Error   | No requirement allows only versions below a base package's floor, such as `protobuf<5`                   |
| `CANYON-REQUIREMENT-TOY`      | Error   | In toy mode, no two agents of a workflow pin different versions of one package                           |
| `CANYON-REQUIREMENT-BEDROCK`  | Error   | An agent calling Bedrock lists `boto3` in its `requirements`, or a package known to install it           |
| `CANYON-REQUIREMENT-UNTESTED` | Warning | No requirement asks for a base package newer than its cap                                                |
| `CANYON-REQUIREMENT-GIT`      | Warning | A `git+` requirement names a full commit SHA, not a branch or tag                                        |
| `CANYON-REQUIREMENT-GPU`      | Warning | An agent that installs `torch` or `tensorflow` sets `resources.gpu`                                      |
| `CANYON-REQUIREMENT-IMPORT`   | Warning | Each package the code imports is in the agent's `requirements`, by the name PyPI installs, like `pillow` |

The import check knows the usual names that differ, such as `PIL` for `pillow`, `cv2`
for `opencv-python` and `yaml` for `pyyaml`. It leaves out imports inside a `try` that
catches `ImportError` and under `if TYPE_CHECKING:`. A requirement named for the start
of an import also counts: `azure-storage-blob` for `azure.storage.blob`, `llama-index`
for `llama_index.core`. Any other package one of the requirements installs as a
dependency still gets the warning: list it to keep it.

`canyonos validate --packages` also asks uv to resolve each agent's packages, as the
image build would, for the image's [Python](#python-version) on Linux x86_64 and arm64,
from ready-built wheels only. In toy mode it resolves each workflow's agents together.
It reports `CANYON-PACKAGES`, an error, for a package with no wheel for that Python
and platform, which the build would have to compile without a compiler, for a name
PyPI doesn't have, and for versions that conflict. It needs the network to read the
package index, but downloads only metadata, and builds and installs nothing on this
machine; it runs in the core image unless `canyonos-core` is installed here. A
requirement given as a URL, such as `git+https://...`, is left out: only building it
could check it.

Each finding names its file, and line when it has one, why the code breaks in the image
and how to fix it. `--json` gives each one a `level`, `error` or `warning`, and counts both.

| Exit code | Meaning                                 |
| --------- | --------------------------------------- |
| `0`       | No errors. Warnings, if any, are listed |
| `1`       | Errors, listed with any warnings        |
| `2`       | The checks could not run                |
