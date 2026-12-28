#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only
#
# End-to-end test of CanyonOS on Kubernetes, on the kind cluster scripts/kind/up.sh
# makes. It builds CanyonOS's images with `bun run canyonos:dev --images-only`,
# installs them with scripts/kind/operator.sh (the operator, then the chart with the
# in-cluster builder, the CanyonOS API and the dashboard), then, as a user who may only
# edit one namespace, deploys examples/helloworld's workflow group with `target: kubernetes`
# and `canyonos deploy helloworld` from the container's checkout venv. It checks that:
#   - `canyonos deploy --api-key` hands the CanyonBuild and the CanyonProject the key's
#     sha256 and neither holds the key itself; `deploy --no-api-key` opens the workflow
#     group's calls, and CANYONOS_API_KEY sets the key for one deploy;
#   - the builds' core commands start in a namespace with a `canyonos-redis` Service, as
#     an operator from before projects shared a namespace made, which makes their pods'
#     CANYONOS_REDIS_PORT a `tcp://` link;
#   - `deploy` refuses an empty kubernetes: block, saying what to add, and a config that is not valid YAML
#     is refused rather than taken for a Docker workflow group;
#   - `deploy` refuses two agents whose images get one name on Kubernetes (`HelloAgent` and
#     `_HelloAgent`), naming both;
#   - a workflow call through the CanyonOS API needs the workflow group's API key: none
#     is 401 auth.missing_key, another one 401 auth.invalid_key, `canyonos query` sends
#     the key and never shows it, and a deploy with a new key refuses the old one;
#   - one workflow group runs per namespace: another one, from another folder or from
#     one of the same name, is refused before anything of it is written, stopping it
#     leaves the first alone, a CanyonProject applied by hand reports NamespaceInUse,
#     and the first one's objects stay as they were and it keeps answering;
#   - an agent runs with a read-only root: a write to a relative path, into /app, fails
#     as read-only, while /tmp, an emptyDir of the operator's agentTmpSize, takes one;
#     the deploy warns about that write, as `canyonos validate` does, and goes on;
#   - the deploy forwards the CanyonOS API to 127.0.0.1:8080, calls reach the workflow
#     again once its agent's pod is replaced, and `canyonos serve` keeps the
#     dashboard on 8081 and returns, and another project's serve keeps it there;
#   - `status` fails when the cluster cannot be reached, `status --json`
#     still prints its report, and `stop` still closes the forwards;
#   - every agent image is named as any registry takes it, OpenShift's included (one
#     separator at a time: <group>-<workflow>.<agent>);
#   - requests through the CanyonOS API complete at /<workflow_id>, the URL
#     `status --json` gives, as on Docker, with no endpoint, Service, Ingress or
#     port-forward of the workflow group's own; an unknown request 404s at once;
#   - in a workflow group of two workflows, a code change in one rolls only its agents
#     out, while the other keeps its pods and answers every request, and the
#     CanyonProject and Redis stay; the rollout runs after the deploy hands it over, so
#     `deploy --detach` returns while it rolls; deploying one of them alone takes the other's agents
#     and .env Secret out, and nothing else;
#   - the CanyonOS API, restarted, still knows the running workflow group;
#   - the CanyonOS API lists the project's workflow by its own id, never the workflow
#     group's, reads its Redis and receives its telemetry; it holds no chart-wide
#     key: the workflow group's routes take its own key, the hash its CanyonProject
#     carries, also after the API restarts, refuse a request with no key or another
#     one, and read and change with it; /v1/workflows with no key leaves the workflow
#     out; its /v1/readyz reports the database ok and Docker disabled;
#   - the project's Redis and a replica's gRPC refuse a plaintext client, a TLS client
#     with no certificate and one another CA signed, and take the project's client
#     certificate, so the requests and the API's reads above went over mutual TLS;
#   - `canyonos config rotate-redis-password` moves every pod to a new Redis password without
#     restarting Redis, the old password stops working, `status` reports it rotated, and
#     requests still work;
#   - a call fails with an error within a minute when the agent replica running it
#     crashes and restarts in its pod, when the replica running the request's root call
#     does, when its pod is deleted at once and recreated
#     under the same name, and, with the operator's maxDrainSeconds, when its pod is
#     deleted and drains; requests work again once the replica is back;
#   - when the workflow group's Redis pod is deleted and recreated, a call running
#     meanwhile still finishes, requests work within a minute of Redis being back, Redis
#     keeps its data, and no other pod restarts;
#   - `canyonos stop <name>`, from another folder, stops it on the cluster and closes both
#     forwards, and `canyonos clean` removes the project and
#     leaves the namespace;
#   - with `deploy_mode: toy`, one agent StatefulSet runs the project and answers; it
#     has an image_pull_secret, which the build takes and still pushes with (it reads
#     the Secret and writes its own docker config), and which the pods name to pull
#     with; and the builds' ServiceAccount canyonos-build goes with the last build.
#     The kind registry takes any login or none, so this does not prove the Secret's
#     credentials are the ones the push used;
#   - a deploy whose agent can't start says the agent's error and the line that raised it.
#
# Usage: scripts/kind/e2e.sh [recovery|api|workflows]   (all of them by default;
# CANYONOS_KIND_CLUSTER names another cluster than canyonos)
# Needs docker, kind, kubectl, bun and git on this machine; everything else runs in a
# container on the kind network, so it runs the same on Linux, macOS, Windows (Git Bash)
# and in CI.
set -euo pipefail
export MSYS_NO_PATHCONV=1

CLUSTER_NAME="${CANYONOS_KIND_CLUSTER:-canyonos}"
REGISTRY="localhost:5001"
NS="canyonos-e2e"
KUBECTL_VERSION="v1.36.0"
# canyonos_shared's UV_VERSION, which `bun run copied-values:check` checks this against.
UV_VERSION="0.13.8"
# The operator's maxDrainSeconds (operator.sh), which the replica-loss checks time.
MAX_DRAIN_SECONDS=45

log() { printf '\n== %s\n' "$*"; }

