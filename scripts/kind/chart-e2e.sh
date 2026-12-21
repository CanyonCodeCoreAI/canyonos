#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only
#
# Installing, upgrading and removing the operator's chart as a cluster's administrator
# does, on a kind cluster `scripts/kind/up.sh --no-operator` made (no CanyonOS on it
# yet). It checks that:
#   - with crds.enabled=false and no CanyonOS CRDs in the cluster, the install is
#     refused, saying why, and nothing is installed;
#   - a cluster running the last release that kept its CRDs in the chart's crds/
#     folder (outside the Helm release) upgrades to this checkout as the Kubernetes
#     guide says, with --reset-then-reuse-values, plus --take-ownership: the CRDs
#     join the release, kept by Helm, and the project on them stays; the CanyonOS API
#     moves to namespace canyonos, its Secret's passwords with it, and the old
#     namespace canyonos-dashboard stays, kept, with its Postgres disk and Secret;
#   - a chart whose CRD adds a field brings it with `helm upgrade` alone, and the
#     project's pods keep running;
#   - `helm rollback`, then `helm uninstall`, leave the CRDs, the project and its pods,
#     and the CanyonOS API's namespace with its Postgres disk and Secret;
#   - installing again takes the project back;
#   - with database.url naming a Postgres of the cluster owner's, the chart
#     runs no Postgres (no pod, StatefulSet, Service or disk), and the CanyonOS API
#     comes up with its tables in that Postgres; installed again without it, the
#     chart's own Postgres and its disk are back;
#   - a second install, in another namespace, is refused, saying why, before anything
#     is applied.
# The project is a CanyonProject alone, with no config or agents: the operator still
# runs its Redis, whose pod shows whether the project kept running. The upgrade renames
# that pod (`<project>-canyonos-redis-0`, from `canyonos-redis-0`) on the same disk: a key
# written before it is read after it, and it moves Redis to mutual TLS: a plaintext client
# is refused after it. It also replaces Redis's one password with a user for each
# component: the key is read back as the Global Controller's user.
# It leaves this checkout's CanyonOS installed, as scripts/kind/operator.sh does, so
# scripts/kind/e2e.sh can run next.
#
# Usage: scripts/kind/chart-e2e.sh
# Environment:
#   CANYONOS_KIND_CLUSTER     The cluster's name (default canyonos).
#   CANYONOS_CHART_E2E_FROM   The published release to upgrade from (default 0.2.2).
# Needs docker, kind, kubectl and bun; helm runs in a container.
set -euo pipefail
# Git Bash on Windows rewrites /... arguments into Windows paths.
export MSYS_NO_PATHCONV=1

CLUSTER_NAME="${CANYONOS_KIND_CLUSTER:-canyonos}"
FROM="${CANYONOS_CHART_E2E_FROM:-0.2.2}"
NAMESPACE="canyonos-system"
NS="canyonos-chart-e2e"
SECOND_NS="canyonos-chart-e2e-second"
DB_NS="canyonos-chart-e2e-db"
CRDS=(canyonprojects.canyonos.canyoncode.ai canyonagents.canyonos.canyoncode.ai
  canyonbuilds.canyonos.canyoncode.ai)
# helm 3.17.3, pinned by digest, as scripts/kind/operator.sh runs it.
HELM_IMAGE="alpine/helm@sha256:d899e6316789fec04ee95300a18e454b7942539cbb3d89bde3e0655d6ca2e895"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "${HERE}/../.." && pwd)"

log() { printf '\n== %s\n' "$*"; }
k() { kubectl --context "kind-${CLUSTER_NAME}" "$@"; }
fail() {
  echo "FAIL: $*" >&2
  k get pods -A -o wide >&2 || true
  k -n "${NAMESPACE}" logs deploy/canyonos-controller-manager --tail=40 >&2 || true
  exit 1
}
operator() { CANYONOS_KIND_CLUSTER="${CLUSTER_NAME}" "${HERE}/operator.sh" "$@"; }

command -v kind >/dev/null || { echo "Missing 'kind' on PATH" >&2; exit 1; }
command -v bun >/dev/null || { echo "Missing 'bun' on PATH: it builds the images (bun run canyonos:dev --images-only)" >&2; exit 1; }
kind get clusters 2>/dev/null | grep -qx "${CLUSTER_NAME}" \
  || { echo "No kind cluster ${CLUSTER_NAME}: run scripts/kind/up.sh --no-operator" >&2; exit 1; }

