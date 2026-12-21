{{/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/}}

{{- define "canyonos.labels" -}}
app.kubernetes.io/name: canyonos-operator
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end }}

{{- define "canyonos.selector" -}}
app.kubernetes.io/name: canyonos-operator
app.kubernetes.io/instance: {{ .Release.Name }}
control-plane: controller-manager
{{- end }}

{{/* Where CanyonOS's own images come from; empty would render "/canyonos-core:x" unnoticed. */}}
{{- define "canyonos.imageRegistry" -}}
{{ required "imageRegistry is required: the registry CanyonOS's images come from, such as ghcr.io/canyoncodecoreai" .Values.imageRegistry | trimSuffix "/" }}
{{- end }}

{{- define "canyonos.image" -}}
{{- $repository := .Values.image.repository | default (printf "%s/canyonos-operator" (include "canyonos.imageRegistry" .)) -}}
{{- if .Values.image.digest -}}
{{ $repository }}@{{ .Values.image.digest }}
{{- else -}}
{{ $repository }}:{{ .Values.image.tag | default .Chart.AppVersion }}
{{- end -}}
{{- end }}

{{/* (list "name" value): "true" or "false" when the value says so, as a bool or a string
in any case (--set-string, GitOps tools); "" when it is unset or empty. Anything else
fails, naming the value. */}}
{{- define "canyonos.setting" -}}
{{- $name := index . 0 -}}
{{- $value := index . 1 -}}
{{- if not (kindIs "invalid" $value) -}}
{{- $text := toString $value | lower -}}
{{- if has $text (list "true" "false") -}}
{{ $text }}
{{- else if ne $text "" -}}
{{- fail (printf "%s must be true or false, not %q" $name (toString $value)) -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/* "true" on OpenShift: the openshift value when set, else the cluster's security API
(SecurityContextConstraints). */}}
{{- define "canyonos.openshift" -}}
{{- include "canyonos.setting" (list "openshift" .Values.openshift) | default (toString (.Capabilities.APIVersions.Has "security.openshift.io/v1")) -}}
{{- end }}

{{/* "true" when pods run as the user IDs CanyonOS's images expect: fixedUsers when set,
otherwise everywhere but OpenShift, which assigns each namespace its own range. Earlier
releases had dashboard.fixedUsers instead, true by default; false there, set for
OpenShift, still counts (`helm upgrade --reuse-values` keeps it). */}}
{{- define "canyonos.fixedUsers" -}}
{{- $earlier := include "canyonos.setting" (list "dashboard.fixedUsers" (dig "fixedUsers" "" (.Values.dashboard | default dict))) | eq "false" | ternary "false" "" -}}
{{- include "canyonos.setting" (list "fixedUsers" .Values.fixedUsers) | default $earlier | default (toString (ne (include "canyonos.openshift" .) "true")) -}}
{{- end }}

{{/* A CanyonOS image of this chart's release: (list . "core") is canyonos-core. */}}
{{- define "canyonos.releaseImage" -}}
{{- $root := index . 0 -}}
{{ include "canyonos.imageRegistry" $root }}/canyonos-{{ index . 1 }}:{{ $root.Chart.AppVersion }}
{{- end }}

{{/* A pod's labels: (list . (dict ...)) is its own, then podLabels, which never replace
them (they select the pod). Each value a string, as Kubernetes wants. */}}
{{- define "canyonos.podLabels" -}}
{{- $root := index . 0 -}}
{{- $labels := merge (deepCopy (index . 1)) (deepCopy ($root.Values.podLabels | default dict)) -}}
{{- range $key, $value := $labels }}
{{ $key }}: {{ $value | toString | quote }}
{{- end }}
{{- end }}

{{/* A pod's registry logins and priority, its own or else the top-level ones, and where
it runs: (list . .Values.builder) for the builder's. Only what is set is written. */}}
{{- define "canyonos.podExtras" -}}
{{- $root := index . 0 -}}
{{- $own := index . 1 -}}
{{- with $own.imagePullSecrets | default $root.Values.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with $own.priorityClassName | default $root.Values.priorityClassName }}
priorityClassName: {{ . }}
{{- end }}
{{- with $own.nodeSelector }}
nodeSelector:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with $own.tolerations }}
tolerations:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with $own.affinity }}
affinity:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end }}

