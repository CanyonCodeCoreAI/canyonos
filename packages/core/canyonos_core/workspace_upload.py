# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Read a workflow archive the CLI uploads to the CanyonOS API: list and fingerprint
its entries, and remove from the workspace what the previous upload had and this one
lacks."""

import errno
import hashlib
import os
from contextlib import suppress

from canyonos_core.schema import WORKFLOW_GROUP_CONFIG, workflow_names
from canyonos_core.stub_generator import _GENERATED_DIRS, _SKIPPED_DIRS


def archive_entries(members):
    """Return each archive member's path and kind, "directory" or "entry". Raises
    ValueError for an absolute path or one with an empty, `.` or `..` part."""
    entries = {}
    for member in members:
        if any(part in ("", ".", "..") for part in member.name.split("/")):
            raise ValueError(f"Unsafe path in the archive: {member.name!r}")
        entries[member.name] = "directory" if member.isdir() else "entry"
    return entries


def archive_digests(archive, members):
    """Return the SHA-256 of each file in the archive, by path. Folders the image build
    skips, such as `.venv`, are left out, and a symlink counts by its target text."""
    digests = {}
    for member in members:
        parts = member.name.split("/")
        if member.isdir() or any(
            name.startswith(".") or name in _SKIPPED_DIRS or name.endswith(".egg-info")
            for name in parts[:-1]
        ):
            continue
        if member.issym():
            digests[member.name] = hashlib.sha256(member.linkname.encode()).hexdigest()
            continue
        digest = hashlib.sha256()
        with archive.extractfile(member) as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                digest.update(chunk)
        digests[member.name] = digest.hexdigest()
    return digests


def fingerprints(digests):
    """SHA-256 digests over `digests`: `config` for `workflow_group.yaml`, `.env` files
    and each workflow's `config/` files, which a reload applies, and `code` for the
    rest, which needs a redeploy."""
    parts = {"code": hashlib.sha256(), "config": hashlib.sha256()}
    for path, digest in sorted(digests.items()):
        is_config = (
            path == WORKFLOW_GROUP_CONFIG
            or path.rsplit("/", 1)[-1] == ".env"
            or path.split("/")[1:2] == ["config"]
        )
        parts["config" if is_config else "code"].update(f"{path}\0{digest}\0".encode())
    return {part: digest.hexdigest() for part, digest in parts.items()}


def workspace_digests(workspace):
    """Return the SHA-256 of each file a deploy puts in `workspace`, by path:
    `workflow_group.yaml`, the group's `.env` and each workflow's files, less the
    folders the build writes, such as `stubs/`."""
    digests = {}
    for name in (WORKFLOW_GROUP_CONFIG, ".env"):
        path = os.path.join(workspace, name)
        if os.path.isfile(path):
            digests[name] = _file_digest(path)
    for workflow in workflow_names(workspace):
        workflow_dir = os.path.join(workspace, workflow)
        for directory, dirnames, filenames in os.walk(workflow_dir):
            # Skipped as archive_digests skips them: no upload changes what is there.
            dirnames[:] = [
                d
                for d in dirnames
                if not d.startswith(".")
                and d not in _SKIPPED_DIRS
                and not d.endswith(".egg-info")
                and not (directory == workflow_dir and d in _GENERATED_DIRS)
            ]
            for filename in filenames:
                path = os.path.join(directory, filename)
                digests[os.path.relpath(path, workspace)] = _file_digest(path)
    return digests


def _file_digest(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def workflow_versions(workspace, digests):
    """The version of each workflow in `workspace`, by workflow, from its files' `digests`
    (workspace_digests): its code and its `.env`, which a replica reads only as it starts."""
    return {
        workflow: fingerprints(
            {
                path: digest
                for path, digest in digests.items()
                if path.split("/")[0] == workflow
            }
        )["code"]
        + digests.get(f"{workflow}/.env", "")
        for workflow in workflow_names(workspace)
    }


def remove_stale_entries(root, previous, current):
    """Delete from `root`, deepest first, the entries in `previous` that `current`
    lacks or has as the other kind, leaving non-empty directories. Raise ValueError
    for a path whose parent crosses a symlink."""
    root = os.path.realpath(root)
    stale = [path for path, kind in previous.items() if current.get(path) != kind]
    for relative in sorted(stale, key=lambda path: path.count("/"), reverse=True):
        parts = relative.split("/")
        parent = os.path.join(root, *parts[:-1])
        if os.path.realpath(parent) != parent:
            raise ValueError(f"Stale workspace path crosses a symlink: {relative!r}")
        target = os.path.join(parent, parts[-1])
        if previous[relative] == "directory":
            try:
                os.rmdir(target)
            except OSError as error:
                if error.errno not in (
                    errno.ENOENT,
                    errno.ENOTEMPTY,
                    errno.EEXIST,
                    errno.ENOTDIR,
                ):
                    raise
        else:
            with suppress(FileNotFoundError):
                if not os.path.isdir(target) or os.path.islink(target):
                    os.unlink(target)
