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

{{/* The Core secret's keys a pod mounts, as projected-volume items. Call with (list $root "key1" "key2" ...). */}}
{{- define "boxes.coreItems" -}}
{{- $root := index . 0 -}}
- secret:
    name: {{ $root.Values.coreSecret.existingSecret }}
    items:
{{- range $k := rest . }}
      - key: {{ $k }}
        path: {{ $k }}
        mode: 0440
{{- end }}
{{- end }}

{{/* Pod Identity role, recorded on the account for the self-check (the association itself is Terraform's). */}}
{{- define "boxes.roleAnnotation" -}}
{{- $role := index (index . 0).Values.pod_identity_roles (index . 1) | default "" -}}
{{- if $role }}
annotations:
  switch.dev/pod-identity-role: {{ $role | quote }}
{{- end }}
{{- end }}