# This checkout's chart (/kube/chart), and a copy whose CRD the test changes (/kube/probe).
kube="$(mktemp -d)"
trap 'rm -rf "${kube}"' EXIT
kind get kubeconfig --internal --name "${CLUSTER_NAME}" > "${kube}/config"
mkdir "${kube}/chart" "${kube}/probe"
cp -r "${REPO}/packages/operator/charts/canyonos-operator" "${kube}/chart/"
cp -r "${REPO}/packages/operator/charts/canyonos-operator" "${kube}/probe/"
helm() {
  docker run --rm --network kind \
    -v "$(cd "${kube}" && { pwd -W 2>/dev/null || pwd; }):/kube" \
    -e KUBECONFIG=/kube/config "${HELM_IMAGE}" "$@"
}

project_uid() { k -n "${NS}" get canyonproject chart-e2e -o jsonpath='{.metadata.uid}'; }
redis_ready() { k -n "${NS}" get canyonproject chart-e2e -o jsonpath='{.status.conditions[?(@.type=="RedisReady")].status}'; }
# The project's Redis pod, as the published release names it and as this checkout does.
OLD_REDIS_POD="canyonos-redis-0"
REDIS_POD="chart-e2e-canyonos-redis-0"
# Its Redis Secret in this checkout: a password for each Redis user, and its redis.conf.
REDIS_SECRET="chart-e2e-canyonos-redis"
redis_pod() {  # [pod]: the project's Redis pod's UID and whether it is ready
  k -n "${NS}" get pod "${1:-${REDIS_POD}}" -o jsonpath='{.metadata.uid} {.status.containerStatuses[0].ready}' 2>/dev/null || true
}
redis_cli() {  # pod, args...: redis-cli in the project's Redis, signed in. The release's
  # Redis has one password, in the pod's REDISCLI_AUTH. This checkout's has a user for each
  # component and no default user, and takes only mutual TLS: the test signs in as the
  # Global Controller's user, which reads every key, with its password from the project's
  # Redis Secret, and presents Redis's own certificate.
  local pod="$1" login=()
  shift
  if [ "${pod}" = "${REDIS_POD}" ]; then
    login=(env REDISCLI_AUTH="$(k -n "${NS}" get secret "${REDIS_SECRET}" \
      -o go-template='{{index .data "controller-password" | base64decode}}')" \
      redis-cli --user controller --tls --cacert /etc/redis-tls/ca.crt --cert /etc/redis-tls/tls.crt \
      --key /etc/redis-tls/tls.key)
  else
    login=(redis-cli)
  fi
  k -n "${NS}" exec "${pod}" -c redis -- "${login[@]}" "$@"
}
until_redis_ready() {  # pod, what for: the pod's UID once ready, and the project says so
  for _ in $(seq 150); do
    case "$(redis_pod "$1")" in
      *" true") [ "$(redis_ready)" = True ] && { redis_pod "$1" | cut -d' ' -f1; return 0; } ;;
    esac
    sleep 2
  done
  fail "$2: the project's Redis is not ready ($(redis_pod "$1"), RedisReady $(redis_ready))"
}
same_project() {  # what: the project and its Redis pod are the ones from before
  [ "$(project_uid)" = "${uid}" ] || fail "$1: the CanyonProject is gone or was made again"
  [ "$(redis_pod)" = "${pod} true" ] || fail "$1: the project's Redis pod was replaced or is not ready ($(redis_pod))"
}

log "A cluster with no CanyonOS on it"
if k get crd "${CRDS[0]}" >/dev/null 2>&1 || helm status canyonos -n "${NAMESPACE}" >/dev/null 2>&1; then
  echo "CanyonOS is on ${CLUSTER_NAME} already: this test starts without it (scripts/kind/down.sh, then scripts/kind/up.sh --no-operator)" >&2
  exit 1
fi

log "crds.enabled=false with no CRDs in the cluster: refused"
said="$(helm install canyonos /kube/chart/canyonos-operator --namespace "${NAMESPACE}" \
  --create-namespace --set crds.enabled=false 2>&1)" && fail "installed with no CRDs: ${said}"
