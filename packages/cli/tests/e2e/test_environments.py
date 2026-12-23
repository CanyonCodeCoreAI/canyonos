# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""`canyonos context` (list, `--set-env`, `--delete`, `--set-group`, `--clear`),
and `deploy`, `list`, `status` and `stop` on an
environment of the CanyonOS desktop app, through the installed command. A stand-in
`canyonos-app`, named by CANYONOS_APP, records each call it gets and answers with
canned JSON. It keeps its environments in a file, so `environments delete` can remove
one. With FAKE_APP_OLD set it acts like an app that can't delete: it ignores `delete`
and only lists."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from .harness import CliCase
from .platform_stub import PlatformStub
from .session_files import write_session

ENVIRONMENTS = [
    {"name": "stage", "label": "Stage", "kind": "stage", "remote": False},
    {"name": "stage-2", "label": "Stage 2", "kind": "stage", "remote": False},
    {
        "name": "production",
        "label": "Production",
        "kind": "production",
        "remote": True,
        "source": "controller:https://deploy.example.com",
    },
]
DEPLOYMENT = {
    "id": "dep-1a2b",
    "environment": "stage-2",
    "slot": "felipe",
    "version": "v3",
    "commit": "abc1234",
    "subject": "Add the intent agent",
    "status": "live",
    "error": None,
    "by": "felipe@example.com",
    "via": "cli",
    "workflowGroup": "portfolio",
    "copy": None,
    "cleanupAt": None,
}
FAKE_APP = """#!{python}
import json, os, sys
with open({calls!r}, "a") as calls:
    calls.write(json.dumps(sys.argv[1:]) + "\\n")
command = sys.argv[1]
if command == "version":
    if os.environ.get("FAKE_APP_NO_VERSION"):
        sys.exit(2)
    print(json.dumps({{
        "version": "1.0.0",
        "schema": int(os.environ.get("FAKE_APP_SCHEMA", "1")),
        "capabilities": os.environ.get(
            "FAKE_APP_CAPABILITIES", "environments.json,deploy.env,deployments.json,stop.env"
        ).split(","),
    }}))
    sys.exit(0)
deleting = command == "environments" and sys.argv[2:3] == ["delete"]
listing = command == "environments" and not deleting
code = 0 if listing else int(os.environ.get("FAKE_APP_EXIT", "0"))
state = {state!r}
if not os.path.exists(state):
    with open(state, "w") as f:
        json.dump({environments}, f)
with open(state) as f:
    environments = json.load(f)
if deleting and os.environ.get("FAKE_APP_OLD"):
    print(json.dumps(environments))
elif deleting and not code:
    with open(state, "w") as f:
        json.dump([e for e in environments if e["name"] != sys.argv[3]], f)
elif deleting:
    print("Stage 2 has 1 deployments running", file=sys.stderr)
elif listing:
    print(json.dumps(environments))
elif command == "deployments":
    print(json.dumps([{deployment}]))
elif command == "deploy":
    print("Deploying to the environment", file=sys.stderr)
    if "--json" in sys.argv:
        print(json.dumps({deployment}))
elif command == "stop":
    print("Stopping", file=sys.stderr)
if code:
    print("The fake app failed", file=sys.stderr)
sys.exit(code)
"""
NO_APP = "Install the CanyonOS desktop app to deploy to other environments."
DEVELOPMENT_ONLY = "This command runs on Development. The selected environment is"


def _said(result: subprocess.CompletedProcess[str]) -> str:
    return " ".join((result.stdout + result.stderr).split())


def _fake_app(case: CliCase) -> Path:
    """Write the stand-in `canyonos-app`, point CANYONOS_APP at it for every command of
    `case`, and return the file each call is recorded in."""
    calls = case.root / "app-calls.jsonl"
    app = case.root / "canyonos-app"
    app.write_text(
        FAKE_APP.format(
            python=case.python,
            calls=str(calls),
            state=str(case.root / "app-environments.json"),
            environments=repr(ENVIRONMENTS),
            deployment=repr(DEPLOYMENT),
        )
    )
    app.chmod(0o755)
    case.env["CANYONOS_APP"] = str(app)
    return calls