# ------------------------------------------------------------------------------------
# Inside the container: the test itself.
# ------------------------------------------------------------------------------------
setup() {
  ADMIN="/kube/admin"
  DEPLOYER="/tmp/deployer"
  ADMIN_TOKEN="/tmp/admin-token"
  fail() {
    echo "FAIL: $*" >&2
    KUBECONFIG="${ADMIN}" kubectl get pods -A -o wide >&2 || true
    KUBECONFIG="${ADMIN}" kubectl -n canyonos-system logs deploy/canyonos-controller-manager --tail=40 >&2 || true
    # The CanyonOS API runs every deploy: its Bun process, and the core commands it queues.
    for container in api core; do
      KUBECONFIG="${ADMIN}" kubectl -n canyonos logs deploy/canyonos-api -c "${container}" \
        --tail=80 --prefix >&2 || true
    done
    exit 1
  }
  as_admin() { KUBECONFIG="${ADMIN}" "$@"; }
  as_deployer() { KUBECONFIG="${DEPLOYER}" "$@"; }

  log "Tools"
  export DEBIAN_FRONTEND=noninteractive
  apt-get -qq update >/dev/null && apt-get -qq install -y curl >/dev/null
  pip install -q --root-user-action=ignore --disable-pip-version-check "uv==${UV_VERSION}"
  arch="$(dpkg --print-architecture)"
  curl -fsSLo /usr/local/bin/kubectl "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${arch}/kubectl"
  chmod +x /usr/local/bin/kubectl
  # The checkout as it is, uncommitted changes included, without build outputs: the
  # files listed on the host, since git cannot follow a worktree's host path from here.
  mkdir -p /w
  tar -C /src --null -T /kube/files -cf - | tar -C /w -xf -
  (cd /w && uv sync --locked -q)

  log "A namespace and a user who may only edit it"
  # A failed run's project can take the operator's five-minute teardown give-up to go.
  as_admin kubectl delete namespace "${NS}" --ignore-not-found --timeout=10m >/dev/null
  as_admin kubectl create namespace "${NS}" >/dev/null
  as_admin kubectl -n "${NS}" create serviceaccount deployer >/dev/null
  as_admin kubectl -n "${NS}" create rolebinding deployer --clusterrole=edit --serviceaccount="${NS}:deployer" >/dev/null
  # Kubernetes sets CANYONOS_REDIS_PORT=tcp://<its address> in every pod here that does
  # not set it itself, as the builds do not: their core commands must still start.
  as_admin kubectl -n "${NS}" create service clusterip canyonos-redis --tcp=6379:6379 >/dev/null
  server="$(as_admin kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}')"
  ca="$(as_admin kubectl config view --raw --minify -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')"
  token="$(as_admin kubectl -n "${NS}" create token deployer --duration=1h)"
  cat > "${DEPLOYER}" <<EOF
apiVersion: v1
kind: Config
clusters: [{name: kind, cluster: {server: "${server}", certificate-authority-data: "${ca}"}}]
users: [{name: deployer, user: {token: "${token}"}}]
contexts: [{name: deployer, context: {cluster: kind, user: deployer, namespace: ${NS}}}]
current-context: deployer
EOF
  [ "$(as_deployer kubectl auth can-i get crds 2>/dev/null)" = "no" ] || fail "the deployer may read CRDs"
  # The CanyonOS API accepts only token logins, and kind's admin signs in with a certificate.
  as_admin kubectl -n "${NS}" create serviceaccount admin >/dev/null
  as_admin kubectl create clusterrolebinding canyonos-e2e-admin --clusterrole=cluster-admin \
    --serviceaccount="${NS}:admin" --dry-run=client -o yaml | as_admin kubectl apply -f - >/dev/null
  sed "s|${token}|$(as_admin kubectl -n "${NS}" create token admin --duration=1h)|" "${DEPLOYER}" > "${ADMIN_TOKEN}"

  log "canyonos deploy (as the deployer)"
  cp -r /w/examples/helloworld /hw
  printf 'EXAMPLE=1\n' > /hw/helloworld/.env
  # For the replica-loss checks: "crash" ends the replica's process in the middle of
  # the call, with no cleanup, as an OOM kill does; "sleep" keeps the call running past
  # MAX_DRAIN_SECONDS, and no longer: a drained replica exits once its calls return.
  # For the Redis restart check: "nap" answers after 40 seconds.
  # For the read-only root check: "write" says how a write to a relative path, which
  # lands in /app, and one to /tmp went.
  cat >> /hw/helloworld/agents/hello_agent.py <<'PY'


import os as _os
import time as _time

_hello = HelloAgent.hello


def _tried(write):
    try:
        write()
    except OSError as error:
        return error.strerror
    return "written"


def _hello_or_stop(self, name: str) -> str:
    if name == "write":
        relative = _tried(lambda: open("note.txt", "w").close())
        tmp = _tried(lambda: open("/tmp/note.txt", "w").close())
        return f"relative: {relative}; /tmp: {tmp}"
    if name == "crash":
        _time.sleep(3)
        _os._exit(1)
    if name == "sleep":
        _time.sleep(75)
    if name == "nap":
        _time.sleep(40)
    return _hello(self, name)


HelloAgent.hello = _hello_or_stop
PY
  # For the root call check: "crash-root" ends the process of the Workflow replica the
  # CanyonOS API sent the call to, before it calls HelloAgent.
  cat >> /hw/helloworld/agents/workflow.py <<'PY'


import os as _os
import time as _time

_main = Workflow.main


def _main_or_stop(self, query: str = "World"):
    if query == "crash-root":
        _time.sleep(3)
        _os._exit(1)
    return _main(self, query)


Workflow.main = _main_or_stop
PY
  # Development mode (no usage events, no upgrade check) naming the release image,
  # so the build runs the canyonos-core image the operator was installed with.
  export CANYONOS_ENV=development CANYONOS_USAGE_URL=""
  CANYONOS_CORE_IMAGE="$(cd /w && uv run --no-sync python -c 'from canyonos import env; print(env.PROD_CORE_IMAGE)')"
  export CANYONOS_CORE_IMAGE
  canyonos() { (cd /hw && KUBECONFIG="${DEPLOYER}" /w/.venv/bin/canyonos "$@"); }
  canyonos_in() {  # kubeconfig, project folder, then the command; never waits on a prompt
    local kubeconfig="$1" dir="$2"
    shift 2
    (cd "${dir}" && KUBECONFIG="${kubeconfig}" COLUMNS=200 timeout 600 /w/.venv/bin/canyonos "$@" </dev/null)
  }
  api_key="kind-e2e-key-7f3a9c"
  sha256() { printf %s "$1" | sha256sum | cut -d' ' -f1; }
  workflow_up() {  # API URL, workflow_id, API key or "" for none: wait until the API knows the
    # workflow and takes the key, which a call missing its argument proves with a 400
    # without sending anything to the workflow
    local code="" header=()
    [ -n "$3" ] && header=(-H "Authorization: Bearer $3")
    for _ in $(seq 60); do
      code="$(curl -s -m 5 -o /tmp/probe.json -w '%{http_code}' -X POST "${header[@]}" \
        -H 'Content-Type: application/json' -d '{}' "$1/$2")"
      [ "${code}" = 400 ] && return 0
      sleep 2
    done
    echo "last answer ${code}: $(cat /tmp/probe.json 2>/dev/null)"
    return 1
  }
  kubernetes_block() {  # workflow group folder, namespace: deploy it to that namespace
    sed -i 's/^target: docker$/target: kubernetes/' "$1/workflow_group.yaml"
    printf 'kubernetes:\n  namespace: %s\n  registry: %s\n' "$2" "${REGISTRY}" >> "$1/workflow_group.yaml"
  }

  record_of() {  # folder deployed from: the workflow_group.yaml of the record its deploy made
    /w/.venv/bin/python -c '
import glob, os, sys, yaml
inside = sys.argv[1].rstrip("/") + "/"
for path in glob.glob(os.path.expanduser("~/.canyonos/workflows/*/workflow_group.yaml")):
    workflows = (yaml.safe_load(open(path)) or {}).get("workflows") or {}
    if any(entry["path"].startswith(inside) for entry in workflows.values()):
        print(path)' "$1"
  }
  workflow_in() {  # folder deployed from: the name the deploy gave its one workflow
    # The folder's name and the start of its workflow_id, as in helloworld-3f9a2c1b.
    /w/.venv/bin/python -c 'import sys, yaml; print(*yaml.safe_load(open(sys.argv[1]))["workflows"])' \
      "$(record_of "$1")"
  }
  workflow_id_in() {  # folder deployed from: its one workflow's workflow_id
    /w/.venv/bin/python -c 'import sys, yaml; print(*(w["workflow_id"] for w in yaml.safe_load(open(sys.argv[1]))["workflows"].values()))' \
      "$(record_of "$1")"
  }
}

refusals() {
  log "deploy refuses an empty kubernetes: block"
  cp -r /w/examples/helloworld /tmp/Empty_Block
  sed -i 's/^target: docker$/target: kubernetes/' /tmp/Empty_Block/workflow_group.yaml
  printf 'kubernetes:\n  # namespace: later\n' >> /tmp/Empty_Block/workflow_group.yaml
  said="$(canyonos_in "${ADMIN_TOKEN}" /tmp/Empty_Block deploy helloworld 2>&1)" && fail "deploy passed an empty kubernetes: block"
  echo "${said}" | grep -q "kubernetes: section is missing or empty" \
    || fail "deploy did not name the empty kubernetes: block: ${said}"
  echo "${said}" | grep -qF "add one with \`namespace\` and \`registry\` to the workflow group's \`workflow_group.yaml\`" \
    || fail "deploy did not say what to add to the kubernetes: block: ${said}"

  log "deploy refuses two agents whose images get one name"
  cp -r /w/examples/helloworld /tmp/Image_Clash
  kubernetes_block /tmp/Image_Clash image-clash
  printf '\n\nclass _HelloAgent(HelloAgent):\n    pass\n' >> /tmp/Image_Clash/helloworld/agents/hello_agent.py
  /w/.venv/bin/python - /tmp/Image_Clash/helloworld/config/workflow_config.yaml <<'PY'
import sys
import yaml
path = sys.argv[1]
with open(path) as f:
    config = yaml.safe_load(f)
config["agents"].append({**next(a for a in config["agents"] if a["name"] == "HelloAgent"), "name": "_HelloAgent"})
with open(path, "w") as f:
    yaml.safe_dump(config, f, sort_keys=False)
PY
  said="$(canyonos_in "${ADMIN_TOKEN}" /tmp/Image_Clash deploy helloworld 2>&1)" \
    && fail "deploy passed two agents whose images get one name"
  echo "${said}" | grep -q "_HelloAgent' gets the same image name on Kubernetes as '[^']*HelloAgent'" \
    || fail "deploy did not name the agents whose images get one name: ${said}"

  log "a config that is not valid YAML is refused, not taken for a Docker project"
  cp -r /w/examples/helloworld /tmp/Bad_Yaml
  sed -i 's/^target: docker$/target: kubernetes/' /tmp/Bad_Yaml/workflow_group.yaml
  printf 'kubernetes: [\n' >> /tmp/Bad_Yaml/workflow_group.yaml
  said="$(canyonos_in "${ADMIN}" /tmp/Bad_Yaml stop 2>&1)" && fail "stop passed with a config that is not YAML: ${said}"
  echo "${said}" | grep -q "Could not read" || fail "stop did not say it could not read the config: ${said}"
}

