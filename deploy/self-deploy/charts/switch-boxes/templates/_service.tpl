{{/*
One hosted service: a Deployment of one replica from the controller image, on its own account, with its token
projected (expiring) only when it calls the API, its files read-only, nothing else mounted.
Call with dict: root, name, namespace, account, command, env (list of name/value maps), items (projected sources),
resources, token (bool), and optional raw YAML: extraEnv, extraMounts, extraVolumes; checksum (its config, as text).
*/}}
{{- define "boxes.service" -}}
{{- $root := .root -}}
apiVersion: apps/v1
kind: Deployment
metadata:
  name: {{ .name }}
  namespace: {{ .namespace }}
  labels:
    {{- include "boxes.labels" $root | nindent 4 }}
    app: {{ .name }}
spec:
  replicas: 1
  # One writer at a time: the old pod stops before the new one starts.
  strategy:
    type: Recreate
  selector:
    matchLabels:
      app: {{ .name }}
  template:
    metadata:
      labels:
        app: {{ .name }}
        app.kubernetes.io/part-of: switch-boxes
      annotations:
        switch.dev/release: {{ $root.Values.release.release | default "unset" | quote }}
        {{- with .checksum }}
        # The service's own configuration: a change rolls its pod (a mounted ConfigMap alone never restarts it).
        checksum/config: {{ . | sha256sum | trunc 16 }}
        {{- end }}
    spec:
      serviceAccountName: {{ .account }}
      automountServiceAccountToken: false
      enableServiceLinks: false
      priorityClassName: switch-shared-services
      securityContext:
        {{- include "boxes.podSecurity" $root | nindent 8 }}
      containers:
        - name: {{ .name }}
          image: {{ include "boxes.controllerImage" $root }}
          imagePullPolicy: IfNotPresent
          command: [{{ .command | quote }}]
          env:
            {{- range .env }}
            - name: {{ .name }}
              value: {{ .value | quote }}
            {{- end }}
            {{- with .extraEnv }}
            {{- . | nindent 12 }}
            {{- end }}
          securityContext:
            {{- include "boxes.containerSecurity" $root | nindent 12 }}
          resources:
            {{- toYaml .resources | nindent 12 }}
          volumeMounts:
            - name: tmp
              mountPath: /tmp
            {{- if .items }}
            - name: files
              mountPath: /etc/switch-boxes
              readOnly: true
            {{- end }}
            {{- with .extraMounts }}
            {{- . | nindent 12 }}
            {{- end }}
            {{- if .token }}
            - name: kube-api
              mountPath: /var/run/secrets/kubernetes.io/serviceaccount
              readOnly: true
            {{- end }}
      volumes:
        - name: tmp
          emptyDir:
            sizeLimit: 64Mi
        {{- if .items }}
        - name: files
          projected:
            defaultMode: 0440
            sources:
              {{- .items | nindent 14 }}
        {{- end }}
        {{- with .extraVolumes }}
        {{- . | nindent 8 }}
        {{- end }}
        {{- if .token }}
        - name: kube-api
          projected:
            defaultMode: 0440
            sources:
              - serviceAccountToken:
                  path: token
                  expirationSeconds: 3600
              - configMap:
                  name: kube-root-ca.crt
                  items:
                    - key: ca.crt
                      path: ca.crt
              - downwardAPI:
                  items:
                    - path: namespace
                      fieldRef:
                        fieldPath: metadata.namespace
        {{- end }}
{{- end }}