{{/* The settings api, database and dashboard default to. An upgrade with --reuse-values
keeps the values of the release it upgrades, which may lack some: these count then (the
Operator workflow checks values.yaml gives the same). */}}
{{- define "canyonos.defaults" -}}
api:
  namespace: canyonos
  createNamespace: true
  image: ""
  pullPolicy: IfNotPresent
  existingSecret: ""
  workspaceSize: 4Gi
  metricsRawRetentionDays: 3
  metricsRollupRetentionDays: 120
  logsRetentionDays: 7
  logsWarningRetentionDays: 30
  resources:
    api: {requests: {cpu: 50m, memory: 256Mi}, limits: {memory: 1Gi}}
    core: {requests: {cpu: 50m, memory: 128Mi}, limits: {memory: 1Gi}}
  ingress: {enabled: false, host: "", className: "", tls: false, tlsSecretName: "", annotations: {}}
  nodeSelector: {}
  tolerations: []
  affinity: {}
  imagePullSecrets: []
  priorityClassName: ""
database:
  url: ""
  image: postgres:16-alpine
  storage: 1Gi
  storageClassName: ""
  resources: {requests: {cpu: 50m, memory: 128Mi}, limits: {memory: 512Mi}}
dashboard:
  image: ""
  resources: {requests: {cpu: 10m, memory: 32Mi}, limits: {memory: 128Mi}}
{{- end }}

{{/* The CanyonOS API's, its database's and the dashboard's settings, as YAML: (include
"canyonos.settings" . | fromYaml). Each is its key under api, database or dashboard, else
the key it had up to v0.2.4, else its default. A new key that holds its default yields to
an old key that is set, so an earlier release's values file, or --reuse-values, still
counts. Old keys are read until v0.2.6; deprecated lists those set, for NOTES.txt. */}}
{{- define "canyonos.settings" -}}
{{- $dashboard := .Values.dashboard | default dict -}}
{{- $oldResources := $dashboard.resources | default dict -}}
{{- $oldIngress := dig "api" "ingress" dict $dashboard -}}
{{- $api := .Values.api | default dict -}}
{{- $apiResources := $api.resources | default dict -}}
{{- $apiIngress := $api.ingress | default dict -}}
{{- $database := .Values.database | default dict -}}
{{- /* dashboard.resources held db, api, core and web up to v0.2.4; now the web's alone. */}}
{{- $webResources := omit $oldResources "db" "api" "core" "web" -}}
{{- $moves := list
  (list "api.namespace" $api.namespace "dashboard.namespace" $dashboard.namespace)
  (list "api.createNamespace" $api.createNamespace "dashboard.createNamespace" $dashboard.createNamespace)
  (list "api.image" $api.image "dashboard.apiImage" $dashboard.apiImage)
  (list "api.pullPolicy" $api.pullPolicy "dashboard.pullPolicy" $dashboard.pullPolicy)
  (list "api.existingSecret" $api.existingSecret "dashboard.existingSecret" $dashboard.existingSecret)
  (list "api.workspaceSize" $api.workspaceSize "dashboard.workspaceSize" $dashboard.workspaceSize)
  (list "api.metricsRawRetentionDays" $api.metricsRawRetentionDays "dashboard.metricsRawRetentionDays" $dashboard.metricsRawRetentionDays)
  (list "api.metricsRollupRetentionDays" $api.metricsRollupRetentionDays "dashboard.metricsRollupRetentionDays" $dashboard.metricsRollupRetentionDays)
  (list "api.logsRetentionDays" $api.logsRetentionDays "dashboard.logsRetentionDays" $dashboard.logsRetentionDays)
  (list "api.logsWarningRetentionDays" $api.logsWarningRetentionDays "dashboard.logsWarningRetentionDays" $dashboard.logsWarningRetentionDays)
  (list "api.resources.api" $apiResources.api "dashboard.resources.api" $oldResources.api)
  (list "api.resources.core" $apiResources.core "dashboard.resources.core" $oldResources.core)
  (list "api.ingress.enabled" $apiIngress.enabled "dashboard.api.ingress.enabled" $oldIngress.enabled)
  (list "api.ingress.host" $apiIngress.host "dashboard.api.ingress.host" $oldIngress.host)
  (list "api.ingress.className" $apiIngress.className "dashboard.api.ingress.className" $oldIngress.className)
  (list "api.ingress.tls" $apiIngress.tls "dashboard.api.ingress.tls" $oldIngress.tls)
  (list "api.ingress.tlsSecretName" $apiIngress.tlsSecretName "dashboard.api.ingress.tlsSecretName" $oldIngress.tlsSecretName)
  (list "api.ingress.annotations" $apiIngress.annotations "dashboard.api.ingress.annotations" $oldIngress.annotations)
  (list "api.nodeSelector" $api.nodeSelector "dashboard.nodeSelector" $dashboard.nodeSelector)
  (list "api.tolerations" $api.tolerations "dashboard.tolerations" $dashboard.tolerations)
  (list "api.affinity" $api.affinity "dashboard.affinity" $dashboard.affinity)
  (list "api.imagePullSecrets" $api.imagePullSecrets "dashboard.imagePullSecrets" $dashboard.imagePullSecrets)
  (list "api.priorityClassName" $api.priorityClassName "dashboard.priorityClassName" $dashboard.priorityClassName)
  (list "database.url" $database.url "databaseUrl" .Values.databaseUrl)
  (list "database.image" $database.image "dashboard.dbImage" $dashboard.dbImage)
  (list "database.storage" $database.storage "dashboard.storage" $dashboard.storage)
  (list "database.storageClassName" $database.storageClassName "dashboard.storageClassName" $dashboard.storageClassName)
  (list "database.resources" $database.resources "dashboard.resources.db" $oldResources.db)
  (list "dashboard.image" $dashboard.image "dashboard.webImage" $dashboard.webImage)
  (list "dashboard.resources" $webResources "dashboard.resources.web" $oldResources.web) -}}
{{- $defaults := include "canyonos.defaults" . | fromYaml -}}
{{- $enabled := include "canyonos.setting" (list "dashboard.enabled" $dashboard.enabled) | default "true" -}}
{{- $settings := dict "dashboard" (dict "enabled" (eq $enabled "true")) "deprecated" list -}}
{{- range $move := $moves }}
{{- $path := splitList "." (index $move 0) }}
{{- $default := $defaults }}
{{- range $key := $path }}{{ $default = index $default $key }}{{ end }}
{{- $value := $default }}
{{- $oldValue := index $move 3 }}
{{- if and (not (kindIs "invalid" $oldValue)) (or (kindIs "bool" $oldValue) (not (empty $oldValue))) }}
{{- $value = $oldValue }}
{{- if and (kindIs "map" $oldValue) (kindIs "map" $default) }}
{{- $value = mergeOverwrite (deepCopy $default) $oldValue }}
{{- end }}
{{- $_ := set $settings "deprecated" (append $settings.deprecated (printf "%s (now %s)" (index $move 2) (index $move 0))) }}
{{- end }}
{{- $newValue := index $move 1 }}
{{- if and (not (kindIs "invalid" $newValue)) (or (kindIs "bool" $newValue) (not (empty $newValue))) (ne (toYaml $newValue) (toYaml $default)) }}
{{- $value = $newValue }}
{{- end }}
{{- $node := $settings }}
{{- range $key := initial $path }}
{{- if not (hasKey $node $key) }}{{ $_ := set $node $key (dict) }}{{ end }}
{{- $node = index $node $key }}
{{- end }}
{{- $_ := set $node (last $path) $value }}
{{- end }}
{{- toYaml $settings -}}
{{- end }}

