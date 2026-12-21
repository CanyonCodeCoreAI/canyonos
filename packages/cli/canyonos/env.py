# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""Where every dev-only knob in this CLI is resolved.

One variable decides the mode -- `CANYONOS_ENV`, read once, here -- and no
other module reads the environment itself. Each artifact the CLI pulls from
outside the repo (the Global Controller image, the porting skill, the API and
dashboard images) gets a small pure resolver below, so the rules are unit-testable and
live in one place.

Every artifact variable takes the same three forms:

    unset / `prod`   the production artifact, i.e. exactly what a released CLI uses
    `local`          the artifact from this checkout
    anything else    taken literally (an image tag, a directory, a git ref)

Overrides are a development affordance: in `production` anything but
unset/`prod` raises rather than quietly shipping a dev artifact to a user.
Developers opt in through `packages/cli/.env`;
shell variables win over that file, and no `.env` at all means production.
"""

from __future__ import annotations

import importlib.metadata
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

DEVELOPMENT = "development"
TEST = "test"
PRODUCTION = "production"
ENVIRONMENTS = (DEVELOPMENT, TEST, PRODUCTION)

# Keyword forms every artifact variable accepts, next to a literal value.
PROD = "prod"
LOCAL = "local"

ENV_VAR = "CANYONOS_ENV"
CORE_IMAGE_VAR = "CANYONOS_CORE_IMAGE"
SKILL_SOURCE_VAR = "CANYONOS_SKILL_SOURCE"
# Already the names `stack.compose.yml` interpolates.
API_IMAGE_VAR = "CANYONOS_API_IMAGE"
WEB_IMAGE_VAR = "CANYONOS_WEB_IMAGE"
USAGE_URL_VAR = "CANYONOS_USAGE_URL"

# This file is packages/cli/canyonos/env.py, so `packages/cli/` is two levels up
# and the workspace root is two above that -- the same walk as from
# packages/cli/cli.py. Only `.env` loading and the `local` artifacts use these,
# both development-only: an installed CLI has no checkout above it, and
# production refuses those overrides anyway.
CLI_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = CLI_DIR.parent.parent
ENV_PATH = CLI_DIR / ".env"

# Production artifacts: what a released CLI uses, unchanged by anything here.
# Every image is published from the same release as this CLI, under its version.
VERSION = importlib.metadata.version("canyonos")
PROD_CORE_IMAGE = f"ghcr.io/canyoncodecoreai/canyonos-core:{VERSION}"
PROD_API_IMAGE = f"ghcr.io/canyoncodecoreai/canyonos-api:{VERSION}"
PROD_WEB_IMAGE = f"ghcr.io/canyoncodecoreai/canyonos-web:{VERSION}"
# The operator's Helm chart takes only SemVer, so a release candidate's 1.0.0rc1 is
# published as 1.0.0-rc1, and a development release's 1.0.0.dev1 as 1.0.0-dev1
# (scripts/release-version.ts writes them that way).
PROD_CHART_VERSION = re.sub(r"(\d)\.?(rc\d+|dev\d+)$", r"\1-\2", VERSION)
PROD_SKILL_REF = f"v{VERSION}"
PROD_USAGE_URL = "https://d23tpmlxh0fxet.cloudfront.net"

# `local` artifacts, i.e. what this checkout builds or ships.
LOCAL_CORE_IMAGE = "canyonos-core:dev"
LOCAL_SKILL_DIR = str(REPO_ROOT / "skills" / "converting-to-canyonos")
LOCAL_API_IMAGE = "canyonos-api:dev"
LOCAL_WEB_IMAGE = "canyonos-web:dev"

# Only the CLI's own file, never the current directory: a workflow the CLI is
# pointed at may have a `.env` of its own, and that belongs to the workflow,
# not to this CLI. `override=False` keeps a shell
# variable ahead of the file.
load_dotenv(ENV_PATH, override=False)


def _resolve_environment(value):
    """The environment `value` selects. Unset or empty means production."""
    name = (value or "").strip()
    if not name:
        return PRODUCTION
    if name not in ENVIRONMENTS:
        raise RuntimeError(
            f"{ENV_VAR}={name} is not a CanyonOS environment. "
            f"Use one of {', '.join(ENVIRONMENTS)}, or leave it unset for {PRODUCTION}."
        )
    return name


environment = _resolve_environment(os.environ.get(ENV_VAR))
is_development = environment == DEVELOPMENT
is_test = environment == TEST
is_production = environment == PRODUCTION


def _resolve_artifact(environment, value, variable, prod_value, local_value):
    """Shared keyword handling for one artifact variable. Pure, no I/O."""
    setting = (value or "").strip()
    if not setting or setting == PROD:
        return prod_value
    if environment == PRODUCTION:
        raise RuntimeError(
            f"{variable}={setting} is a development override and must not be set in "
            f"{PRODUCTION}. Unset it (or set it to `{PROD}`), or run with "
            f"{ENV_VAR}={DEVELOPMENT}."
        )
    if setting == LOCAL:
        return local_value
    return setting


def _resolve_core_image(environment, value):
    """Global Controller image: `local` is the one built from this checkout."""
    return _resolve_artifact(
        environment, value, CORE_IMAGE_VAR, PROD_CORE_IMAGE, LOCAL_CORE_IMAGE
    )


def _resolve_skill_source(environment, value):
    """Porting skill: a directory to copy, or a git ref to fetch."""
    return _resolve_artifact(
        environment, value, SKILL_SOURCE_VAR, PROD_SKILL_REF, LOCAL_SKILL_DIR
    )


def _resolve_stack_image(environment, value, prod_image, local_image, variable):
    """One image of the stack: the CanyonOS API's or the dashboard's."""
    return _resolve_artifact(environment, value, variable, prod_image, local_image)


core_image = _resolve_core_image(environment, os.environ.get(CORE_IMAGE_VAR))
skill_source = _resolve_skill_source(environment, os.environ.get(SKILL_SOURCE_VAR))
api_image = _resolve_stack_image(
    environment,
    os.environ.get(API_IMAGE_VAR),
    PROD_API_IMAGE,
    LOCAL_API_IMAGE,
    API_IMAGE_VAR,
)
web_image = _resolve_stack_image(
    environment,
    os.environ.get(WEB_IMAGE_VAR),
    PROD_WEB_IMAGE,
    LOCAL_WEB_IMAGE,
    WEB_IMAGE_VAR,
)


LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _resolve_usage_url(environment, value):
    """The usage API that `CANYONOS_USAGE_URL` points at, without a trailing slash, or
    None when it is explicitly empty, not a URL (`off`, which also works on Windows,
    where a variable can't be empty) or unsafe: anything but https, or plain http to a
    host other than this machine. An unset value uses the production API only in a
    released CLI; development and test environments have no remote default."""
    if value is None and environment == PRODUCTION:
        value = PROD_USAGE_URL
    setting = (value or "").strip().rstrip("/")
    try:
        parts = urlsplit(setting)
        host, _port = parts.hostname, parts.port
    except ValueError:
        return None
    if not host or parts.username or parts.password or "?" in setting or "#" in setting:
        return None
    if parts.scheme == "https" or (parts.scheme == "http" and host in LOOPBACK_HOSTS):
        return setting
    return None


usage_url = _resolve_usage_url(environment, os.environ.get(USAGE_URL_VAR))