first_deploy() {
  kubernetes_block /hw "${NS}"
  # A receiver a config written for Docker names, which no cluster reaches.
  printf 'otel:
  destinations:
    - name: docker-host
      protocol: http
      endpoint: http://host.docker.internal:4318
'     >> /hw/workflow_group.yaml

  # The CanyonBuild is deleted once it succeeds: watch it while the deploy runs.
  as_deployer kubectl -n "${NS}" get canyonbuilds --watch -o yaml >/tmp/canyonbuilds.yaml 2>/dev/null &
  build_watch=$!
  canyonos deploy helloworld --api-key "${api_key}" 2>&1 | tee /tmp/deploy.log || fail "deploy"
  kill "${build_watch}" 2>/dev/null || true

  log "The project takes the key's sha256, and the key itself never reached the cluster"
  grep -q "apiKeyHash: $(sha256 "${api_key}")" /tmp/canyonbuilds.yaml \
    || fail "the CanyonBuild carried no key hash: $(cat /tmp/canyonbuilds.yaml)"
  hash="$(as_deployer kubectl -n "${NS}" get canyonproject -o jsonpath='{.items[0].spec.auth.apiKeyHash}')"
  [ "${hash}" = "$(sha256 "${api_key}")" ] || fail "spec.auth.apiKeyHash is ${hash:-unset}, not the key's sha256"
  grep -qF "${api_key}" /tmp/canyonbuilds.yaml && fail "the CanyonBuild holds the API key"
  as_deployer kubectl -n "${NS}" get canyonproject -o yaml | grep -qF "${api_key}" \
    && fail "the CanyonProject holds the API key"
  record="$(record_of /hw)"
  [ -n "${record}" ] || fail "the deploy made no record under ~/.canyonos/workflows for /hw"
  project_id="$(grep -E '^workflow_group_id:' "${record}" | awk '{print $2}')" \
    || fail "${record} has no workflow_group_id"
  workflow="$(workflow_in /hw)"
  [ -n "${workflow}" ] || fail "the deploy wrote no workflow to ${record}"
  # The workflow's calls and its routes take its own id, never the workflow group's.
  workflow_id="$(workflow_id_in /hw)"
  [ -n "${workflow_id}" ] || fail "the deploy wrote no workflow_id for ${workflow} to ${record}"
  # The deploy forwards the CanyonOS API to 127.0.0.1:8080, where the workflow is called.
  said="$(workflow_up http://127.0.0.1:8080 "${workflow_id}" "${api_key}")" \
    || fail "the CanyonOS API on 127.0.0.1:8080 does not take the workflow's calls: ${said}"

  log "The workflow group has no endpoint: the CanyonOS API sends its calls straight to its agents"
  project="$(as_deployer kubectl -n "${NS}" get canyonprojects -o jsonpath='{.items[0].metadata.name}')"
  left="$(as_admin kubectl -n "${NS}" get "service/${project}-canyonos-endpoint" \
    "ingress.networking.k8s.io/${project}-canyonos-endpoint" "service/${project}-endpoint" \
    "statefulset/${project}-endpoint" --ignore-not-found -o name)"
  [ -z "${left}" ] || fail "the workflow group still has endpoint objects: ${left}"

  # A port-forward ends with its pod: the forward opens again until it is stopped. As the
  # deployer, who may port-forward to the CanyonOS API.
  (
    trap 'kill "${child:-}" 2>/dev/null; exit 0' TERM
    while true; do
      KUBECONFIG="${DEPLOYER}" kubectl -n canyonos port-forward svc/canyonos-api 18081:8080 >/dev/null 2>&1 &
      child=$!
      wait "${child}" || true
      sleep 1
    done
  ) &
  api_forward=$!
  api="http://127.0.0.1:18081"
  api_call() {  # method, path, API key or "", JSON body or nothing: the status; the body in /tmp/api.json
    local code="" header=() body=()
    [ -n "$3" ] && header=(-H "Authorization: Bearer $3")
    [ -n "${4:-}" ] && body=(-H 'Content-Type: application/json' -d "$4")
    for _ in $(seq 30); do  # 000 while the forward opens again
      code="$(curl -s -m 10 -o /tmp/api.json -w '%{http_code}' -X "$1" "${header[@]}" "${body[@]}" "${api}$2")"
      [ "${code}" != 000 ] && break
      sleep 2
    done
    echo "${code}"
  }

  log "A workflow call with no key or another one is refused"
  code="$(api_call POST "/${workflow_id}" "" '{"query": "no key"}')"
  [ "${code}" = 401 ] && grep -q auth.missing_key /tmp/api.json \
    || fail "no key answered ${code}: $(cat /tmp/api.json)"
  code="$(api_call POST "/${workflow_id}" "not-${api_key}" '{"query": "another key"}')"
  [ "${code}" = 401 ] && grep -q auth.invalid_key /tmp/api.json \
    || fail "another key answered ${code}: $(cat /tmp/api.json)"

  log "The CanyonOS API answers an unknown request at once"
  took="$(curl -s -m 10 -o /dev/null -w '%{http_code} %{time_total}' -H "Authorization: Bearer ${api_key}" \
    http://127.0.0.1:8080/status/never-sent)"
  [ "${took%% *}" = 404 ] && awk -v s="${took##* }" 'BEGIN { exit !(s < 1) }' \
    || fail "an unknown request answered ${took} (status, seconds); it should be a 404 in under a second"

  canyonos status || fail "status"
  canyonos status --json | python -c 'import sys, json; json.load(sys.stdin)' \
    || fail "status --json is not JSON"
  canyonos logs --no-follow --tail 5 >/dev/null || fail "logs"
  # A replica is named <agent>-<8 hex>, from its pod's UID, as on Docker; logs take it too.
  replica="$(canyonos logs "${workflow}.HelloAgent" --no-follow --tail 1 --json \
    | python -c 'import sys, json; print(next(iter(json.load(sys.stdin)["logs"])))')" \
    || fail "logs ${workflow}.HelloAgent"
  [[ "${replica}" =~ ^${workflow}\.HelloAgent-[0-9a-f]{8}$ ]] || fail "replica ID ${replica} is not <agent>-<8 hex>"
  canyonos logs "${replica}" --no-follow --tail 5 >/dev/null || fail "logs ${replica}"

  requests() {  # with the API key, through the CanyonOS API's forward
    local ok=0 id sent answer
    workflow_up "${api}" "${workflow_id}" "${api_key}" || return 1
    for n in 1 2 3 4 5; do
      sent="$(curl -s -m 10 -w ' %{http_code}' -X POST "${api}/${workflow_id}" \
        -H "Authorization: Bearer ${api_key}" -H 'Content-Type: application/json' \
        -d "{\"query\": \"e2e ${n}\"}" || true)"
      id="$(echo "${sent% *}" | python -c 'import sys, json; print(json.load(sys.stdin)["request_id"])' 2>/dev/null || true)"
      [ -n "${id}" ] || echo "request ${n} answered ${sent}"
      for _ in $(seq 60); do
        answer="$(curl -s -m 5 -H "Authorization: Bearer ${api_key}" "${api}/status/${id}" || true)"
        case "${answer}" in *'"done"'*) ok=$((ok + 1)); break ;; esac
        sleep 0.5
      done
      case "${answer}" in *'"done"'*) ;; *) echo "request ${n} last status: ${answer}" ;; esac
    done
    echo "requests done: ${ok}/5"
    [ "${ok}" = 5 ]
  }
  query_status() {  # API key: the status a POST of one query answers with
    curl -s -m 10 -o /tmp/query.json -w '%{http_code}' -X POST "http://127.0.0.1:8080/${workflow_id}" \
      -H "Authorization: Bearer $1" -H 'Content-Type: application/json' -d '{"query": "e2e"}'
  }
}

