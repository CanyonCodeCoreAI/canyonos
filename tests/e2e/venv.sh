#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

# Runs the E2E check on `target: venv`, without Docker, in a temporary HOME, so your own
# ~/.canyonos is never touched: each workflow's cases and each scenario, $JOBS at a time
# (default 5) sharing one CanyonOS API, leaving out the ones in SKIP. One suite runs in
# the foreground. Needs uv, bun and redis-server. Secrets come from the environment or
# tests/e2e/.env. Artifacts and each suite's output land in $E2E_ARTIFACTS_DIR (default:
# a temp directory printed at the end).
#
# Usage: [JOBS=n] tests/e2e/venv.sh [<workflow> | scenarios | scenarios/<file>.py] [pytest args...]

set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/../.."

# What venv doesn't run, by node ID or workflow folder.
SKIP=(
  # Checks Docker or Kubernetes, or Redis users and password rotation, which venv's Redis lacks.
  tests/e2e/cases/test_1_cli.py::test_containers_up
  tests/e2e/cases/test_1_cli.py::test_status_json_counts_every_replica
  tests/e2e/cases/test_1_cli.py::test_only_the_global_controller_gets_the_key_hash
  tests/e2e/cases/test_1_redis_users.py
  tests/e2e/cases/test_1_tls.py
  tests/e2e/cases/test_3_api.py::test_the_dashboard_page_and_its_api_proxy_serve_the_trace
  tests/e2e/cases/test_3_api.py::test_the_dashboard_proxy_passes_the_key_on
  tests/e2e/cases/test_3_api.py::test_the_api_holds_only_the_deploy_key_hash
  tests/e2e/cases/test_7_gateway.py
  tests/e2e/cases/test_9_crash.py
  tests/e2e/cases/test_9_no_silent_loss.py::test_a_request_finished_while_the_database_is_out_is_stored_once_it_is_back
  tests/e2e/cases/test_9_redis_memory.py
  tests/e2e/cases/test_9_redis_pause.py
  tests/e2e/cases/test_9_redis_rotation.py
  tests/e2e/cases/test_9_teardown.py
  tests/e2e/scenarios/test_cli.py::test_validate_runs_in_the_core_image_without_core_installed
  tests/e2e/scenarios/test_concurrency.py
  tests/e2e/scenarios/test_external_database.py
  tests/e2e/scenarios/test_finishing_restart.py
  tests/e2e/scenarios/test_human_input.py::test_workflow_pauses_for_an_answer_and_resumes
  tests/e2e/scenarios/test_human_input.py::test_a_root_call_sent_again_runs_once_unless_it_is_a_rerun
  tests/e2e/scenarios/test_logs.py::test_lines_read_while_the_database_is_down_still_reach_the_dashboard
  tests/e2e/scenarios/test_model_access.py
  tests/e2e/scenarios/test_redis_upgrade.py
  tests/e2e/scenarios/test_restart_and_stop_all.py
  tests/e2e/scenarios/test_shared_dashboard.py
  tests/e2e/scenarios/test_shared_stack.py
  tests/e2e/scenarios/test_starter.py::test_new_app_agent_gets_no_database_url
  tests/e2e/scenarios/test_starter.py::test_agent_imports_packages_that_load_system_libraries
  tests/e2e/scenarios/test_starter.py::test_unlaunchable_replica_names_its_agent
  tests/e2e/scenarios/test_stop_and_clean.py
  tests/e2e/scenarios/test_toy_mode.py
  # Needs a replica per agent: venv runs a workflow's agents in one `<workflow>.toy` replica.
  tests/e2e/cases/test_1_cli.py::test_logs
  tests/e2e/cases/test_3_api.py::test_traces_hold_the_query_on_its_replicas
  tests/e2e/cases/test_3_api.py::test_replicas_report_the_routed_ones
  tests/e2e/cases/test_3_api.py::test_logs_come_from_agent_replicas
  tests/e2e/cases/test_4_actions.py
  tests/e2e/cases/test_8_sync.py::test_sync_scales_the_agents_without_redeploying
  tests/e2e/cases/test_8_sync.py::test_status_names_an_agent_that_cannot_start
  tests/e2e/scenarios/test_governance.py::test_a_stopped_requirement_refuses_its_dependent
  tests/e2e/scenarios/test_governance.py::test_a_root_call_whose_requirement_is_down_gets_a_403
  tests/e2e/scenarios/test_governance.py::test_a_scaling_policy_leaves_a_stopped_agent_stopped
  tests/e2e/scenarios/test_governance.py::test_a_crash_looping_requirement_counts_as_down
  tests/e2e/scenarios/test_human_input.py::test_a_stateful_replica_holds_a_request_until_it_is_cleaned_up
  tests/e2e/scenarios/test_human_input.py::test_a_stateful_replica_drains_until_its_request_is_cleaned_up
  tests/e2e/scenarios/test_rerun.py
  tests/e2e/scenarios/test_two_workflows.py
  # Venv bugs.
  tests/e2e/scenarios/test_crash_logs.py # a stopped replica's output is stored under `<workflow>.toy`, so `logs <agent>` never lists it
  tests/e2e/workflows/pr_review # the deploy returns before the agents count as up, so the first query gets DependencyDown
)

