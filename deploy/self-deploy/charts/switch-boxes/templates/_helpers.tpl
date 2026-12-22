{{/* The box namespace pattern, the contract's box_namespace. */}}
{{- define "boxes.boxNamespaceRe" -}}^agents-(user|box)-k1-[0-9a-f]{16}${{- end }}

{{/* An image, refused unless pinned by digest. Call with (list "what" "image"). */}}
{{- define "boxes.image" -}}
{{- $what := index . 0 -}}
{{- $image := index . 1 -}}
{{- if not (regexMatch "^[a-z0-9][a-z0-9./_:-]*@sha256:[0-9a-f]{64}$" (default "" $image)) -}}
{{- fail (printf "%s must be an image pinned by digest (repo@sha256:<64 hex>), got %q" $what (default "" $image)) -}}
{{- end -}}
{{- $image -}}
{{- end }}

{{- define "boxes.labels" -}}
app.kubernetes.io/part-of: switch-boxes
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version | replace "+" "_" }}
switch.dev/release: {{ .Values.release.release | default "unset" | quote }}
{{- end }}

{{/* The pod security every service runs with: non-root, the default seccomp profile, no token unless it needs one. */}}
{{- define "boxes.podSecurity" -}}
runAsNonRoot: true
runAsUser: 10001
runAsGroup: 10001
fsGroup: 10001
seccompProfile:
  type: RuntimeDefault
{{- end }}

{{- define "boxes.containerSecurity" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
privileged: false
capabilities:
  drop: ["ALL"]
{{- end }}

{{/* The shared-services scheduling: never on a box machine (they don't tolerate its taint), spread over zones. */}}
{{- define "boxes.spread" -}}
topologySpreadConstraints:
  - maxSkew: 1
    topologyKey: topology.kubernetes.io/zone
    whenUnsatisfiable: ScheduleAnyway
    labelSelector:
      matchLabels:
        app: {{ . }}
{{- end }}

{{/* The account name of a service, as `system:serviceaccount:<ns>:<name>`. */}}
{{- define "boxes.user" -}}
system:serviceaccount:{{ index . 0 }}:{{ index . 1 }}
{{- end }}

{{/*
A service's files, as projected-volume sources: its own Secret's keys (each to the path the service reads), and Core's
CA (and the box CA) from the public ConfigMap. Call with (list $root "switch-boxes-<service>" (list (list key path) ...)).
*/}}
{{- define "boxes.files" -}}
{{- $root := index . 0 -}}
- secret:
    name: {{ index . 1 }}
    items:
{{- range $kp := index . 2 }}
      - key: {{ index $kp 0 }}
        path: {{ index $kp 1 }}
        mode: 0440
{{- end }}
- configMap:
    name: switch-boxes-ca
    items:
      - key: core-ca.crt
        path: core-ca.crt
      - key: box-ca.crt
        path: box-ca.crt
{{- end }}

{{/* Pod Identity role, recorded on the account for the self-check (the association itself is Terraform's). */}}
{{- define "boxes.roleAnnotation" -}}
{{- $role := index (index . 0).Values.pod_identity_roles (index . 1) | default "" -}}
{{- if $role }}
annotations:
  switch.dev/pod-identity-role: {{ $role | quote }}
{{- end }}
{{- end }}

{{/* The hosted controller image: release.json's `controller`, or `box-controller`. */}}
{{- define "boxes.controllerImage" -}}
{{- $r := .Values.release -}}
{{- include "boxes.image" (list "release.controller" (default (index $r "box-controller") $r.controller)) -}}
{{- end }}