recovery() {
  log "The agent's pod is replaced: requests below reach the workflow through its new one"
  agent="$(as_deployer kubectl -n "${NS}" get canyonagents -l "canyonos.canyoncode.ai/project=${project}" \
    -o jsonpath='{.items[0].metadata.name}')"
  selector="canyonos.canyoncode.ai/agent=${agent}"
  as_deployer kubectl -n "${NS}" delete pods -l "${selector}" --wait=true >/dev/null \
    || fail "could not delete the agent's pod"
  as_deployer kubectl -n "${NS}" wait pods -l "${selector}" --for=condition=Ready --timeout=5m >/dev/null \
    || fail "the agent's new pod is not ready"
  # The operator routes a replica just after its pod is ready, then marks its CanyonAgent ready.
  as_deployer kubectl -n "${NS}" wait "canyonagent/${agent}" --for=condition=Ready --timeout=1m >/dev/null \
    || fail "the agent's new pod is not routed"

  log "Agent images are named as every registry takes them, OpenShift's included"
  images="$(as_deployer kubectl -n "${NS}" get canyonagents -o jsonpath='{range .items[*]}{.spec.image}{"\n"}{end}')"
  [ -n "${images}" ] || fail "no CanyonAgent has an image"
  for image in ${images}; do
    case "${image}" in "${REGISTRY}"/*) ;; *) continue ;; esac  # only images the build pushed
    repository="${image#"${REGISTRY}"/}"
    repository="${repository%@*}"
    echo "${repository}" | grep -qE '^[a-z0-9]+([._-][a-z0-9]+)*$' \
      || fail "an agent image OpenShift's registry would refuse: ${image}"
  done

  log "Requests through the CanyonOS API"
  requests || fail "requests"

  log "An agent writes only to /tmp: its root, /app included, is read-only"
  grep -q "CANYON-RELATIVE-WRITE.*agents/hello_agent.py" /tmp/deploy.log \
    || fail "the deploy did not warn about hello_agent.py's write to a relative path: $(cat /tmp/deploy.log)"
  code="$(curl -s -m 10 -o /tmp/write.json -w '%{http_code}' -X POST "http://127.0.0.1:8080/${workflow_id}" \
    -H "Authorization: Bearer ${api_key}" -H 'Content-Type: application/json' -d '{"query": "write"}')"
  [ "${code}" = 202 ] || fail "the write call answered ${code}: $(cat /tmp/write.json)"
  id="$(python -c 'import json; print(json.load(open("/tmp/write.json"))["request_id"])')"
  answer=""
  for _ in $(seq 60); do
    answer="$(curl -s -m 5 -H "Authorization: Bearer ${api_key}" "http://127.0.0.1:8080/status/${id}")"
    case "${answer}" in *'"done"'*) break ;; esac
    sleep 0.5
  done
  echo "${answer}" | grep -q "relative: Read-only file system; /tmp: written" \
    || fail "an agent's writes to a relative path and to /tmp answered: ${answer}"
  tmp_sizes="$(as_admin kubectl -n "${NS}" get statefulsets \
    -l "canyonos.canyoncode.ai/project=${project},canyonos.canyoncode.ai/agent" \
    -o jsonpath='{range .items[*]}{.spec.template.spec.volumes[?(@.name=="tmp")].emptyDir.sizeLimit}{"\n"}{end}' \
    | sort -u)"
  [ "${tmp_sizes}" = 1Gi ] || fail "the agents' /tmp holds ${tmp_sizes:-no limit}, not the chart's 1Gi"

  log "The deploy's forward of the CanyonOS API takes the workflow at /<workflow_id>, the URL status gives, as on Docker"
  code="$(curl -s -m 10 -o /tmp/by-id.json -w '%{http_code}' -X POST "http://127.0.0.1:8080/${workflow_id}" \
    -H "Authorization: Bearer ${api_key}" -H 'Content-Type: application/json' -d '{"query": "by id"}')"
  [ "${code}" = 202 ] || fail "POST /${workflow_id} answered ${code}: $(cat /tmp/by-id.json)"
  id="$(python -c 'import json; print(json.load(open("/tmp/by-id.json"))["request_id"])')"
  answer=""
  for _ in $(seq 60); do
    answer="$(curl -s -m 5 -H "Authorization: Bearer ${api_key}" "http://127.0.0.1:8080/status/${id}")"
    case "${answer}" in *'"done"'*) break ;; esac
    sleep 0.5
  done
  echo "${answer}" | grep -q "Hello, by id! I'm the HelloAgent!" || fail "POST /${workflow_id} answered: ${answer}"
  canyonos status --json | grep -q "\"url\": \"[^\"]*/${workflow_id}\"" \
    || fail "status gives no /${workflow_id} URL: $(canyonos status --json | grep '"url"')"

  log "Replicas keep the replica contract, as on Docker: records, env, and the IDs calls carry"
  # As an admin: the check reads each pod's env with kubectl exec, and signs in to Redis as
  # the Global Controller does (the user that reads every key).
  redis_password="$(as_admin kubectl -n "${NS}" get secret "${project}-canyonos-redis" \
    -o go-template='{{index .data "controller-password" | base64decode}}')"
  # Its Redis takes only mutual TLS: the check presents the project's client certificate.
  client_tls=/tmp/client-tls
  mkdir -p "${client_tls}"
  for file in ca.crt tls.crt tls.key; do
    as_admin kubectl -n "${NS}" get secret "${project}-canyonos-tls-client" \
      -o jsonpath="{.data.${file//./\\.}}" | base64 -d > "${client_tls}/${file}"
  done
  KUBECONFIG="${ADMIN}" kubectl -n "${NS}" port-forward "svc/${project}-canyonos-redis" 16379:6379 >/dev/null 2>&1 &
  redis_forward=$!
  for _ in $(seq 40); do (echo >/dev/tcp/127.0.0.1/16379) 2>/dev/null && break; sleep 0.5; done
  rc=0
  KUBECONFIG="${ADMIN}" /w/.venv/bin/python /w/tests/e2e/replica_contract.py --namespace "${NS}" \
    --redis-port 16379 --redis-username controller --redis-password "${redis_password}" \
    --certificate-dir "${client_tls}" \
    --request-id "${id}" || rc=$?
  kill "${redis_forward}" 2>/dev/null || true
  [ "${rc}" = 0 ] || fail "the replicas break the replica contract (lines above)"

  log "A call fails within a minute when the replica running it crashes, is deleted, or drains"
  # The project's poll interval (the operator's default): each replica's heartbeat.
  poll_seconds=5
  # LocalController's HEARTBEAT_MISSED_LIMIT: missed heartbeats before its calls fail.
  heartbeat_missed_limit=6
  # The operator's preStop pause: a poll interval and a second (agentPreStop).
  prestop_seconds=$((poll_seconds + 1))
  # The minute the checks promise: twice the time a killed replica takes to go stale.
  lost_within=$((2 * heartbeat_missed_limit * poll_seconds))
  # How long the "crash" call runs before it exits (hello_agent.py above).
  crash_seconds=3
  crashed_within=$((lost_within + crash_seconds))
  # What maxDrainSeconds leaves the replica after its preStop pause (AgentEnv).
  drain_seconds=$((MAX_DRAIN_SECONDS - prestop_seconds))
  # The cap from the pod's deletion, and a heartbeat for the caller's replica to notice.
  drained_within=$((MAX_DRAIN_SECONDS + poll_seconds))
  helloagent_pod() {  # the name and UID of the project's HelloAgent pod
    as_admin kubectl -n "${NS}" get pods -l "canyonos.canyoncode.ai/project=${project}" \
      -o jsonpath='{range .items[*]}{.metadata.name} {.metadata.uid}{"\n"}{end}' | grep -- '-helloagent-' | head -1
  }
  call_hello() {  # name: the request_id of a workflow call that has HelloAgent greet it
    curl -s -m 10 -X POST "${api}/${workflow_id}" -H "Authorization: Bearer ${api_key}" \
      -H 'Content-Type: application/json' -d "{\"query\": \"$1\"}" \
      | python -c 'import sys, json; print(json.load(sys.stdin)["request_id"])'
  }
  fails_within() {  # request_id, seconds: the call ends within them, with the error a lost replica gives
    local deadline=$((SECONDS + $2)) answer=""
    while [ "${SECONDS}" -lt "${deadline}" ]; do
      answer="$(curl -s -m 5 -H "Authorization: Bearer ${api_key}" "${api}/status/$1" || true)"
      case "${answer}" in *'"status":"pending"'* | *'"status": "pending"'* | "") sleep 1 ;; *) break ;; esac
    done
    echo "${answer}" | grep -q "stopped before it finished" || { echo "after $2 s: ${answer}"; return 1; }
  }
  replaced() {  # old pod UID: wait until a new HelloAgent pod is ready and routed
    local pod uid
    for _ in $(seq 150); do
      read -r pod uid <<< "$(helloagent_pod)"
      if [ -n "${uid}" ] && [ "${uid}" != "$1" ] && as_admin kubectl -n "${NS}" wait "pod/${pod}" "canyonagent/${pod%-*}" \
          --for=condition=Ready --timeout=2s >/dev/null 2>&1; then
        return 0
      fi
      sleep 2
    done
    return 1
  }
  read -r pod uid <<< "$(helloagent_pod)"
  [ -n "${pod}" ] || fail "no HelloAgent pod of ${project}"
  # One replica, so the calls below run on the pod the checks stop.
  count="$(as_admin kubectl -n "${NS}" get pods -l "canyonos.canyoncode.ai/project=${project}" \
    -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' | grep -c -- '-helloagent-')"
  [ "${count}" = 1 ] || fail "HelloAgent runs ${count} replicas; the replica-loss checks need 1"
  # The process exits on its own, as when the kernel kills it for memory: the pod and its
  # address stay, and Kubernetes restarts the container in it.
  id="$(call_hello crash)" || fail "the crash call was not taken"
  fails_within "${id}" "${crashed_within}" || fail "a call to a replica that crashed did not fail within a minute"
  as_admin kubectl -n "${NS}" wait "pod/${pod}" "canyonagent/${pod%-*}" --for=condition=Ready --timeout=5m >/dev/null \
    || fail "the crashed HelloAgent replica did not come back"
  requests || fail "requests after a HelloAgent replica crashed"
  # The root call's own replica crashes: no other replica waits on it, so the Global
  # Controller ends the request.
  workflow_pod="$(as_admin kubectl -n "${NS}" get pods -l "canyonos.canyoncode.ai/project=${project}" \
    -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' | grep -- '-workflow-' | head -1)"
  [ -n "${workflow_pod}" ] || fail "no Workflow pod of ${project}"
  id="$(call_hello crash-root)" || fail "the crash-root call was not taken"
  fails_within "${id}" "${crashed_within}" || fail "a root call whose replica crashed did not fail within a minute"
  as_admin kubectl -n "${NS}" wait "pod/${workflow_pod}" "canyonagent/${workflow_pod%-*}" --for=condition=Ready --timeout=5m >/dev/null \
    || fail "the crashed Workflow replica did not come back"
  requests || fail "requests after a Workflow replica crashed"
  # Deleted at once: the StatefulSet recreates the pod under the same name and address.
  id="$(call_hello sleep)" || fail "the sleep call was not taken"
  sleep 5
  as_admin kubectl -n "${NS}" delete pod "${pod}" --grace-period=0 --force >/dev/null 2>&1 \
    || fail "could not delete ${pod}"
  fails_within "${id}" "${lost_within}" || fail "a call to a replica whose pod was deleted did not fail within a minute"
  replaced "${uid}" || fail "the deleted HelloAgent pod was not recreated"
  read -r pod uid <<< "$(helloagent_pod)"
  requests || fail "requests after a HelloAgent pod was recreated"
  # Deleted as a spot machine's reclaim deletes it: the replica drains for what the
  # operator's maxDrainSeconds leaves it and fails the call it still runs before then.
  drain="$(as_admin kubectl -n "${NS}" exec "${pod}" -- printenv CANYONOS_SHUTDOWN_GRACE_SECONDS)"
  [ "${drain}" = "${drain_seconds}" ] \
    || fail "maxDrainSeconds ${MAX_DRAIN_SECONDS} left the replica a drain of ${drain} s, not ${drain_seconds}"
  id="$(call_hello sleep)" || fail "the sleep call was not taken"
  sleep 5
  as_admin kubectl -n "${NS}" delete pod "${pod}" --wait=false >/dev/null || fail "could not delete ${pod}"
  fails_within "${id}" "${drained_within}" || fail "a call to a draining replica did not fail within maxDrainSeconds"
  replaced "${uid}" || fail "the drained HelloAgent pod was not recreated"
  requests || fail "requests after a HelloAgent pod drained"

  log "Agents ride out a restart of the workflow group's Redis"
  others() {  # every pod of the project but Redis, with its UID and restarts
    as_admin kubectl -n "${NS}" get pods -l "canyonos.canyoncode.ai/project=${project}" \
      -o jsonpath='{range .items[*]}{.metadata.name} {.metadata.uid} {.status.containerStatuses[*].restartCount}{"\n"}{end}' \
      | grep -v -- '-canyonos-redis-' | sort
  }
  before="$(others)"
  redis_uid="$(as_admin kubectl -n "${NS}" get pod "${project}-canyonos-redis-0" -o jsonpath='{.metadata.uid}')"
  id="$(call_hello nap)" || fail "the nap call was not taken"
  sleep 5
  as_admin kubectl -n "${NS}" delete pod "${project}-canyonos-redis-0" >/dev/null \
    || fail "could not delete the Redis pod"
  for _ in $(seq 90); do
    new_uid="$(as_admin kubectl -n "${NS}" get pod "${project}-canyonos-redis-0" \
      -o jsonpath='{.metadata.uid}' 2>/dev/null || true)"
    [ -n "${new_uid}" ] && [ "${new_uid}" != "${redis_uid}" ] && break
    sleep 2
  done
  [ -n "${new_uid}" ] && [ "${new_uid}" != "${redis_uid}" ] || fail "the Redis pod was not recreated"
  as_admin kubectl -n "${NS}" wait "pod/${project}-canyonos-redis-0" --for=condition=Ready \
    --timeout=3m >/dev/null || fail "the recreated Redis pod is not ready"
  # Redis replays its append-only file as its default user: one without the rights to
  # run a transaction drops every one, the operator's replica records and routing included.
  as_admin kubectl -n "${NS}" logs "${project}-canyonos-redis-0" | grep -q "AOF-loading-client" \
    && fail "Redis dropped writes from its append-only file: $(as_admin kubectl -n "${NS}" logs "${project}-canyonos-redis-0" | grep -m 1 AOF-loading-client)"
  back=${SECONDS}
  answer=""
  for _ in $(seq 120); do
    answer="$(curl -s -m 5 -H "Authorization: Bearer ${api_key}" "${api}/status/${id}" || true)"
    # On the request's status only: while Redis restarts the API answers "Request not
    # found" with an "error" field, which is not the call's end.
    case "${answer}" in
      *'"status":"done"'* | *'"status": "done"'* | *'"status":"error"'* | *'"status": "error"'*) break ;;
    esac
    sleep 1
  done
  echo "${answer}" | grep -Eq '"status": ?"done"' \
    || fail "the call running while Redis restarted did not finish: ${answer}"
  until requests; do
    [ $((SECONDS - back)) -lt 60 ] || fail "requests did not work within a minute of Redis being back"
    sleep 5
  done
  [ "$(others)" = "${before}" ] || fail "pods restarted with Redis: before
