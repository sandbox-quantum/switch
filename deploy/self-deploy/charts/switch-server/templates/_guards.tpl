{{/*
The self-deploy rules, checked before anything renders. Each failure says what to change.
*/}}
{{- define "switchServer.guards" -}}
{{- $s := .Values.switch -}}
{{- $digest := "^[a-z0-9][a-z0-9./_-]*(:[0-9]+)?/[a-z0-9][a-z0-9./_-]*@sha256:[0-9a-f]{64}$" -}}

{{- if not (regexMatch "^[0-9]{4}\\.[0-9]{2}\\.[0-9]+([.-][0-9A-Za-z.]+)?$" (toString .Values.release)) -}}
{{- fail "release must be the release's version from release.json, e.g. 2027.01.0" -}}
{{- end -}}
{{- range $name, $image := dict "switch.switchCore.image" $s.switchCore.image "switch.gateway.image" $s.gateway.image -}}
{{- if not (regexMatch $digest (toString $image)) -}}
{{- fail (printf "%s must be a full image name pinned by digest (<registry>/<name>@sha256:<64 hex>), from release.json, never a tag" $name) -}}
{{- end -}}
{{- end -}}
{{- if $s.decision.enabled -}}
{{- fail "switch.decision.enabled: the decision service isn't part of a self-deployed install" -}}
{{- end -}}

{{- /* Credentials: from Secrets only. */ -}}
{{- if not $s.secrets.existingSecret -}}
{{- fail "switch.secrets.existingSecret must name the Secret with switch-core's credentials (switch-core)" -}}
{{- end -}}
{{- range $key, $value := $s.secrets -}}
{{- if and (ne $key "existingSecret") (not (empty $value)) -}}
{{- fail (printf "switch.secrets.%s is set: a credential never goes in values. Put it in the Secret named by switch.secrets.existingSecret" $key) -}}
{{- end -}}
{{- end -}}

{{- /* The database: yours, verified, with a restricted role. */ -}}
{{- $pg := $s.postgresql -}}
{{- if ne $pg.mode "existing" -}}
{{- fail "switch.postgresql.mode must be existing: a self-deployed install uses its own Postgres (RDS), never one in the cluster" -}}
{{- end -}}
{{- if not (has $pg.sslMode (list "verify-full" "verify-ca")) -}}
{{- fail "switch.postgresql.sslMode must be verify-full (or verify-ca): the database's certificate is checked" -}}
{{- end -}}
{{- if or $pg.caBundle.contents (not $pg.caBundle.existingConfigMap) -}}
{{- fail "switch.postgresql.caBundle.existingConfigMap must name the ConfigMap with the RDS certificate bundle (switch-db-ca), and caBundle.contents stay empty" -}}
{{- end -}}
{{- if not $pg.external.host -}}
{{- fail "switch.postgresql.external.host must be the RDS endpoint (Terraform's db_endpoint)" -}}
{{- end -}}
{{- if not (and $pg.existingSecret $pg.owner.existingSecret $pg.owner.username) -}}
{{- fail "switch.postgresql.existingSecret, owner.existingSecret and owner.username must be set: the runtime role's password, and the owner who migrates (the RDS master user)" -}}
{{- end -}}
{{- if eq $pg.owner.username $pg.external.username -}}
{{- fail "switch.postgresql.owner.username and external.username must differ: switch-core serves as a restricted role, never the owner" -}}
{{- end -}}
{{- if not $pg.requireRestrictedRole -}}
{{- fail "switch.postgresql.requireRestrictedRole must stay true: row-level security is what keeps workspaces apart" -}}
{{- end -}}

{{- /* Hosted agents. */ -}}
{{- if not $s.switchCore.hostedControllerSecret -}}
{{- fail "switch.switchCore.hostedControllerSecret must name the box cluster's settings Secret (switch-hosted-controller)" -}}
{{- end -}}
{{- if not $s.switchCore.visibilityKeyedIdKeySecret -}}
{{- fail "switch.switchCore.visibilityKeyedIdKeySecret must name the Secret with the key boxes are named by (switch-visibility-key)" -}}
{{- end -}}
{{- if not (regexMatch "^https://[a-z0-9.-]+(:[0-9]+)?$" (toString $s.switchCore.gatewayPublicUrl)) -}}
{{- fail "switch.switchCore.gatewayPublicUrl must be https://<host> (Terraform's server_url), with no path" -}}
{{- end -}}
{{- $host := trimPrefix "https://" (toString $s.switchCore.gatewayPublicUrl) | splitList ":" | first -}}
{{- if ne (toString $s.clientIdentity.serverName) $host -}}
{{- fail (printf "switch.clientIdentity.serverName must be the server's host name, %s" $host) -}}
{{- end -}}
{{- if or $s.retainTuwunelData $s.retainMattermostData -}}
{{- fail "switch.retainTuwunelData and retainMattermostData must be false: a fresh install has no old homeserver disk" -}}
{{- end -}}

{{- /* The ingress: the box cluster's calls reach switch-core with room for 4 MiB. */ -}}
{{- if eq $s.ingress.mode "managed" -}}
{{- if ne (toString $s.ingress.host) $host -}}
{{- fail (printf "switch.ingress.host must be the server's host name, %s" $host) -}}
{{- end -}}
{{- if not $s.ingress.tls.enabled -}}
{{- fail "switch.ingress.tls.enabled must be true: the server is reached over HTTPS only" -}}
{{- end -}}
{{- range $path := list "/gateway/hosted-controller" "/gateway/hosted-provisioner" "/gateway/hosted-network" "/gateway/hosted-machines" -}}
{{- if not (has $path $s.ingress.agentApiPaths) -}}
{{- fail (printf "switch.ingress.agentApiPaths must route %s to switch-core: through the gateway, the box cluster's requests are cut at 1 MiB" $path) -}}
{{- end -}}
{{- end -}}
{{- $body := index ($s.ingress.annotations | default dict) "nginx.ingress.kubernetes.io/proxy-body-size" -}}
{{- if $body -}}
{{- $mib := regexReplaceAll "[mM]$" (toString $body) "" -}}
{{- if or (not (regexMatch "^[0-9]+[mM]$" (toString $body))) (lt (atoi $mib) 5) -}}
{{- fail "switch.ingress.annotations: proxy-body-size must be at least 5m: the box cluster's claims and reports can be 4 MiB" -}}
{{- end -}}
{{- end -}}
{{- else if ne $s.ingress.mode "existing" -}}
{{- fail "switch.ingress.mode must be managed or existing" -}}
{{- end -}}
{{- end -}}
