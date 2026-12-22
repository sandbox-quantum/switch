{{/* `X.f` unchanged between object and oldObject, set or not: (list "object.spec" "oldObject.spec" "field"). */}}
{{- define "boxes.same" -}}
{{- $x := printf "%s.%s" (index . 0) (index . 2) -}}
{{- $y := printf "%s.%s" (index . 1) (index . 2) -}}
(has({{ $x }}) == has({{ $y }}) && (!has({{ $x }}) || {{ $x }} == {{ $y }}))
{{- end }}

{{/* Every field in the list unchanged: (list X Y (list "f1" "f2" ...)). */}}
{{- define "boxes.sameAll" -}}
{{- $x := index . 0 -}}{{- $y := index . 1 -}}
{{- $parts := list -}}
{{- range $f := index . 2 -}}
{{- $parts = append $parts (include "boxes.same" (list $x $y $f)) -}}
{{- end -}}
{{- join " && " $parts -}}
{{- end }}

{{/* The binding every policy gets: deny, cluster-wide. */}}
{{- define "boxes.binding" -}}
---
apiVersion: admissionregistration.k8s.io/v1
kind: ValidatingAdmissionPolicyBinding
metadata:
  name: {{ .name }}
  labels:
    {{- include "boxes.labels" .root | nindent 4 }}
spec:
  policyName: {{ .name }}
  validationActions: [Deny]
{{- end }}