${before}
after
$(others)"

  log "Two workflow groups share a namespace: the second runs beside the first, which keeps running"
  first() {  # the first workflow group's CanyonProject and Redis pod, and its config's version
    as_deployer kubectl -n "${NS}" get "canyonproject/${project}" "pod/${project}-canyonos-redis-0" \
      -o jsonpath='{range .items[*]}{.metadata.uid} {end}'
    as_deployer kubectl -n "${NS}" get "configmap/${project}-config" -o jsonpath='{.metadata.resourceVersion}'
  }
  before="$(first)"
  cp -r /w/examples/helloworld /Second
  kubernetes_block /Second "${NS}"
  said="$(canyonos_in "${DEPLOYER}" /Second deploy helloworld --serve false --yes 2>&1)" \
    || fail "a second workflow group did not deploy beside the first: ${said}"
  second="$(as_deployer kubectl -n "${NS}" get canyonprojects \
    -o jsonpath="{range .items[?(@.metadata.name!='${project}')]}{.metadata.name}{end}")"
  [ -n "${second}" ] || fail "no second CanyonProject in ${NS}"
  for object in "statefulset/${second}-canyonos-redis" \
      "deployment/${second}-canyonos-gc" "networkpolicy/${second}-canyonos-pods"; do
    as_deployer kubectl -n "${NS}" get "${object}" >/dev/null 2>&1 || fail "the second workflow group has no ${object}"
  done
  requests || fail "requests to the first workflow group beside the second"
  # A folder of the first one's name: its objects would have the first one's names.
  mkdir -p /other && cp -r /w/examples/helloworld /other/hw
  kubernetes_block /other/hw "${NS}"
  said="$(canyonos_in "${DEPLOYER}" /other/hw deploy helloworld --serve false --yes 2>&1)" \
    && fail "a workflow group of the first one's name deployed into ${NS}: ${said}"
  echo "${said}" | grep -q "already runs the workflow group" || fail "the refusal did not say why: ${said}"
  canyonos_in "${DEPLOYER}" /other/hw stop >/dev/null || fail "stop of the refused workflow group"
  canyonos_in "${DEPLOYER}" /Second stop >/dev/null || fail "stop of the second workflow group"
  # A CanyonProject applied by hand runs too, on objects of its own name. Its route's
  # workflowID is upper case, which the CanyonOS API takes on Docker too.
  as_deployer kubectl -n "${NS}" apply -f - >/dev/null <<EOF || fail "the cluster refused an upper-case workflowID"
apiVersion: canyonos.canyoncode.ai/v1alpha1
kind: CanyonProject
metadata: {name: e2e-second}
spec:
  projectID: 00000000-0000-4000-8000-0000000000e2
  configRef: e2e-second
  endpoint: {routes: [{workflow: second, workflowID: 6F1E2D3C-0000-4000-8000-0000000000E2, agent: Workflow, method: main}]}
EOF
  found=""
  for _ in $(seq 30); do
    as_deployer kubectl -n "${NS}" get statefulset/e2e-second-canyonos-redis >/dev/null 2>&1 && { found=1; break; }
    sleep 2
  done
  [ -n "${found}" ] || fail "a second CanyonProject got no Redis of its own"
  as_deployer kubectl -n "${NS}" delete canyonproject e2e-second --timeout=120s >/dev/null \
    || fail "the second CanyonProject was not deleted"
  [ "$(first)" = "${before}" ] || fail "the first workflow group changed: ${before} -> $(first)"
  requests || fail "requests after the second workflow group stopped"
}

