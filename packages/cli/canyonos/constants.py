# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

import codecs
import os
import urllib.error
import urllib.request

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.error import MarkedYAMLError

from canyonos.errors import CommandError
from canyonos_shared.workflow_files import CANYON_DIR, WORKFLOW_GROUP_CONFIG

DEFAULT_DASHBOARD_PORT = 8081
DEFAULT_API_PORT = 8080

_EC2_TOKEN_URL = "http://169.254.169.254/latest/api/token"
_EC2_PUBLIC_IP_URL = "http://169.254.169.254/latest/meta-data/public-ipv4"
_EC2_PRIVATE_IP_URL = "http://169.254.169.254/latest/meta-data/local-ipv4"

_metadata_cache = {}


# The old name of WORKFLOW_GROUP_CONFIG, refused with a rename hint.
OLD_DEPLOYMENT_CONFIG = "deployment.yaml"


def workflow_folder(folder="."):
    """Find the folder every file of the workflow in `folder` is read from: its
    `.canyon` when it has one, else `folder` itself."""
    canyon = os.path.join(folder, CANYON_DIR)
    return canyon if os.path.isdir(canyon) else folder


def workflow_root():
    """`workflow_folder()` of the current directory."""
    return workflow_folder()


def workflow_config_path(root):
    """Build the path of a workflow's `config/workflow_config.yaml` inside its root,
    whether or not the file is there."""
    return os.path.join(root, "config", "workflow_config.yaml")


def workflow_group_config_path():
    """The workflow group's `workflow_group.yaml`, in the folder `canyonos` runs from,
    whether or not the file is there. Raises when the folder still has it under its
    old name."""
    if not os.path.exists(WORKFLOW_GROUP_CONFIG) and os.path.isfile(
        OLD_DEPLOYMENT_CONFIG
    ):
        raise CommandError(
            f"{OLD_DEPLOYMENT_CONFIG} is now called {WORKFLOW_GROUP_CONFIG}: rename "
            "it, and its deployment_id to workflow_group_id."
        )
    return WORKFLOW_GROUP_CONFIG


def workflow_env_path(folder="."):
    """Name the `.env` in a workflow's folder; deploy passes its values to the
    workflow's agent replicas."""
    return os.path.join(folder, ".env")


def existing_config_path():
    """`workflow_group_config_path()`; raises when the file is not there."""
    config_path = workflow_group_config_path()
    if not os.path.isfile(config_path):
        raise CommandError(
            "No workflow group here. Deploy one with `canyonos deploy <workflow "
            "folder>...`, or pick one with `canyonos context --set-group <workflow group>`.",
            "not_found",
        )
    return config_path


def load_yaml(config_path, load):
    """The file at `config_path` parsed by `load`. One that isn't UTF-8 or valid YAML
    raises a CommandError saying what is wrong and where."""
    with open(config_path, encoding="utf-8") as f:
        try:
            return load(f)
        except (yaml.MarkedYAMLError, MarkedYAMLError) as e:
            raise CommandError(
                f"{config_path} line {e.problem_mark.line + 1}: not valid YAML "
                f"({e.problem}). Fix it and rerun.",
                "invalid_input",
            ) from None
        except UnicodeDecodeError as e:
            raise CommandError(
                f"{config_path} is not UTF-8 text: {e}. Save it as UTF-8 and rerun.",
                "invalid_input",
            ) from None


def read_config(config_path):
    """The config at `config_path` as loaded YAML, or {} when it is missing, empty or
    not valid YAML."""
    try:
        with open(config_path, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except (OSError, ValueError, yaml.YAMLError):
        return {}


def public_ip(timeout=0.3):
    """This machine's public IP from the EC2 IMDSv2 metadata service, or None off EC2;
    cached per process."""
    return _ec2_metadata(_EC2_PUBLIC_IP_URL, timeout)


def private_ip(timeout=0.3):
    """This machine's private IP via the EC2 IMDSv2 metadata service, or None
    off EC2; cached like `public_ip`."""
    return _ec2_metadata(_EC2_PRIVATE_IP_URL, timeout)


def _ec2_metadata(url, timeout):
    """One EC2 IMDSv2 metadata value, or None; it and the token are fetched once per process."""
    if url in _metadata_cache:
        return _metadata_cache[url]
    _metadata_cache[url] = None
    try:
        if _EC2_TOKEN_URL not in _metadata_cache:
            _metadata_cache[_EC2_TOKEN_URL] = None
            token_req = urllib.request.Request(
                _EC2_TOKEN_URL,
                method="PUT",
                headers={"X-aws-ec2-metadata-token-ttl-seconds": "21600"},
            )
            _metadata_cache[_EC2_TOKEN_URL] = (
                urllib.request.urlopen(token_req, timeout=timeout).read().decode()
            )
        token = _metadata_cache[_EC2_TOKEN_URL]
        if token:
            ip_req = urllib.request.Request(
                url, headers={"X-aws-ec2-metadata-token": token}
            )
            _metadata_cache[url] = (
                urllib.request.urlopen(ip_req, timeout=timeout).read().decode().strip()
                or None
            )
    except (OSError, urllib.error.URLError):
        pass
    return _metadata_cache[url]


def local_redis_port(config_path):
    """Return this machine's Redis port from the config's `redis.port`, or None when it
    sets none, or sets something other than a port number."""
    config = read_config(config_path)
    redis = config.get("redis") if isinstance(config, dict) else None
    port = redis.get("port") if isinstance(redis, dict) else None
    return port if isinstance(port, int) and not isinstance(port, bool) else None


def dashboard_port(config_path):
    """The `dashboard_port` the config sets, or None."""
    return read_config(config_path).get("dashboard_port")


def https_setting(config_path):
    """The `https` the config sets, False when unset. Raises RuntimeError unless it is
    true or false, which the Global Controller also refuses, so a deploy stops before it
    touches the CanyonOS API."""
    value = read_config(config_path).get("https", False)
    if not isinstance(value, bool):
        raise CommandError(
            f"`https` in {config_path} must be true or false, not {value!r}.",
            "invalid_input",
        )
    return value


def container_path(relative):
    """`relative`, a path under the workflow on this machine, as a Linux container
    names it: with forward slashes, which this machine reads too, even on Windows."""
    return relative.replace(os.sep, "/")


def write_config(config_path, data, yaml_rt):
    """Write `data` (from `round_trip_yaml`) back to `config_path`, keeping the file's
    byte-order mark and line endings."""
    encoding, newline = _text_layout(config_path)
    with open(config_path, "w", encoding=encoding, newline=newline) as f:
        yaml_rt.dump(data, f)


def _text_layout(path):
    """The encoding name and line ending that write the file at `path` back the way it
    is: "utf-8-sig" keeps a byte-order mark; "\\n" for a new or one-line file."""
    try:
        with open(path, "rb") as f:
            head = f.read(64 * 1024)
    except FileNotFoundError:
        return "utf-8", "\n"
    encoding = "utf-8-sig" if head.startswith(codecs.BOM_UTF8) else "utf-8"
    return encoding, "\r\n" if b"\r\n" in head else "\n"


def round_trip_yaml():
    """Loader that keeps comments, key order, quoting and ${ENV} refs, indented like the
    config files."""
    yaml_rt = YAML()
    yaml_rt.preserve_quotes = True
    yaml_rt.indent(mapping=2, sequence=4, offset=2)
    return yaml_rt