echo "${said}" | grep -q "crds.enabled is false, but the cluster has no CRD" \
  || fail "refused without saying why: ${said}"
helm status canyonos -n "${NAMESPACE}" >/dev/null 2>&1 && fail "the refused install left a release"
echo "refused: ${said}"

log "CanyonOS ${FROM}, as published, and a project on it"
operator --version "${FROM}"
k create namespace "${NS}" >/dev/null
project() {  # endpoint: the project's endpoint, as the installed CRD takes it
  k apply -f - >/dev/null <<EOF
apiVersion: canyonos.canyoncode.ai/v1alpha1
kind: CanyonProject
metadata: {name: chart-e2e, namespace: ${NS}}
spec:
  projectID: 0000c4a2-7e2e-4000-8000-000000000001
  configRef: chart-e2e
  endpoint: $1
EOF
}
# A list of routes; releases up to 0.2.x took one agent and method instead.
project "{routes: [{agent: chart-e2e, method: main}]}" 2>/dev/null \
  || project "{agent: chart-e2e, method: main}" \
  || fail "the ${FROM} CRD takes neither endpoint"
uid="$(project_uid)"
until_redis_ready "${OLD_REDIS_POD}" "on ${FROM}" >/dev/null
[ "$(redis_cli "${OLD_REDIS_POD}" SET chart-e2e-kept before-the-upgrade)" = OK ] \
  || fail "could not write to the project's Redis on ${FROM}"

api_secret() {  # namespace name: the Secret's passwords
  k -n "$1" get secret "$2" -o jsonpath='{.data.db-password}/{.data.redis-password-key}'
}
old_passwords="$(api_secret canyonos-dashboard canyonos-dashboard)"
[ "${old_passwords}" != / ] || fail "${FROM} made no Secret canyonos-dashboard"

log "Upgrading to this checkout as the guide says (--reset-then-reuse-values), with --take-ownership"
(cd "${REPO}" && bun run canyonos:dev --images-only)
CANYONOS_KIND_REUSE_VALUES=1 operator
# Up to 0.2.4 the API ran in canyonos-dashboard: the upgrade keeps that namespace, which
# Helm would otherwise delete with the Postgres disk in it, and carries its Secret's
# passwords over (until v0.2.6).
[ "$(k get namespace canyonos-dashboard -o jsonpath='{.metadata.annotations.helm\.sh/resource-policy}')" = keep ] \
  || fail "the upgrade did not keep namespace canyonos-dashboard"
k -n canyonos-dashboard get persistentvolumeclaim data-canyonos-dashboard-db-0 >/dev/null \
  || fail "the upgrade lost the old Postgres disk"
[ "$(api_secret canyonos-dashboard canyonos-dashboard)" = "${old_passwords}" ] \
  || fail "the upgrade changed the old Secret"
[ "$(api_secret canyonos canyonos-api)" = "${old_passwords}" ] \
  || fail "the new Secret canyonos-api does not carry the old passwords"
[ "$(k -n canyonos get deploy canyonos-api -o jsonpath='{.status.readyReplicas}')" = 1 ] \
  || fail "the CanyonOS API is not ready in namespace canyonos"
for crd in "${CRDS[@]}"; do
  owner="$(k get crd "${crd}" -o jsonpath='{.metadata.annotations.meta\.helm\.sh/release-name}/{.metadata.annotations.meta\.helm\.sh/release-namespace}/{.metadata.annotations.helm\.sh/resource-policy}')"
  [ "${owner}" = "canyonos/${NAMESPACE}/keep" ] || fail "CRD ${crd} is not the release's, kept: ${owner}"
done
[ "$(project_uid)" = "${uid}" ] || fail "the upgrade lost the CanyonProject"
pod="$(until_redis_ready "${REDIS_POD}" "after the upgrade")"
[ "$(redis_cli "${REDIS_POD}" GET chart-e2e-kept)" = before-the-upgrade ] \
  || fail "the project's Redis lost its data in the upgrade: $(redis_cli "${REDIS_POD}" GET chart-e2e-kept)"
[ "$(k -n "${NS}" exec "${REDIS_POD}" -c redis -- redis-cli PING 2>&1)" != PONG ] \
  || fail "the upgrade left the project's Redis taking plaintext clients"