def _calls(calls: Path) -> list[list[str]]:
    """The calls the stand-in app got, leaving out `version`: the CLI asks it before
    every forwarded command."""
    if not calls.exists():
        return []
    every = [
        json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()
    ]
    return [call for call in every if call[:1] != ["version"]]


def _context(case: CliCase) -> dict:
    return json.loads((case.home / ".canyonos" / "context.json").read_text())


def _no_app(case: CliCase) -> None:
    case.env["CANYONOS_APP"] = str(case.root / "missing" / "canyonos-app")


def _select(case: CliCase, name: str) -> None:
    selected = case.run_cli(["context", "--set-env", name])
    assert selected.returncode == 0, _said(selected)


def test_context_lists_development_and_each_environment(cli_case: CliCase):
    _fake_app(cli_case)
    _select(cli_case, "stage-2")

    shown = cli_case.run_cli(["context"])
    as_json = cli_case.run_cli(["context", "--json"])

    assert shown.returncode == 0, _said(shown)
    lines = shown.stdout.splitlines()
    assert any("Development" in line and "local" in line for line in lines), lines
    marked = [line for line in lines if "(selected)" in line]
    assert len(marked) == 1 and "Stage 2" in marked[0] and "stage-2" in marked[0]
    assert as_json.returncode == 0, _said(as_json)
    listed = json.loads(as_json.stdout)
    assert listed["selected"] == "stage-2"
    assert listed["environments"][0] == {
        "name": "local",
        "label": "Development",
        "kind": "local",
        "selected": False,
    }
    assert [e["name"] for e in listed["environments"]] == [
        "local",
        "stage",
        "stage-2",
        "production",
    ]
    assert [e["name"] for e in listed["environments"] if e["selected"]] == ["stage-2"]


def test_context_without_the_app_lists_only_development(cli_case: CliCase):
    _no_app(cli_case)

    result = cli_case.run_cli(["context", "--json"])

    assert result.returncode == 0, _said(result)
    assert json.loads(result.stdout) == {
        "ok": True,
        "code": None,
        "errors": [],
        "environments": [
            {"name": "local", "label": "Development", "kind": "local", "selected": True}
        ],
        "selected": "local",
    }


def test_context_set_keeps_the_selected_workflow_group(cli_case: CliCase):
    _fake_app(cli_case)
    context_file = cli_case.home / ".canyonos" / "context.json"
    context_file.parent.mkdir(parents=True)
    context_file.write_text(json.dumps({"deployment": "portfolio-1a2b3c4d"}))

    _select(cli_case, "stage-2")
    assert _context(cli_case) == {
        "deployment": "portfolio-1a2b3c4d",
        "environment": "stage-2",
    }

    cleared = cli_case.run_cli(["context", "--clear"])
    assert cleared.returncode == 0, _said(cleared)
    assert _context(cli_case) == {"environment": "stage-2"}

    back = cli_case.run_cli(["context", "--set-env", "local"])
    assert back.returncode == 0, _said(back)
    assert "Selected Development" in _said(back)
    assert not context_file.exists()


def test_context_set_refuses_an_unknown_environment(cli_case: CliCase):
    _fake_app(cli_case)

    result = cli_case.run_cli(["context", "--set-env", "qa"])

    assert result.returncode == 1, _said(result)
    assert "No environment is named `qa`" in _said(result)
    assert "local, stage, stage-2, production" in _said(result)
    assert not (cli_case.home / ".canyonos" / "context.json").exists()


def test_context_set_without_the_app_fails(cli_case: CliCase):
    _no_app(cli_case)

    result = cli_case.run_cli(["context", "--set-env", "stage"])

    assert result.returncode == 1, _said(result)
    assert NO_APP in _said(result)
    assert not (cli_case.home / ".canyonos" / "context.json").exists()


def test_context_delete_deletes_the_environment_and_selects_development(
    cli_case: CliCase,
):
    calls = _fake_app(cli_case)
    _select(cli_case, "stage-2")

    result = cli_case.run_cli(["context", "--delete", "stage-2", "--yes"])
    listed = cli_case.run_cli(["context", "--json"])

    assert result.returncode == 0, _said(result)
    assert "Deleted Stage 2 (stage-2)." in _said(result)
    assert "Development is selected now" in _said(result)
    assert ["environments", "delete", "stage-2"] in _calls(calls)
    shown = json.loads(listed.stdout)
    assert shown["selected"] == "local"
    assert [e["name"] for e in shown["environments"]] == [
        "local",
        "stage",
        "production",
    ]