api() {
  log "canyonos query sends the workflow group's API key and never shows it"
  said="$(canyonos query 2>&1)" || fail "canyonos query: ${said}"
  echo "${said}" | grep -qF "${api_key}" && fail "canyonos query showed the API key: ${said}"

  log "The CanyonOS API lists the project, reads its Redis and receives its telemetry"
  for _ in $(seq 30); do
    as_admin kubectl -n canyonos get secret canyonos-api-projects \
      -o jsonpath='{.data.projects\.json}' 2>/dev/null | base64 -d | grep -q "${project_id}" && break
    sleep 2
  done
  # No chart-wide key: the workflow group's routes take its own key.
  group_key="${api_key}"
  chart_hash="$(as_admin kubectl -n canyonos get secret canyonos-api -o jsonpath='{.data.api-key-hash}')"
  [ -z "${chart_hash}" ] || fail "the chart's Secret still holds an api-key-hash"
  api_spec="$(as_admin kubectl -n canyonos get deploy canyonos-api -o yaml)"
  [[ "${api_spec}" == *CANYONOS_API_KEY_HASH* ]] && fail "the CanyonOS API still gets CANYONOS_API_KEY_HASH"

  log "The Global Controller sends telemetry over OTLP only: no CanyonOS API database, no receiver it cannot reach"
  gc_log="$(as_deployer kubectl -n "${NS}" logs "deploy/${project}-canyonos-gc" -c global-controller --tail=-1)"     || fail "could not read the Global Controller's log"
  [[ "${gc_log}" == *"CanyonOS API's database"* ]]     && fail "the Global Controller tried the CanyonOS API's database: $(grep -m1 "CanyonOS API's database" <<<"${gc_log}")"
  [[ "${gc_log}" == *"Skipping OTel destination docker-host"* ]]     || fail "the Global Controller did not leave out the host.docker.internal receiver"
  # The API finds the workflow groups running on the cluster again from their
  # CanyonProjects, each with its key's hash (spec.auth.apiKeyHash).
  as_admin kubectl -n canyonos rollout restart deploy/canyonos-api >/dev/null
  as_admin kubectl -n canyonos rollout status deploy/canyonos-api --timeout=5m >/dev/null \
    || fail "the CanyonOS API did not restart"
  restored=""
  for _ in $(seq 30); do
    said="$(canyonos status --json 2>/dev/null)" || true
    if echo "${said}" | python -c 'import sys, json; sys.exit(not json.load(sys.stdin)["running"])' 2>/dev/null; then
      restored=1
      break
    fi
    sleep 2
  done
  [ -n "${restored}" ] || fail "the restarted CanyonOS API lost the running workflow group: ${said}"
  log "A redeploy the restarted API refuses leaves the running workflow group as it was"
  # The restarted API holds none of the workflows' files. The group's PUT goes through,
  # its workflow's PUT is refused: what the API then holds is no deploy to act on.
  project_uid="$(as_deployer kubectl -n "${NS}" get "canyonproject/${project}" -o jsonpath='{.metadata.uid}')"
  mv /hw/helloworld/agents/hello_agent.py /tmp/hello_agent.py
  rc=0
  said="$(canyonos_in "${DEPLOYER}" /hw deploy helloworld --serve false --yes 2>&1)" || rc=$?
  mv /tmp/hello_agent.py /hw/helloworld/agents/hello_agent.py
  [ "${rc}" != 0 ] || fail "a deploy of a workflow with a schema error passed: ${said}"
  echo "${said}" | grep -q "CANYON-SCHEMA" || fail "the refusal named no schema error: ${said}"
  applied_upload() {  # the apply loop's last action once it applied the latest upload
    # The workflow group's routes take the deployer's Kubernetes login on this target.
    api_call GET "/v1/workflow-groups/${project_id}" "${token}" >/dev/null
    python -c '
import json, sys
status = json.load(open("/tmp/api.json"))
if status["applied_generation"] < status["generation"]:
    sys.exit(1)
print((status["last_apply"] or {}).get("action"))'
  }
  action=""
  for _ in $(seq 30); do action="$(applied_upload 2>/dev/null)" && break; sleep 2; done
  [ -n "${action}" ] || fail "the apply loop did not apply the refused upload: $(cat /tmp/api.json)"
  [ "${action}" = none ] || fail "the refused upload made the API ${action} the workflow group"
  [ "$(as_deployer kubectl -n "${NS}" get "canyonproject/${project}" -o jsonpath='{.metadata.uid}' 2>/dev/null)" = "${project_uid}" ] \
    || fail "the refused redeploy replaced or deleted the CanyonProject"
  requests || fail "requests after the refused redeploy"
  log "The CanyonOS API verifies the workflow group's key"
  code="$(api_call GET /v1/auth/status "")"
  [ "${code}" = 200 ] && python -c 'import json, sys; sys.exit(json.load(open("/tmp/api.json")) != {"api_key_required": True})' \
    || fail "/v1/auth/status answered ${code}: $(cat /tmp/api.json)"
  code="$(api_call GET /v1/workflows "not-${group_key}")"
  [ "${code}" = 401 ] && grep -q auth.invalid_key /tmp/api.json \
    || fail "/v1/workflows with another key answered ${code}: $(cat /tmp/api.json)"
  code="$(api_call GET /v1/auth/check "${group_key}")"
  [ "${code}" = 200 ] || fail "/v1/auth/check with the key answered ${code}: $(cat /tmp/api.json)"
  scaling="/v1/workflow-groups/${project_id}/workflows/${workflow_id}/scaling"
  code="$(api_call GET "${scaling}" "")"
  [ "${code}" = 401 ] && grep -q auth.missing_key /tmp/api.json \
    || fail "the workflow group's route with no key answered ${code}: $(cat /tmp/api.json)"
  code="$(api_call GET "${scaling}" "not-${group_key}")"
  [ "${code}" = 401 ] && grep -q auth.invalid_key /tmp/api.json \
    || fail "the workflow group's route with another key answered ${code}: $(cat /tmp/api.json)"
  # The chart runs the API without Docker: ready means its database is, and Docker is off.
  code="$(api_call GET /v1/readyz "")"
  [ "${code}" = 200 ] && python -c 'import json, sys; sys.exit(json.load(open("/tmp/api.json"))["checks"] != {"database": "ok", "docker": "disabled"})' \
    || fail "/v1/readyz answered ${code}: $(cat /tmp/api.json)"
  get() { curl -s -m 10 -H "Authorization: Bearer ${group_key}" "${api}$1"; }
  until_found() {  # path, text, what
    for _ in $(seq 40); do get "$1" | grep -q "$2" && return 0; sleep 5; done
    fail "$3: $(get "$1")"
  }
  until_found /v1/workflows "${workflow_id}" "the CanyonOS API does not list the project's workflow"
  get /v1/workflows | python -c 'import sys, json; sys.exit(sys.argv[1] in {w["id"] for w in json.load(sys.stdin)})' \
    "${project_id}" || fail "the CanyonOS API lists the workflow group ${project_id} as a workflow: $(get /v1/workflows)"
  code="$(api_call GET /v1/workflows "")"
  [ "${code}" = 200 ] && ! grep -q "${workflow_id}" /tmp/api.json \
    || fail "/v1/workflows with no key answered ${code} with the keyed workflow: $(cat /tmp/api.json)"
  code="$(api_call GET "/v1/workflow-groups/${project_id}/workflows/${workflow_id}/scaling" "${group_key}")"
  [ "${code}" = 200 ] || fail "reading scaling answered ${code}: $(cat /tmp/api.json)"
  # One replica, as helloworld runs: the policy changes nothing, and goes right after.
  policy='{"min_replicas": 1, "max_replicas": 1, "metric": "queue_length_total", "scale_up_above": 10, "scale_down_below": 1}'
  code="$(api_call PUT "/v1/workflow-groups/${project_id}/workflows/${workflow_id}/scaling" "${group_key}" "${policy}")"
  [ "${code}" = 200 ] || fail "saving a scaling policy answered ${code}: $(cat /tmp/api.json)"
  code="$(api_call DELETE "/v1/workflow-groups/${project_id}/workflows/${workflow_id}/scaling" "${group_key}")"
  [ "${code}" = 200 ] || fail "deleting the scaling policy answered ${code}: $(cat /tmp/api.json)"

  # The routes are the workflow group's, from its Redis; their URLs start with the API's own.
  reported_url="http://canyonos-api.canyonos.svc:8080/${workflow_id}"
  until_found "/v1/workflow-groups/${project_id}/workflows/${workflow_id}/monitoring/endpoint" "${reported_url}" \
    "the CanyonOS API could not read the project's Redis"
  until_found "/v1/workflow-groups/${project_id}/workflows/${workflow_id}/monitoring/replicas" '"replica":' "no telemetry reached the CanyonOS API"
  echo "listed, Redis read, telemetry in"

  log "The project's Redis and its replicas' gRPC take only mutual TLS with its own CA"
  agent_pod="$(as_admin kubectl -n "${NS}" get pods -l "canyonos.canyoncode.ai/project=${project}" \
    -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' | grep -- '-helloagent-' | head -1)"
  [ -n "${agent_pod}" ] || fail "no HelloAgent pod of ${project}"
  agent_target="$(as_admin kubectl -n "${NS}" exec "${agent_pod}" -- printenv CANYONOS_AGENT_HOST):50051"
  # From the Global Controller's pod, inside the project: a port-forward ends at the
  # first connection the pod resets, which every refused client is.
  as_admin kubectl -n "${NS}" exec -i "deploy/${project}-canyonos-gc" -- \
    python - --grpc-target "${agent_target}" < /w/tests/e2e/internal_tls_check.py \
    || fail "the project's internal traffic is not mutual TLS (lines above)"
  echo "plaintext, certificate-less and foreign-CA clients refused by Redis and by a replica's gRPC"

  # Runs in a home of its own: in this one, `status` would close the cluster's forwards.
  unreachable_status() {  # `status` with no cluster to reach fails, with its report
    local home=/tmp/unreachable
    mkdir -p "${home}"
    cp -r "${HOME}/.canyonos" "${home}/"
    rm -rf "${home}/.canyonos/forwards"
    cat > /tmp/nowhere <<EOF
apiVersion: v1
kind: Config
clusters: [{name: nowhere, cluster: {server: "https://127.0.0.1:1"}}]
users: [{name: nobody, user: {token: none}}]
contexts: [{name: nowhere, context: {cluster: nowhere, user: nobody, namespace: ${NS}}}]
current-context: nowhere
EOF
    said="$(HOME="${home}" canyonos_in /tmp/nowhere /hw status 2>&1)" && fail "status passed with no cluster to reach: ${said}"
    if echo "${said}" | grep -q "No CanyonOS project"; then
      fail "status says there is no project when the cluster cannot be reached: ${said}"
    fi
    said="$(HOME="${home}" canyonos_in /tmp/nowhere /hw status --json 2>/dev/null)" \
      && fail "status --json passed with no cluster to reach: ${said}"
    echo "${said}" | python -c 'import sys, json; r = json.load(sys.stdin); assert r["errors"] and not r["running"]' \
      || fail "status --json printed no report with its errors: ${said}"
  }

  password() {  # the current password of Redis user $1
    as_deployer kubectl -n "${NS}" get secret "${project}-canyonos-redis" \
      -o go-template="{{index .data \"$1-password\" | base64decode}}"
  }
  as_user() {  # what Redis answers user $1 signing in with password $2 to run the rest, with Redis's own certificate
    local user="$1" secret="$2"
    shift 2
    as_deployer kubectl -n "${NS}" exec "${project}-canyonos-redis-0" -- env REDISCLI_AUTH="${secret}" \
      redis-cli --tls --cacert /etc/redis-tls/ca.crt --cert /etc/redis-tls/tls.crt --key /etc/redis-tls/tls.key \
      --user "${user}" "$@" 2>&1
  }

  log "Each component signs in to Redis as its own user, with only the access it needs"
  nobody="$(as_deployer kubectl -n "${NS}" exec "${project}-canyonos-redis-0" -- redis-cli --tls \
    --cacert /etc/redis-tls/ca.crt --cert /etc/redis-tls/tls.crt --key /etc/redis-tls/tls.key ping 2>&1)"
  echo "${nobody}" | grep -q NOAUTH || fail "Redis answered a client that never signed in: ${nobody}"
  agent_pod="$(as_deployer kubectl -n "${NS}" get pods -l "canyonos.canyoncode.ai/project=${project}" \
    -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' | grep -v -e canyonos-redis -e canyonos-gc | head -1)"
  [ "$(as_admin kubectl -n "${NS}" exec "${agent_pod}" -- printenv CANYONOS_REDIS_USERNAME)" = agent ] \
    || fail "agent pod ${agent_pod} does not sign in to Redis as the agent user"
  agent_password="$(password agent)"
  [ "$(as_user agent "${agent_password}" set future:e2e-acl ok)" = OK ] || fail "the agent user cannot write a future"
  as_user agent "${agent_password}" del future:e2e-acl >/dev/null
  as_user agent "${agent_password}" hgetall routing_table:addresses | grep -q NOPERM \
    && fail "the agent user cannot read the keys it routes by"
  # Keys outside its own and the configuration it reads, admin commands, and scripts:
  # an endless one would block Redis for the whole project.
  for refused in "set routing_table:up x" "hset governance:config x y" "set auth:api_key_hash x" \
    "get auth:api_key_hash" "get endpoint:webhooks" "flushall" "config get maxmemory" "acl list" \
    "info memory" "eval return 0" "script load return" "function load x" "function delete canyonos"; do
    # shellcheck disable=SC2086 # the command's words
    said="$(as_user agent "${agent_password}" ${refused})"
    echo "${said}" | grep -q NOPERM || fail "the agent user may run '${refused}': ${said}"
  done
  # It writes through the function library the Global Controller loads, which refuses a
  # value over 64 MB, the largest gRPC message (made in Redis's pod: too long for a
  # command line). The workflow's 20 MB input limit is the CanyonOS API's check.
  [ "$(as_user agent "${agent_password}" fcall write_unless_locked 1 request:e2e-acl:locked 60 3 set future:e2e-acl ok)" = OK ] \
    || fail "the agent user cannot call the canyonos function library"
  said="$(as_deployer kubectl -n "${NS}" exec "${project}-canyonos-redis-0" -- env REDISCLI_AUTH="${agent_password}" \
    sh -c 'head -c 67108865 /dev/zero | tr "\0" x | redis-cli --tls --cacert /etc/redis-tls/ca.crt \
      --cert /etc/redis-tls/tls.crt --key /etc/redis-tls/tls.key --user agent \
      -x fcall write_unless_locked 1 request:e2e-acl:locked 60 3 set future:e2e-acl' 2>&1)"
  echo "${said}" | grep -q VALUE_TOO_LARGE || fail "the agent user may write a value over 64 MB: ${said:0:200}"
  as_user agent "${agent_password}" del future:e2e-acl >/dev/null
  for user in controller dashboard operator; do
    said="$(as_user "${user}" "$(password "${user}")" flushall)"
    echo "${said}" | grep -q NOPERM || fail "the ${user} user may run FLUSHALL: ${said}"
  done
  said="$(as_user dashboard "$(password dashboard)" info memory)"
  echo "${said}" | grep -q NOPERM || fail "the dashboard user may run INFO: ${said}"
  as_user controller "$(password controller)" info memory | grep -q '^maxmemory:314572800' \
    || fail "the controller user cannot read Redis's memory, or Redis's limit is not 300 MB"
  [ "$(as_user probe anything ping)" = PONG ] || fail "Redis's probe user cannot PING"
  as_user probe anything get x | grep -q NOPERM || fail "Redis's probe user may read keys"
  echo "the agent writes only its own keys, reads only what it needs and runs no script of its own; no user runs admin commands; only the controller reads INFO; the probe user only pings"

  log "A Redis password rotation moves every pod to the new password, without restarting Redis"
  login() {
    as_deployer kubectl -n "${NS}" get deploy "${project}-canyonos-gc" \
      -o jsonpath='{.spec.template.metadata.annotations.canyonos\.canyoncode\.ai/redis-login}'
  }
  pods_on() {  # every pod that signs in to Redis: its login, ready, not terminating
    as_deployer kubectl -n "${NS}" get pods -l canyonos.canyoncode.ai/project -o jsonpath='{range .items[?(@.metadata.annotations.canyonos\.canyoncode\.ai/redis-login)]}{.metadata.annotations.canyonos\.canyoncode\.ai/redis-login},{.status.containerStatuses[0].ready},{.metadata.deletionTimestamp}{"\n"}{end}'
  }
  redis_pod() { as_deployer kubectl -n "${NS}" get pod "${project}-canyonos-redis-0" -o jsonpath='{.metadata.uid}'; }
  users="controller agent dashboard operator"
  before="$(login)"
  redis_before="$(redis_pod)"
  declare -A old_password
  for user in ${users}; do old_password[${user}]="$(password "${user}")"; done
  # The operator keeps the old passwords valid for three minutes (rotationGrace), and
  # `status` gives a cluster 30 seconds to answer: both waits pass at once.
  canyonos config rotate-redis-password &
  rotating=$!
  log "status fails when the cluster cannot be reached"
  unreachable_status
  wait "${rotating}" || fail "rotate-redis-password"
  rotated_at="$(date +%s)"
  rotation="$(canyonos status --json | python -c 'import sys, json; print(json.load(sys.stdin)["redis_password_rotation"]["state"])')"
  [ "${rotation}" = rotated ] || fail "status reports the rotation ${rotation}"
  [ "$(redis_pod)" = "${redis_before}" ] || fail "the rotation restarted Redis"
  for user in ${users}; do
    said="$(as_user "${user}" "${old_password[${user}]}" ping)"
    echo "${said}" | grep -q WRONGPASS || fail "the ${user} user's old password still works: ${said}"
    [ "$(as_user "${user}" "$(password "${user}")" ping)" = PONG ] || fail "the ${user} user's new password does not work"
  done
  restarts="$(as_deployer kubectl -n "${NS}" get pod "${project}-canyonos-redis-0" \
    -o jsonpath='{.status.containerStatuses[0].restartCount}')"
  rolled=""
  for _ in $(seq 120); do
    now="$(login)"
    if [ -n "${now}" ] && [ "${now}" != "${before}" ] && ! pods_on | grep -v "^${now},true,$" | grep -q .; then
      rolled=1
      break
    fi
    sleep 5
  done
  [ -n "${rolled}" ] || fail "pods still sign in with the old password: $(pods_on)"
  requests || fail "requests after the rotation"
  until_found "/v1/workflow-groups/${project_id}/workflows/${workflow_id}/monitoring/endpoint" "${reported_url}" \
    "the CanyonOS API lost the project's Redis after the rotation"

  log "A deploy with a new key refuses the old one"
  old_key="${api_key}"
  api_key="kind-e2e-key-b81d2e"
  canyonos deploy helloworld --api-key "${api_key}" || fail "deploy with a new key"
  refused=""
  for _ in $(seq 60); do
    if [ "$(query_status "${old_key}")" = 401 ]; then
      refused=1
      break
    fi
    sleep 5
  done
  [ -n "${refused}" ] && grep -q auth.invalid_key /tmp/query.json \
    || fail "the old key still answers: $(cat /tmp/query.json)"
  code="$(query_status "${api_key}")"
  [ "${code}" = 202 ] || fail "the new key answered ${code}: $(cat /tmp/query.json)"
  kill "${api_forward}" 2>/dev/null || true

  log "canyonos serve keeps the dashboard on 127.0.0.1:8081 and returns"
  # As an admin: the deployer may port-forward only to the CanyonOS API there, and serve
  # reads the dashboard's web Service first.
  canyonos_in "${ADMIN}" /hw serve || fail "serve"
  curl -sf -m 5 -o /dev/null http://127.0.0.1:8081/ || fail "the dashboard is not on 127.0.0.1:8081"

  log "another project's serve keeps the running dashboard on its port"
  cp -r /w/examples/helloworld /tmp/Target_Check
  kubernetes_block /tmp/Target_Check target-check
  printf 'dashboard_port: 9000\n' >> /tmp/Target_Check/workflow_group.yaml
  said="$(canyonos_in "${ADMIN}" /tmp/Target_Check serve)" || fail "serve from another project: ${said}"
  echo "${said}" | grep -q "127.0.0.1:8081" || fail "serve moved the running dashboard: ${said}"
  curl -sf -m 5 -o /dev/null http://127.0.0.1:8081/ || fail "the dashboard left 127.0.0.1:8081"

  log "stop with no cluster to reach fails, and still closes the forwards"
  forwards() {  # the forwards' records and every kubectl or forward process, for a failure
    head -v "${HOME}"/.canyonos/forwards/* 2>&1
    for p in /proc/[0-9]*; do
      c="$(tr '\0' ' ' <"${p}/cmdline" 2>/dev/null)" || continue
      case "${c}" in *kubectl*|*__port-forward*) echo "${p#/proc/}: ${c}" ;; esac
    done
  }
  if canyonos_in /tmp/nowhere /hw stop; then fail "stop passed with no cluster to reach"; fi
  curl -s -m 5 -o /dev/null http://127.0.0.1:8080/ && fail "a failed stop left the CanyonOS API forwarded: $(forwards)"
  curl -s -m 5 -o /dev/null http://127.0.0.1:8081/ && fail "a failed stop left the dashboard forwarded: $(forwards)"

  log "deploy and serve again, so the stop below has both forwards to close"
  canyonos deploy helloworld || fail "deploy again"
  canyonos_in "${ADMIN}" /hw serve || fail "serve again"
  said="$(workflow_up http://127.0.0.1:8080 "${workflow_id}" "${api_key}")" \
    || fail "the redeploy did not forward the CanyonOS API to 127.0.0.1:8080: ${said}"
  curl -sf -m 5 -o /dev/null http://127.0.0.1:8081/ || fail "serve did not open the dashboard again"

  log "Redis's probes, which sign in with no password of their own, still pass after the rotation"
  # Long enough after it for the liveness probe to give up (6 x 10 s).
  wait_for=$((rotated_at + 70 - $(date +%s)))
  [ "${wait_for}" -le 0 ] || sleep "${wait_for}"
  [ "$(redis_pod)" = "${redis_before}" ] || fail "Redis was replaced after the rotation"
  [ "$(as_deployer kubectl -n "${NS}" get pod "${project}-canyonos-redis-0" \
    -o jsonpath='{.status.containerStatuses[0].restartCount}')" = "${restarts}" ] \
    || fail "Redis restarted after the rotation: its probes lost their password"

  log "deploy --no-api-key opens the workflow group's calls"
  canyonos deploy helloworld --no-api-key || fail "deploy --no-api-key"
  hash="$(as_deployer kubectl -n "${NS}" get canyonproject -o jsonpath='{.items[0].spec.auth.apiKeyHash}')"
  [ -z "${hash}" ] || fail "spec.auth.apiKeyHash is ${hash}, not unset"
  said="$(workflow_up http://127.0.0.1:8080 "${workflow_id}" "")" \
    || fail "the CanyonOS API does not take a call with no key once deployed without one: ${said}"

  log "canyonos stop <name> from another folder, then clean"
  # By its name, from outside its folder: the named workflow group's own target, the
  # cluster, stops it, not this machine's Docker.
  group="$(canyonos status --json | python -c 'import sys, json; print(json.load(sys.stdin)["workflow_group"])')"
  canyonos_in "${DEPLOYER}" / stop "${group}" || fail "stop ${group} from another folder"
  as_deployer kubectl -n "${NS}" get canyonproject -o name | grep -q . && fail "the project is still there"
  curl -s -m 5 -o /dev/null http://127.0.0.1:8080/ && fail "stop left the CanyonOS API forwarded"
  curl -s -m 5 -o /dev/null http://127.0.0.1:8081/ && fail "stop left the dashboard forwarded"
  ls "${HOME}"/.canyonos/forwards/*.json >/dev/null 2>&1 \
    && fail "stop left forwards running: $(ls "${HOME}/.canyonos/forwards")"
  canyonos clean || fail "clean"
  for _ in $(seq 30); do
    left="$(as_deployer kubectl -n "${NS}" get pods,configmaps,secrets,canyonagents -l canyonos.canyoncode.ai/project -o name)"
    [ -z "${left}" ] && break
    sleep 2
  done
  [ -z "${left}" ] || fail "left behind: ${left}"
  as_admin kubectl get namespace "${NS}" >/dev/null || fail "clean deleted the namespace"
}

workflows() {
  log "Two workflows in a workflow group: a code change rolls out only the changed one's agents"
  mkdir -p /multi && cp /w/examples/helloworld/workflow_group.yaml /multi/ && kubernetes_block /multi "${NS}"
  cp -r /w/examples/helloworld/helloworld /alpha
  cp -r /w/examples/helloworld/helloworld /beta
  multi() {  # workflow folders: deploy the workflow group /multi with them, with the API key
    (cd /multi && KUBECONFIG="${DEPLOYER}" CANYONOS_API_KEY="${api_key}" COLUMNS=200 timeout 600 \
      /w/.venv/bin/canyonos deploy "$@" --serve false --yes </dev/null)
  }
  multi ../alpha ../beta || fail "the deploy of two workflows"
  recorded() {  # workflow folder: its workflow group's record, and the workflow's name and workflow_id there
    /w/.venv/bin/python -c '
import glob, os, sys, yaml
for path in glob.glob(os.path.expanduser("~/.canyonos/workflows/*/workflow_group.yaml")):
    workflows = (yaml.safe_load(open(path)) or {}).get("workflows") or {}
    for name, entry in workflows.items():
        if os.path.abspath(entry["path"]) == sys.argv[1]:
            print(os.path.basename(os.path.dirname(path)), name, entry["workflow_id"])' "$1"
  }
  read -r group alpha _ <<< "$(recorded /alpha)"
  read -r _ beta beta_id <<< "$(recorded /beta)"
  [ -n "${group}" ] && [ -n "${alpha}" ] && [ -n "${beta}" ] && [ -n "${beta_id}" ] \
    || fail "the deploy recorded no workflows: $(cat ~/.canyonos/workflows/*/workflow_group.yaml)"
  pods_of() {  # workflow: its pods, as name=uid
    as_deployer kubectl -n "${NS}" get pods \
      -o jsonpath='{range .items[*]}{.metadata.name}={.metadata.uid}{"\n"}{end}' | grep "^multi-$1-" | sort
  }
  shared() {  # the workflow group's CanyonProject and Redis pod, which a code change keeps
    as_deployer kubectl -n "${NS}" get canyonproject/multi pod/multi-canyonos-redis-0 \
      -o jsonpath='{range .items[*]}{.metadata.uid} {end}'
  }
  KUBECONFIG="${DEPLOYER}" kubectl -n canyonos port-forward svc/canyonos-api 18090:8080 >/dev/null 2>&1 &
  multi_forward=$!
  said="$(workflow_up http://127.0.0.1:18090 "${beta_id}" "${api_key}")" \
    || fail "the CanyonOS API does not take ${beta}'s calls: ${said}"
  (
    ok=0 failed=0
    while [ ! -f /tmp/stop-poll ]; do
      code="$(curl -s -m 10 -o /dev/null -w '%{http_code}' -X POST "http://127.0.0.1:18090/${beta_id}" \
        -H "Authorization: Bearer ${api_key}" -H 'Content-Type: application/json' -d '{"query": "beta"}' || true)"
      if [ "${code}" = 202 ]; then ok=$((ok + 1)); else failed=$((failed + 1)); fi
      sleep 1
    done
    echo "${ok} ${failed}" > /tmp/poll.txt
  ) &
  poller=$!
  shared_before="$(shared)"
  alpha_before="$(pods_of "${alpha}")"
  beta_before="$(pods_of "${beta}")"
  echo "# a code change" >> /alpha/agents/hello_agent.py
  said="$(multi ../alpha ../beta 2>&1)" || fail "the redeploy of a code change in ${alpha}: ${said}"
  echo "${said}" | grep -q "Rolling the new images out ([0-9]*/[0-9]* ready), waiting for ${alpha}\.HelloAgent" \
    || fail "the redeploy did not name the agent it waited for: ${said}"
  touch /tmp/stop-poll
  wait "${poller}" || true
  rm -f /tmp/stop-poll
  read -r ok failed < /tmp/poll.txt
  [ "$(shared)" = "${shared_before}" ] || fail "a code change replaced the CanyonProject or Redis"
  [ "$(pods_of "${beta}")" = "${beta_before}" ] || fail "a code change in ${alpha} replaced ${beta}'s pods"
  [ "$(pods_of "${alpha}")" != "${alpha_before}" ] || fail "${alpha}'s new code did not replace its pods"
  [ "${failed}" = 0 ] && [ "${ok}" -gt 0 ] \
    || fail "${beta} failed ${failed} of $((ok + failed)) requests while ${alpha} rolled out"
  echo "${beta} answered all ${ok} requests while ${alpha} rolled out"

  log "A code change rolls out after the deploy hands it over: --detach returns while it rolls"
  multi_phase() {  # run from one of its workflow folders, as commands find a workflow group
    canyonos_in "${DEPLOYER}" /alpha status --json 2>/dev/null \
      | /w/.venv/bin/python -c 'import sys, json; print(json.load(sys.stdin).get("phase"))' || true
  }
  echo "# another code change" >> /beta/agents/hello_agent.py
  multi ../alpha ../beta --detach || fail "the detached redeploy of a code change in ${beta}"
  phase="$(multi_phase)"
  [ "${phase}" = starting ] || fail "deploy --detach returned once the rollout was ${phase}, not while it ran"
  for _ in $(seq 150); do
    phase="$(multi_phase)"
    [ "${phase}" = up ] || [ "${phase}" = failed ] && break
    sleep 2
  done
  [ "${phase}" = up ] || fail "the detached rollout ended ${phase}: $(canyonos_in "${DEPLOYER}" /alpha status 2>&1)"

  log "Removing one of the two workflows takes it out, and nothing else"
  alpha_before="$(pods_of "${alpha}")"
  canyonos_in "${DEPLOYER}" /multi clean "${group}" --workflow "${beta_id}" \
    || fail "the removal of ${beta}"
  [ "$(shared)" = "${shared_before}" ] || fail "taking ${beta} out replaced the CanyonProject or Redis"
  [ "$(pods_of "${alpha}")" = "${alpha_before}" ] || fail "taking ${beta} out replaced ${alpha}'s pods"
  for _ in $(seq 120); do
    left="$(as_deployer kubectl -n "${NS}" get canyonagents,pods -o name | grep "/multi-${beta}-" || true)"
    [ -z "${left}" ] && break
    sleep 2
  done
  [ -z "${left}" ] || fail "${beta} is still running: ${left}"
  as_deployer kubectl -n "${NS}" get secrets -l canyonos.canyoncode.ai/project=multi -o name | grep -q "${beta}" \
    && fail "${beta}'s .env Secret is left behind"
  kill "${multi_forward}" 2>/dev/null || true
  canyonos_in "${DEPLOYER}" /alpha stop >/dev/null || fail "stop of the workflow group of two workflows"

  log "deploy_mode: toy runs the project as one agent StatefulSet, which answers"
  cp -r /w/examples/helloworld /toy
  printf 'deploy_mode: toy\n' >> /toy/workflow_group.yaml
  kubernetes_block /toy "${NS}"
  # The build pushes with this Secret in its docker config, and the pods name it. The
  # kind registry takes any login or none, so a push that ignored it would pass too.
  as_deployer kubectl -n "${NS}" create secret docker-registry registry-login \
    --docker-server="${REGISTRY%%/*}" --docker-username=e2e --docker-password=e2e >/dev/null
  printf '  image_pull_secret: registry-login\n' >> /toy/workflow_group.yaml
  # CANYONOS_API_KEY sets this deploy's key without saving it.
  (cd /toy && KUBECONFIG="${DEPLOYER}" CANYONOS_API_KEY="${api_key}" /w/.venv/bin/canyonos deploy helloworld) \
    || fail "toy deploy"
  workflow="$(workflow_in /toy)"
  toy_id="$(workflow_id_in /toy)"
  [ -n "${workflow}" ] && [ -n "${toy_id}" ] || fail "the toy deploy wrote no workflow to its record"
  toy="$(as_deployer kubectl -n "${NS}" get canyonprojects -o jsonpath='{.items[0].metadata.name}')"
  [ "$(as_deployer kubectl -n "${NS}" get canyonagents -o name)" = "canyonagent.canyonos.canyoncode.ai/${toy}-${workflow}-toy" ] \
    && [ "$(as_deployer kubectl -n "${NS}" get statefulsets -l canyonos.canyoncode.ai/agent -o name)" = "statefulset.apps/${toy}-${workflow}-toy" ] \
    || fail "toy runs: $(as_deployer kubectl -n "${NS}" get canyonagents,statefulsets -o name)"
  [ "$(as_deployer kubectl -n "${NS}" get statefulset "${toy}-${workflow}-toy" \
    -o jsonpath='{.spec.template.spec.imagePullSecrets[0].name}')" = registry-login ] \
    || fail "the toy's pods do not pull with its image_pull_secret"
  for _ in $(seq 60); do
    as_deployer kubectl -n "${NS}" get serviceaccount canyonos-build >/dev/null 2>&1 || break
    sleep 1
  done
  as_deployer kubectl -n "${NS}" get serviceaccount canyonos-build >/dev/null 2>&1 \
    && fail "the builds' ServiceAccount stayed after the last build"
  said="$(workflow_up http://127.0.0.1:8080 "${toy_id}" "${api_key}")" \
    || fail "the CanyonOS API does not take the toy's calls with its key: ${said}"
  id="$(curl -s -m 10 -X POST "http://127.0.0.1:8080/${toy_id}" -H "Authorization: Bearer ${api_key}" \
    -H 'Content-Type: application/json' -d '{"query": "toy"}' | python -c 'import sys, json; print(json.load(sys.stdin)["request_id"])')" || fail "toy query"
  for _ in $(seq 60); do
    answer="$(curl -s -m 5 -H "Authorization: Bearer ${api_key}" "http://127.0.0.1:8080/status/${id}")"
    case "${answer}" in *'"done"'*) break ;; esac
    sleep 0.5
  done
  echo "${answer}" | grep -q "Hello, toy! I'm the HelloAgent!" || fail "toy answered: ${answer}"
  canyonos_in "${DEPLOYER}" /toy stop || fail "toy stop"

  log "a deploy whose agent can't start says the agent's error and the line that raised it"
  cp -r /w/examples/helloworld /broken
  kubernetes_block /broken "${NS}"
  printf '\n\nraise RuntimeError("e2e: no model")\n' >> /broken/helloworld/agents/hello_agent.py
  said="$(canyonos_in "${DEPLOYER}" /broken deploy helloworld 2>&1)" && fail "deploy passed an agent that can't start"
  echo "${said}" | grep -q 'Root Cause: [^ ]*\.HelloAgent could not start: RuntimeError: e2e: no model (line [0-9]* of its entrypoint: raise RuntimeError("e2e: no model"))$' \
    || fail "deploy did not say why the agent can't start: ${said}"
}