# --reset-then-reuse-values keeps only the settings the release was given: a default
# this chart changed, such as the builder's image, replaces the earlier release's.
want="$(awk '/^builder:/{b=1} b&&/^  image:/{print $2; exit}' "${REPO}/packages/operator/charts/canyonos-operator/values.yaml")"
got="$(k -n canyonos-build get deploy buildkitd -o jsonpath='{.spec.template.spec.containers[0].image}')"
[ "${got}" = "${want}" ] || fail "the upgrade kept the builder image ${got}, not this chart's ${want}"
echo "the CRDs are the release's, kept by Helm; the project and its Redis data stayed; the builder runs ${got}"

log "A chart whose CRD adds a field: helm upgrade alone brings it"
probe='{"spec":{"chartE2eProbe":"kept"}}'
probe_kept() {  # the field as the API server keeps it from the patch: dropped when unknown
  k -n "${NS}" patch canyonproject chart-e2e --type merge -p "${probe}" "$@" \
    -o jsonpath='{.spec.chartE2eProbe}'
}
# Unknown to the CRD, the field is dropped, silently: what this chart's upgrades prevent.
[ -z "$(probe_kept --dry-run=server)" ] || fail "the test field is known before the upgrade that adds it"
crd_file="${kube}/probe/canyonos-operator/files/crds/canyonos.canyoncode.ai_canyonprojects.yaml"
awk '{ print }
  /^            description: spec defines the desired state of CanyonProject$/ { spec = 1 }
  spec && /^            properties:$/ { print "              chartE2eProbe:"; print "                type: string"; spec = 0 }' \
  "${crd_file}" > "${crd_file}.new"
mv "${crd_file}.new" "${crd_file}"
grep -q chartE2eProbe "${crd_file}" || fail "could not add the test field to the CRD"
helm upgrade canyonos /kube/probe/canyonos-operator --namespace "${NAMESPACE}" --reset-then-reuse-values \
  --wait --timeout 10m >/dev/null
[ "$(probe_kept)" = kept ] || fail "the API server dropped the field the upgraded CRD adds"
[ "$(k -n "${NS}" get canyonproject chart-e2e -o jsonpath='{.spec.chartE2eProbe}')" = kept ] \
  || fail "the new field was not stored"
same_project "after the CRD upgrade"
echo "the new field is kept; the project's Redis kept running"

log "helm rollback: the CRD before it, and the project stays"
helm rollback canyonos --namespace "${NAMESPACE}" --wait --timeout 10m >/dev/null
k get crd "${CRDS[0]}" -o yaml | grep -q chartE2eProbe && fail "the rollback left the newer CRD"
same_project "after the rollback"
echo "rolled back; the project's Redis kept running"

log "helm uninstall: the CRDs, the project and its pods stay"
helm uninstall canyonos --namespace "${NAMESPACE}" --wait --timeout 10m >/dev/null
for crd in "${CRDS[@]}"; do
  k get crd "${crd}" >/dev/null 2>&1 || fail "the uninstall deleted CRD ${crd}"
done
same_project "after the uninstall"
# The builder's namespace goes with it; the API's stay, with Postgres's disk and the
# Secret its password is in, for the next install.
k wait --for=delete namespace/canyonos-build --timeout=5m >/dev/null 2>&1 || true
k get namespace canyonos-build >/dev/null 2>&1 && fail "namespace canyonos-build is still terminating"
for ns in canyonos canyonos-dashboard; do
  k get namespace "${ns}" >/dev/null 2>&1 || fail "the uninstall deleted namespace ${ns}"
done
k -n canyonos get persistentvolumeclaim data-canyonos-db-0 >/dev/null || fail "the uninstall deleted Postgres's disk"
echo "uninstalled; the CRDs, the project and the API's namespaces stayed"

log "Installing again takes the project back"
operator
same_project "after installing again"
echo "the project is back under the operator"