def test_context_delete_without_a_terminal_needs_yes(cli_case: CliCase):
    calls = _fake_app(cli_case)

    result = cli_case.run_cli(["context", "--delete", "stage"])

    assert result.returncode == 1, _said(result)
    assert "Pass --yes to delete Stage (stage) without asking." in _said(result)
    assert not any(call[1:2] == ["delete"] for call in _calls(calls))


def test_context_delete_refuses_development_and_unknown_names(cli_case: CliCase):
    calls = _fake_app(cli_case)

    local = cli_case.run_cli(["context", "--delete", "local", "--yes"])
    unknown = cli_case.run_cli(["context", "--delete", "qa", "--yes"])

    assert local.returncode == 1, _said(local)
    assert "Development is this machine. It can't be deleted." in _said(local)
    assert unknown.returncode == 1, _said(unknown)
    assert "No environment is named `qa`" in _said(unknown)
    assert not any(call[1:2] == ["delete"] for call in _calls(calls))


@pytest.mark.parametrize(
    ("command", "code"),
    [
        (["context", "--delete", "stage"], "needs_terminal"),
        (["context", "--delete", "local", "--yes"], "invalid_input"),
        (["context", "--set-env", "qa"], "not_found"),
        (["deploy", "--env", "stage", "--detach"], "invalid_input"),
        (["stop", "--env", "stage"], "invalid_input"),
    ],
)
def test_json_says_why_an_environment_command_failed(
    cli_case: CliCase, command: list[str], code: str
):
    _fake_app(cli_case)

    result = cli_case.run_cli([*command, "--json"])

    assert result.returncode == 1, _said(result)
    answer = json.loads(result.stdout)
    assert answer["ok"] is False and answer["code"] == code, answer
    assert len(answer["errors"]) == 1, answer


def test_json_without_the_app_says_it_is_missing(cli_case: CliCase):
    _no_app(cli_case)

    result = cli_case.run_cli(["list", "--json"], env={"CANYONOS_ENVIRONMENT": "stage"})

    assert result.returncode == 1, _said(result)
    answer = json.loads(result.stdout)
    assert answer["code"] == "tool_missing" and answer["environment"] == "stage"
    assert "canyonos context --set-env local" in answer["errors"][0], answer


def test_dry_run_deletes_and_stops_nothing_on_an_environment(cli_case: CliCase):
    calls = _fake_app(cli_case)

    delete = cli_case.run_cli(["context", "--delete", "stage", "--dry-run", "--json"])
    pick = cli_case.run_cli(["context", "--set-env", "stage", "--dry-run"])
    stop = cli_case.run_cli(
        ["stop", "dep-1a2b", "--env", "stage", "--dry-run", "--json"]
    )
    unknown = cli_case.run_cli(
        ["stop", "dep-nope", "--env", "stage", "--dry-run", "--json"]
    )
    deploy = cli_case.run_cli(["deploy", "--env", "stage", "--dry-run"])

    assert delete.returncode == 0, _said(delete)
    assert json.loads(delete.stdout)["would_remove"] == ["environment Stage (stage)"]
    assert pick.returncode == 1, _said(pick)
    assert "--dry-run only works with --delete." in _said(pick)
    assert stop.returncode == 0, _said(stop)
    assert json.loads(stop.stdout)["would_remove"] == ["deployment dep-1a2b on Stage"]
    assert json.loads(unknown.stdout)["code"] == "not_found", _said(unknown)
    assert "--dry-run only works on Development." in _said(deploy)
    assert not any(
        c[0] in ("stop", "deploy") or c[1:2] == ["delete"] for c in _calls(calls)
    )
    assert not (cli_case.home / ".canyonos" / "context.json").exists()


def test_context_delete_shows_why_the_app_refused(cli_case: CliCase):
    _fake_app(cli_case)
    _select(cli_case, "stage-2")

    result = cli_case.run_cli(
        ["context", "--delete", "stage-2", "--yes"], env={"FAKE_APP_EXIT": "1"}
    )

    assert result.returncode == 1, _said(result)
    assert "Stage 2 has 1 deployments running" in result.stderr
    assert "The CanyonOS desktop app did not delete Stage 2 (stage-2)." in _said(result)
    assert _context(cli_case) == {"environment": "stage-2"}


