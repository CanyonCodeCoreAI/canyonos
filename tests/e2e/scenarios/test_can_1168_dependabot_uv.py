# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""A new uv release must not fail the weekly Dependabot PR that updates the other Python
dependencies: each PR `.github/dependabot.yml` groups them into is made in a copy of
this checkout, where `scripts/copied-values-check.py` must pass."""

import re
import shutil
import subprocess
import sys
import tomllib
from fnmatch import fnmatchcase
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
UV_PIN = re.compile(r'(?<=["\'])uv\s*==\s*(\d+)\.(\d+)\.(\d+)')


def _tracked(*patterns):
    listed = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "-z", "--", *patterns],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [path for path in listed.split("\0") if (REPO / path).is_file() and path]


def _dependency_types():
    """The workspace's Python dependencies but its own packages, each with the
    `dependency-type` Dependabot gives it."""
    types, own = {}, set()
    for path in _tracked("pyproject.toml", "packages/**/pyproject.toml"):
        manifest = tomllib.loads((REPO / path).read_text(encoding="utf-8"))
        project = manifest.get("project", {})
        own.add(project.get("name"))
        groups = manifest.get("dependency-groups", {}).values()
        for kind, requirements in (
            ("development", [item for group in groups for item in group]),
            ("production", project.get("dependencies", [])),
        ):
            for requirement in requirements:
                if isinstance(requirement, str):
                    name = re.match(r"[\w.-]+", requirement).group().lower()
                    types[name] = kind
    return {name: kind for name, kind in types.items() if name not in own}


def _matches(name, patterns):
    return any(fnmatchcase(name, pattern.lower()) for pattern in patterns)


def _ignored(update, name, level):
    return any(
        _matches(name, [rule.get("dependency-name", "*")])
        and "versions" not in rule
        and f"version-update:semver-{level}"
        in rule.get("update-types", [f"version-update:semver-{level}"])
        for rule in update.get("ignore", [])
    )


def _group(update, name, kind, level):
    """The first group that takes this version update, or None when it gets its own PR."""
    for group_name, group in update.get("groups", {}).items():
        if (
            group.get("applies-to", "version-updates") == "version-updates"
            and group.get("dependency-type", kind) == kind
            and level in group.get("update-types", [level])
            and _matches(name, group.get("patterns", ["*"]))
            and not _matches(name, group.get("exclude-patterns", []))
        ):
            return group_name
    return None


def _pull_requests(level):
    """The dependencies in each PR Dependabot opens when all have a `level` update."""
    config = yaml.safe_load((REPO / ".github/dependabot.yml").read_text("utf-8"))
    pull_requests = {}
    for index, update in enumerate(config["updates"]):
        if update["package-ecosystem"] != "uv":
            continue
        for name, kind in _dependency_types().items():
            if not _ignored(update, name, level):
                group = _group(update, name, kind, level)
                pull_requests.setdefault((index, group or f"{name} alone"), set()).add(
                    name
                )
    return list(pull_requests.values())


def _bump_uv(checkout, level):
    def bumped(pin):
        major, minor, patch = map(int, pin.groups())
        if level == "minor":
            return f"uv=={major}.{minor + 1}.0"
        return f"uv=={major}.{minor}.{patch + 1}"

    for path in checkout.rglob("pyproject.toml"):
        text = path.read_text(encoding="utf-8")
        path.write_text(UV_PIN.sub(bumped, text), encoding="utf-8")


@pytest.mark.parametrize("level", ["patch", "minor"])
def test_a_uv_release_does_not_fail_the_other_python_updates(tmp_path, level):
    with_others = [names for names in _pull_requests(level) if names != {"uv"}]
    assert with_others, "Dependabot no longer updates the other Python dependencies"

    checkout = tmp_path / "checkout"
    for path in _tracked():
        (checkout / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / path, checkout / path)
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    if any("uv" in names for names in with_others):
        _bump_uv(checkout, level)

    check = subprocess.run(
        [sys.executable, "scripts/copied-values-check.py"],
        cwd=checkout,
        capture_output=True,
        text=True,
    )
    assert check.returncode == 0, check.stderr