log "database.url: the CanyonOS API on a Postgres of the owner's, and none of CanyonOS's"
reinstall() {  # [env...]: the chart again, from scratch, with the environment given
  helm uninstall canyonos --namespace "${NAMESPACE}" --wait --timeout 10m >/dev/null
  # Kept by the uninstall: deleted by hand, as an owner starting over would.
  k delete namespace canyonos canyonos-dashboard --ignore-not-found --timeout=5m >/dev/null \
    || fail "the API's namespaces are still terminating"
  env "$@" CANYONOS_KIND_CLUSTER="${CLUSTER_NAME}" "${HERE}/operator.sh"
}
canyonos_postgres() { k -n canyonos get statefulset,service,pvc,pod -o name 2>/dev/null | grep canyonos-db || true; }
k create namespace "${DB_NS}" >/dev/null
k apply -f - >/dev/null <<YAML
apiVersion: v1
kind: Pod
metadata: {name: postgres, namespace: ${DB_NS}, labels: {app: owners-postgres}}
spec:
  securityContext:
    runAsNonRoot: true
    runAsUser: 70
    runAsGroup: 70
    fsGroup: 70
    seccompProfile: {type: RuntimeDefault}
  containers:
    - name: postgres
      image: postgres:16-alpine
      env:
        - {name: POSTGRES_PASSWORD, value: owners-secret}
        - {name: PGDATA, value: /var/lib/postgresql/data/pgdata}
      ports: [{containerPort: 5432}]
      readinessProbe:
        exec: {command: [pg_isready, -U, postgres]}
        periodSeconds: 2
      securityContext:
        allowPrivilegeEscalation: false
        capabilities: {drop: [ALL]}
      volumeMounts:
        - {name: data, mountPath: /var/lib/postgresql/data}
        - {name: run, mountPath: /var/run/postgresql}
  volumes:
    - {name: data, emptyDir: {}}
    - {name: run, emptyDir: {}}
---
apiVersion: v1
kind: Service
metadata: {name: postgres, namespace: ${DB_NS}}
spec:
  selector: {app: owners-postgres}
  ports: [{port: 5432}]
YAML
k -n "${DB_NS}" wait --for=condition=Ready pod/postgres --timeout=5m >/dev/null \
  || fail "the owner's Postgres is not ready"
owners_psql() { k -n "${DB_NS}" exec postgres -- psql -U postgres -tAc "$1"; }
reinstall CANYONOS_KIND_DATABASE_URL="postgresql://postgres:owners-secret@postgres.${DB_NS}.svc:5432/postgres"
left="$(canyonos_postgres)"
[ -z "${left}" ] || fail "the chart runs a Postgres of its own beside the owner's: ${left}"
[ "$(k -n canyonos get deploy canyonos-api -o jsonpath='{.status.readyReplicas}')" = 1 ] \
  || fail "the CanyonOS API is not ready on the owner's Postgres"
[ "$(owners_psql "select to_regclass('public.workflow_groups') is not null")" = t ] \
  || fail "the CanyonOS API's tables are not in the owner's Postgres"
echo "no Postgres of CanyonOS's; the CanyonOS API is ready with its tables in the owner's"

log "Without database.url, the chart's own Postgres is back"
reinstall
for object in statefulset/canyonos-db service/canyonos-db persistentvolumeclaim/data-canyonos-db-0; do
  k -n canyonos get "${object}" >/dev/null 2>&1 || fail "the chart made no ${object}"
done
k -n canyonos wait --for=condition=Ready pod/canyonos-db-0 --timeout=5m >/dev/null \
  || fail "the chart's own Postgres is not ready"
same_project "after installing again without database.url"
k delete namespace "${DB_NS}" --wait=false >/dev/null
echo "the chart's own Postgres and its disk are back"

log "A second install, in another namespace: refused before anything is applied"
said="$(helm install canyonos-second /kube/chart/canyonos-operator --namespace "${SECOND_NS}" \
  --create-namespace 2>&1)" && fail "a second operator installed: ${said}"
echo "${said}" | grep -q "already installed in this cluster: Helm release \"canyonos\" in namespace \"${NAMESPACE}\"" \
  || fail "refused without saying why: ${said}"
helm status canyonos-second -n "${SECOND_NS}" >/dev/null 2>&1 && fail "the refused install left a release"
k get clusterrolebinding,clusterrole -l app.kubernetes.io/instance=canyonos-second -o name | grep -q . \
  && fail "the refused install applied cluster objects"
k delete namespace "${SECOND_NS}" --ignore-not-found --wait=false >/dev/null
echo "refused: ${said}"

log "Removing the test project"
k delete namespace "${NS}" --timeout=10m >/dev/null

log "CHART E2E PASS"
