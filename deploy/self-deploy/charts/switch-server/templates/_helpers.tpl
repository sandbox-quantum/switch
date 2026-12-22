{{- define "switchServer.labels" -}}
app.kubernetes.io/name: switch-server
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
switch.dev/release: {{ .Values.release | quote }}
switch.dev/deployment: {{ .Values.deployment | quote }}
{{- end }}

{{- /* The `switch` chart's Service names: its fullname is the release name. */ -}}
{{- define "switchServer.coreService" -}}{{ .Release.Name | trunc 63 | trimSuffix "-" }}-switch-core{{- end }}
{{- define "switchServer.gatewayService" -}}{{ .Release.Name | trunc 63 | trimSuffix "-" }}-gateway{{- end }}

{{- /* The server's host name, from switch.switchCore.gatewayPublicUrl. */ -}}
{{- define "switchServer.host" -}}
{{- trimPrefix "https://" (toString .Values.switch.switchCore.gatewayPublicUrl) | splitList ":" | first -}}
{{- end }}

{{- /* The box cluster's routes on switch-core: on the internal load balancer only, and refused on the public one.
(/gateway/hosted-selfcheck is the self-check's report, from the boxes cluster's CronJob, for the cluster dashboard.)
(/gateway/hosted-machines is people's own, from the dashboard and Console, and stays public.) */ -}}
{{- define "switchServer.hostedPaths" -}}
{{- list "/gateway/hosted-controller" "/gateway/hosted-provisioner" "/gateway/hosted-network" "/gateway/hosted-selfcheck" | toJson -}}
{{- end }}

{{- /* An ExternalSecret's remote key under switch/<deployment>/. */ -}}
{{- define "switchServer.remote" -}}
switch/{{ .root.Values.deployment }}/{{ .key }}
{{- end }}

{{- define "switchServer.externalSecret" -}}
apiVersion: {{ .root.Values.externalSecrets.apiVersion }}
kind: ExternalSecret
metadata:
  name: {{ .name }}
  labels:
    {{- include "switchServer.labels" .root | nindent 4 }}
  annotations:
    "helm.sh/hook": pre-install,pre-upgrade
    "helm.sh/hook-weight": "-20"
    "helm.sh/hook-delete-policy": before-hook-creation
spec:
  refreshInterval: {{ .root.Values.externalSecrets.refreshInterval }}
  secretStoreRef:
    kind: {{ .root.Values.externalSecrets.store.kind }}
    name: {{ .root.Values.externalSecrets.store.name }}
  target:
    name: {{ .name }}
    # Orphan: the hook is made again on every upgrade, and a Secret it owned would be deleted with the old one,
    # under pods reading it. The Secret stays, and is updated; the namespace's teardown removes it.
    creationPolicy: Orphan
    deletionPolicy: Retain
    {{- with .template }}
    template:
      engineVersion: v2
      {{- toYaml . | nindent 6 }}
    {{- end }}
  data:
    {{- range .data }}
    - secretKey: {{ .secretKey }}
      remoteRef:
        key: {{ .key }}
        {{- with .property }}
        property: {{ . }}
        {{- end }}
    {{- end }}
{{- end }}
