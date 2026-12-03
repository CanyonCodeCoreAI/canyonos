# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Ways to break a copied port's manifest so `canyonos validate` has to reject it.

Each mode names a method the agent does not have, so no stub can be generated,
sets a retired key, sets a key that belongs in workflow_group.yaml, points the
agent's entrypoint at an unset variable, gives a webhook a method that does not
take `event`, or asks a router for a pick it can't make, and returns the text one
finding's summary has to contain.
"""

from pathlib import Path

import yaml


def rename(manifest, agent, function):
    function["name"] += "_missing"
    return f"`{agent['name']}` has no method `{function['name']}`"


def env_file(manifest, agent, function):
    manifest["env_file"] = ".env"
    return "env_file: is no longer used"


def deployment_key(manifest, agent, function):
    manifest["poll_interval"] = 4
    return (
        "poll_interval: is a workflow group setting, shared by every workflow: set it in "
        "workflow_group.yaml"
    )


def entrypoint_env(manifest, agent, function):
    agent["entrypoint"] = "${CANYONOS_E2E_UNSET_AGENTS}/" + agent["entrypoint"]
    return f"{agent['entrypoint']!r} names an environment variable that is not set"


def webhook_without_event(manifest, agent, function):
    manifest["endpoint"]["webhooks"] = {
        "github": {
            "method": f"{agent['name']}.{function['name']}",
            "secret": "not-a-real-secret",
        }
    }
    return f"{function['name']!r} must take exactly one argument, `event`"


def router_pick(manifest, agent, function):
    manifest["router"] = {"url": "http://router.invalid:8090", "picks": ["speed"]}
    return "expected one of provider, model, got 'speed'"


MODES = {
    f.__name__: f
    for f in (
        rename,
        env_file,
        deployment_key,
        entrypoint_env,
        webhook_without_event,
        router_pick,
    )
}


def rewrite_manifest(canyon: Path, edit) -> None:
    """Load `canyon/config/workflow_config.yaml`, let `edit` change it in place,
    and write it back as plain YAML."""
    path = canyon / "config" / "workflow_config.yaml"
    manifest = yaml.safe_load(path.read_text())
    edit(manifest)
    path.write_text(yaml.safe_dump(manifest, sort_keys=False))


def break_manifest(canyon: Path, mode: str) -> str:
    """Break `canyon/config/workflow_config.yaml` the way `mode` says and return
    the text one finding's summary has to contain."""
    expected = []

    def edit(manifest):
        agent = next(
            spec for spec in manifest["agents"] if spec.get("type", "agent") == "agent"
        )
        expected.append(MODES[mode](manifest, agent, agent["functions"][0]))

    rewrite_manifest(canyon, edit)
    return expected[0]
