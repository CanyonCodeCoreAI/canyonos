#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

# Runs the E2E check on `target: venv`, without Docker, in a temporary HOME, so your own
# ~/.canyonos is never touched: each workflow's cases and each scenario, $JOBS at a time
# (default 5) sharing one CanyonOS API, leaving out the ones in docker_only.txt. One suite
# runs in the foreground. Needs uv, bun and redis-server. Secrets come from the
# environment or tests/e2e/.env. Artifacts and each suite's output land in $E2E_ARTIFACTS_DIR (default:
# a temp directory printed at the end).
#
# Usage: [JOBS=n] tests/e2e/venv.sh [<workflow> | scenarios | scenarios/<file>.py] [pytest args...]

set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/../.."

SKIP=()
while read -r id _; do
  [[ -z $id || $id == \#* ]] || SKIP+=("$id")
done <tests/e2e/docker_only.txt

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
run_suites() {
  local suite
  for suite in "$@"; do
    while [[ ${#running[@]} -ge ${JOBS:-5} ]]; do
      sleep 2
      reap
    done
    run_suite "$suite" >"$ARTIFACTS_DIR/$(basename "$suite" .py).log" 2>&1 &
    running+=("$!:$suite:$(date +%s)")
    echo "==> $suite"
    # The first deploy starts the CanyonOS API, which two deploys at once would both start.
    if [[ $suite == "${queue[0]}" ]]; then
      until curl -sf "http://127.0.0.1:$(jq -r .port "$HOME/.canyonos/venv/api.json" 2>/dev/null)/v1/readyz" >/dev/null 2>&1; do
        [[ -n $(jobs -rp) ]] || break
        sleep 1
      done
    fi
  done
  while [[ ${#running[@]} -gt 0 ]]; do
    sleep 2
    reap
  done
}
mkdir -p "$ARTIFACTS_DIR"
run_suites "${queue[@]}"
# Each failed suite runs once more after the rest; passing then, it is flaky and does not fail the run.
retry=(${failed[@]+"${failed[@]}"})
failed=()
for suite in ${retry[@]+"${retry[@]}"}; do
  name=$(basename "$suite" .py)
  mkdir -p "$ARTIFACTS_DIR/first-attempt"
  mv "$ARTIFACTS_DIR/$name" "$ARTIFACTS_DIR/$name.log" "$ARTIFACTS_DIR/first-attempt/"
done
run_suites ${retry[@]+"${retry[@]}"}
for suite in ${retry[@]+"${retry[@]}"}; do
  [[ " ${failed[*]-} " == *" $suite "* ]] || {
    echo "::warning title=Flaky E2E scenario::$suite failed, then passed on retry"
    echo "- $suite: failed, then passed on retry" >>"${GITHUB_STEP_SUMMARY:-/dev/null}"
  }
done
# Each suite's pytest output is in its own log, so copy its failing tests and result line into this one.
for suite in ${failed[@]+"${failed[@]}"}; do
  grep -E '^(FAILED|ERROR) |^=+ .* in [0-9.]+s' "$ARTIFACTS_DIR/$(basename "$suite" .py).log" || true
done
[[ ${#failed[@]} -eq 0 ]] || { echo "Failed: ${failed[*]}"; exit 1; }