if [[ $# -eq 0 || $1 == -* ]]; then
  # The longest first, so the run doesn't end waiting on one of them.
  suites=(tests/e2e/workflows/context-propagation tests/e2e/workflows/helloworld
    tests/e2e/scenarios/test_{human_input,governance,request_limits}.py
    tests/e2e/workflows/* tests/e2e/scenarios/test_*.py)
else
  suites=("$1")
  shift
fi
[[ ${suites[0]} == scenarios ]] && suites=(tests/e2e/scenarios/test_*.py)
deselect=()
for id in "${SKIP[@]}"; do deselect+=(--deselect "$id"); done

# uv's caches stay where they are, or each run would download every package again.
UV_CACHE_DIR="${UV_CACHE_DIR:-$(uv cache dir)}"
UV_PYTHON_INSTALL_DIR="${UV_PYTHON_INSTALL_DIR:-$(uv python dir)}"
export UV_CACHE_DIR UV_PYTHON_INSTALL_DIR
ARTIFACTS_DIR="${E2E_ARTIFACTS_DIR:-$(mktemp -d)}"
# How often the CanyonOS API publishes spend, which test_governance.py waits for.
export WORKFLOWS_TICK_INTERVAL_MS=2000
TOOLS_CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/canyonos-e2e-tools"
HOME="$(mktemp -d)"
export HOME
mkdir -p "$TOOLS_CACHE" "$HOME/.canyonos"
ln -s "$TOOLS_CACHE" "$HOME/.canyonos/tools"

cleanup() {
  cp "$HOME/.canyonos/venv/api.log" "$ARTIFACTS_DIR/" 2>/dev/null || true
  # What a failed run left running: the API, Global Controllers, Redis and replicas.
  for pid in $(awk 1 "$HOME"/.canyonos/processes/*/pid 2>/dev/null) \
    $(jq -r .pid "$HOME"/.canyonos/venv/api.json "$HOME"/.canyonos/venv/workspace/*/.canyonos/controller.json 2>/dev/null); do
    kill -9 -- "-$pid" 2>/dev/null || kill -9 "$pid" 2>/dev/null || true
  done
  pkill -9 -f "$HOME" || true
  rm -rf "$HOME"
  echo "e2e artifacts: $ARTIFACTS_DIR"
}
trap cleanup EXIT

run_suite() {
  local suite=$1 tests artifacts
  if [[ $suite == scenarios/* ]]; then
    tests=("tests/e2e/$suite")
  else
    tests=(tests/e2e/cases --workflow="${suite#workflows/}")
  fi
  artifacts="$ARTIFACTS_DIR/$(basename "$suite" .py)"
  # Exit code 5: the arguments select none of this suite's tests.
  uv run --frozen pytest "${tests[@]}" --target=venv "${deselect[@]}" \
    --artifacts-dir="$artifacts" --junitxml="$artifacts/junit.xml" \
    --basetemp="$HOME/pytest-$(basename "$suite" .py)" \
    -o junit_family=xunit2 -p no:cacheprovider ${pytest_args[@]+"${pytest_args[@]}"} ||
    [[ $? -eq 5 ]]
}

pytest_args=("$@")
queue=()
for suite in "${suites[@]}"; do
  suite="${suite#tests/e2e/}"
  [[ $suite == */* ]] || suite="workflows/$suite"
  [[ " ${SKIP[*]} " == *" tests/e2e/$suite "* || " ${queue[*]-} " == *" $suite "* ]] ||
    queue+=("$suite")
done

if [[ ${#queue[@]} -eq 1 ]]; then
  echo "==> ${queue[0]}"
  run_suite "${queue[0]}"
  exit
fi

failed=()
running=() # pid:suite:start
reap() {
  local entry pid suite start still=()
  for entry in ${running[@]+"${running[@]}"}; do
    IFS=: read -r pid suite start <<<"$entry"
    if jobs -rp | grep -qx "$pid"; then
      still+=("$entry")
    elif wait "$pid"; then
      echo "PASS $suite ($(($(date +%s) - start))s)"
    else
      echo "FAIL $suite ($(($(date +%s) - start))s): $ARTIFACTS_DIR/$(basename "$suite" .py).log"
      failed+=("$suite")
    fi
  done
  running=(${still[@]+"${still[@]}"})
}
mkdir -p "$ARTIFACTS_DIR"
for suite in "${queue[@]}"; do
  while [[ ${#running[@]} -ge ${JOBS:-5} ]]; do
    sleep 2
    reap
  done
  run_suite "$suite" >"$ARTIFACTS_DIR/$(basename "$suite" .py).log" 2>&1 &
  running+=("$!:$suite:$(date +%s)")
  echo "==> $suite"
  # The first deploy starts the CanyonOS API, which two deploys at once would both start.
  if [[ $suite == "${queue[0]}" ]]; then
    until curl -sf "http://127.0.0.1:$(jq -r .port "$HOME/.canyonos/venv/api.json" 2>/dev/null)/v1/healthz" >/dev/null 2>&1; do
      [[ -n $(jobs -rp) ]] || break
      sleep 1
    done
  fi
done
while [[ ${#running[@]} -gt 0 ]]; do
  sleep 2
  reap
done
[[ ${#failed[@]} -eq 0 ]] || { echo "Failed: ${failed[*]}"; exit 1; }