def test_context_delete_with_an_older_app_says_to_update_it(cli_case: CliCase):
    _fake_app(cli_case)

    result = cli_case.run_cli(
        ["context", "--delete", "stage", "--yes"], env={"FAKE_APP_OLD": "1"}
    )

    assert result.returncode == 1, _said(result)
    assert "Your CanyonOS desktop app can't delete environments yet." in _said(result)


def test_context_delete_does_not_mix_with_set(cli_case: CliCase):
    _fake_app(cli_case)

    result = cli_case.run_cli(["context", "--delete", "stage", "--set-env", "stage-2"])

    assert result.returncode == 1, _said(result)
    assert (
        "--delete can't be combined with --set-env, --set-group or --clear."
        in _said(result)
    )


def test_deploy_on_an_environment_runs_the_app(cli_case: CliCase):
    calls = _fake_app(cli_case)
    _select(cli_case, "stage-2")
    workflow = cli_case.cwd / "portfolio"
    workflow.mkdir()

    result = cli_case.run_cli(
        ["deploy", "portfolio", "--workflow-group", "folio", "--upload"]
    )

    assert result.returncode == 0, _said(result)
    assert "Deploying to the environment" in result.stderr
    assert _calls(calls)[-1] == [
        "deploy",
        "--env",
        "stage-2",
        "--workflows",
        str(workflow.resolve()),
        "--workflow-group",
        "folio",
        "--upload",
        "--from",
        str(cli_case.cwd.resolve()),
    ]


def test_deploy_on_an_environment_says_to_update_an_app_that_cant(cli_case: CliCase):
    calls = _fake_app(cli_case)
    _select(cli_case, "stage-2")
    cli_case.env["FAKE_APP_CAPABILITIES"] = "environments.json,deployments.json"
    (cli_case.cwd / "portfolio").mkdir()

    result = cli_case.run_cli(["deploy", "portfolio"])

    assert result.returncode == 1
    assert (
        "The installed CanyonOS desktop app can't deploy on Stage 2. Update the app"
        in (_said(result))
    )
    assert not any(call[:1] == ["deploy"] for call in _calls(calls))


def test_an_app_newer_than_the_cli_reads_says_to_upgrade_the_cli(cli_case: CliCase):
    _fake_app(cli_case)
    _select(cli_case, "stage-2")
    cli_case.env["FAKE_APP_SCHEMA"] = "2"

    result = cli_case.run_cli(["list"])

    assert result.returncode == 1
    assert (
        "This canyonos CLI is too old for the installed CanyonOS desktop app"
        in _said(result)
    )


def test_an_app_from_before_version_json_still_runs_commands(cli_case: CliCase):
    calls = _fake_app(cli_case)
    _select(cli_case, "stage-2")
    cli_case.env["FAKE_APP_NO_VERSION"] = "1"

    result = cli_case.run_cli(["list"])

    assert result.returncode == 0, _said(result)
    assert ["deployments", "--env", "stage-2", "--json"] in _calls(calls)


def test_deploy_json_on_an_environment_prints_the_deployment(cli_case: CliCase):
    calls = _fake_app(cli_case)

    result = cli_case.run_cli(["deploy", "--env", "stage-2", "--json"])

    assert result.returncode == 0, _said(result)
    printed = json.loads(result.stdout)
    assert printed["ok"] is True and printed["environment"] == "stage-2"
    assert printed["deployment"] == DEPLOYMENT
    assert _calls(calls)[-1] == ["deploy", "--env", "stage-2", "--json"]


def test_deploy_on_an_environment_follows_the_app_exit_code(cli_case: CliCase):
    _fake_app(cli_case)

    result = cli_case.run_cli(
        ["deploy", "--env", "stage-2"], env={"FAKE_APP_EXIT": "5"}
    )

    assert result.returncode == 5, _said(result)
    assert "The fake app failed" in result.stderr
    assert "The deploy to Stage 2 failed." in _said(result)