if [ "${1:-}" = "--inside" ]; then
  setup
  case "${2}" in
    recovery) refusals; first_deploy; recovery ;;
    api) first_deploy; api ;;
    workflows) workflows ;;
    all) refusals; first_deploy; recovery; api; workflows ;;
  esac
  as_admin kubectl delete namespace "${NS}" --wait=false >/dev/null
  log "E2E PASS"
  exit
fi

# ------------------------------------------------------------------------------------
# On this machine: the images, then the test in a container on the kind network.
# ------------------------------------------------------------------------------------
SUITE="${1:-all}"
case "${SUITE}" in
  recovery | api | workflows | all) ;;
  *) echo "Unknown suite '${SUITE}': recovery, api, workflows or all" >&2; exit 1 ;;
esac
command -v kind >/dev/null || { echo "Missing 'kind' on PATH (scripts/kind/up.sh needs it too)" >&2; exit 1; }
command -v bun >/dev/null || { echo "Missing 'bun' on PATH: it builds the images (bun run canyonos:dev --images-only)" >&2; exit 1; }
kind get clusters 2>/dev/null | grep -qx "${CLUSTER_NAME}" || { echo "No kind cluster ${CLUSTER_NAME}: run scripts/kind/up.sh" >&2; exit 1; }
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && { pwd -W 2>/dev/null || pwd; })"

log "CanyonOS's images from this checkout (bun run canyonos:dev --images-only)"
(cd "${REPO}" && bun run canyonos:dev --images-only)
# A drain shorter than the grace period, as on spot machines: the replica-loss checks time it.
CANYONOS_KIND_CLUSTER="${CLUSTER_NAME}" CANYONOS_KIND_MAX_DRAIN_SECONDS="${MAX_DRAIN_SECONDS}" \
  "$(dirname "${BASH_SOURCE[0]}")/operator.sh"

kube="$(mktemp -d)"
trap 'rm -rf "${kube}"' EXIT
kind get kubeconfig --internal --name "${CLUSTER_NAME}" > "${kube}/admin"
git -C "${REPO}" ls-files -co --exclude-standard -z > "${kube}/files"
docker run --rm --network kind \
  -v "${REPO}:/src:ro" -v "$(cd "${kube}" && { pwd -W 2>/dev/null || pwd; }):/kube:ro" \
  python:3.12-slim bash /src/scripts/kind/e2e.sh --inside "${SUITE}"