{{/* The namespaces of the CanyonOS API up to v0.2.4 (dashboard.namespace, by default
canyonos-dashboard) that this release made and still has, other than api.namespace's, as
YAML {names: [...]}. Each is rendered again, kept (helm.sh/resource-policy), so dropping it
from the chart never deletes it, and with it the old Postgres disk and Secret. lookup finds
nothing when the chart is rendered without a cluster (helm template). Until v0.2.6. */}}
{{- define "canyonos.keptNamespaces" -}}
{{- $namespace := (include "canyonos.settings" . | fromYaml).api.namespace -}}
{{- $kept := list -}}
{{- range $name := uniq (compact (list (dig "namespace" "" ($.Values.dashboard | default dict)) "canyonos-dashboard")) }}
{{- $found := lookup "v1" "Namespace" "" $name }}
{{- $annotations := dig "metadata" "annotations" dict $found }}
{{- if and $found (ne $name $namespace) (ne (dig "status" "phase" "" $found) "Terminating")
  (eq (index $annotations "meta.helm.sh/release-name" | default "") $.Release.Name)
  (eq (index $annotations "meta.helm.sh/release-namespace" | default "") $.Release.Namespace) }}
{{- $kept = append $kept $name }}
{{- end }}
{{- end }}
{{- toYaml (dict "names" $kept) -}}
{{- end }}

{{- define "canyonos.apiNamespace" -}}
{{ (include "canyonos.settings" . | fromYaml).api.namespace }}
{{- end }}