def test_deploy_on_an_environment_refuses_options_for_development(cli_case: CliCase):
    calls = _fake_app(cli_case)

    result = cli_case.run_cli(["deploy", "--env", "stage", "--target", "docker"])

    assert result.returncode == 1, _said(result)
    assert "--target only works on Development. Remove it to deploy on Stage." in (
        _said(result)
    )
    assert not any(call[0] == "deploy" for call in _calls(calls))


def test_upload_on_development_is_refused(cli_case: CliCase):
    result = cli_case.run_cli(["deploy", "--upload"])

    assert result.returncode == 1, _said(result)
    assert "--upload only works with an environment" in _said(result)


def test_list_and_status_on_an_environment_show_its_deployments(cli_case: CliCase):
    calls = _fake_app(cli_case)
    _select(cli_case, "stage-2")

    listed = cli_case.run_cli(["list"])
    status = cli_case.run_cli(["status", "--json"])

    assert listed.returncode == 0, _said(listed)
    assert "Deployments on Stage 2 (stage-2)" in _said(listed)
    row = [line for line in listed.stdout.splitlines() if "dep-1a2b" in line]
    assert row and "live" in row[0] and "portfolio" in row[0], listed.stdout
    assert status.returncode == 0, _said(status)
    assert json.loads(status.stdout) == {
        "ok": True,
        "code": None,
        "errors": [],
        "environment": "stage-2",
        "deployments": [DEPLOYMENT],
    }
    assert ["deployments", "--env", "stage-2", "--json"] in _calls(calls)


def test_stop_on_an_environment_stops_the_named_deployments(cli_case: CliCase):
    calls = _fake_app(cli_case)
    _select(cli_case, "stage-2")

    stopped = cli_case.run_cli(["stop", "dep-1a2b", "dep-3c4d"])
    assert stopped.returncode == 0, _said(stopped)
    assert "Stopping" in stopped.stderr
    assert _calls(calls)[-1] == [
        "stop",
        "--env",
        "stage-2",
        "--id",
        "dep-1a2b,dep-3c4d",
    ]

    unnamed = cli_case.run_cli(["stop"])
    assert unnamed.returncode == 1, _said(unnamed)
    assert "Name the deployments to stop on Stage 2" in _said(unnamed)


def test_canyonos_environment_local_wins_over_the_selected_environment(
    cli_case: CliCase,
):
    calls = _fake_app(cli_case)
    _select(cli_case, "stage-2")
    before = len(_calls(calls))

    listed = cli_case.run_cli(
        ["list", "--json", "--no-status"], env={"CANYONOS_ENVIRONMENT": "local"}
    )
    tested = cli_case.run_cli(["query"], env={"CANYONOS_ENVIRONMENT": "local"})

    assert listed.returncode == 0, _said(listed)
    assert "workflow_groups" in json.loads(listed.stdout)
    assert DEVELOPMENT_ONLY not in _said(tested)
    assert _calls(calls)[before:] == []


def test_a_development_only_command_says_where_it_runs(cli_case: CliCase):
    _fake_app(cli_case)
    _select(cli_case, "stage-2")

    result = cli_case.run_cli(["query"])

    assert f"{DEVELOPMENT_ONLY} Stage 2." in _said(result)


def test_a_selected_environment_without_the_app_fails(cli_case: CliCase):
    context_file = cli_case.home / ".canyonos" / "context.json"
    context_file.parent.mkdir(parents=True)
    context_file.write_text(json.dumps({"environment": "stage"}))
    _no_app(cli_case)

    result = cli_case.run_cli(["deploy"])

    assert result.returncode == 1, _said(result)
    assert NO_APP in _said(result)
    assert "canyonos context --set-env local" in _said(result)


def test_whoami_names_the_environment_in_effect(cli_case: CliCase):
    _fake_app(cli_case)
    _select(cli_case, "stage-2")

    with PlatformStub(issuer="http://unused") as platform:
        write_session(cli_case.home, platform.url)
        result = cli_case.run_cli(["whoami"], timeout=30)

    assert result.returncode == 0, _said(result)
    assert "Environment: Stage 2 (stage-2)" in result.stdout


def test_context_says_where_each_environment_comes_from(cli_case: CliCase):
    _fake_app(cli_case)

    result = cli_case.run_cli(["context"])

    assert result.returncode == 0, _said(result)
    assert "from the controller at deploy.example.com" in _said(result)
