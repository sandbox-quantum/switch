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
{{- if not (has "private_cluster" ((($s.switchCore.featureFlags | default dict).enabled) | default list)) -}}
{{- fail "switch.switchCore.featureFlags.enabled must keep private_cluster: it marks a self-deployed install, which the cluster dashboard and the self-check report need" -}}
{{- end -}}
{{- if ne (toString ($s.global | default dict).waitImage) "switch-core" -}}
{{- fail "switch.global.waitImage must be switch-core: the release ships no other image for the wait-for init containers" -}}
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

{{- /* The load balancers: the box cluster's routes on the internal one only. */ -}}
{{- if ne $s.ingress.mode "existing" -}}
{{- fail "switch.ingress.mode must stay existing: this chart renders the two Ingresses (ingress.public and ingress.internal)" -}}
{{- end -}}
{{- $pub := .Values.ingress.public -}}
{{- $int := .Values.ingress.internal -}}
{{- if and $pub.host (ne (toString $pub.host) $host) -}}
{{- fail (printf "ingress.public.host must be the server's host name, %s (or left empty)" $host) -}}
{{- end -}}
{{- range $path := $s.ingress.agentApiPaths -}}
{{- if hasPrefix "/gateway/hosted-" $path -}}
{{- fail (printf "switch.ingress.agentApiPaths has %s: the box cluster's routes never go on the public load balancer, only the internal one" $path) -}}
{{- end -}}
{{- if or (eq $path "/") (eq $path "/gateway") -}}
{{- fail (printf "switch.ingress.agentApiPaths has %s, which would put the box cluster's routes on the public load balancer" $path) -}}
{{- end -}}
{{- end -}}
{{- if not (regexMatch "^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$" (toString $int.host)) -}}
{{- fail "ingress.internal.host must be the box cluster's host for Core (Terraform's boxes_api_host)" -}}
{{- end -}}
{{- if or (eq (toString $int.host) $host) (not (hasSuffix (printf ".%s" $host) (toString $int.host))) -}}
{{- fail (printf "ingress.internal.host must be a name under %s (boxes-api.%s), which the certificate covers" $host $host) -}}
{{- end -}}
{{- if and (eq $int.className "alb") (not $int.securityGroupId) (not $int.openToVpc) -}}
{{- fail "ingress.internal.securityGroupId must name the security group admitting only the box cluster's system nodes (or set ingress.internal.openToVpc: true to let the whole VPC reach it)" -}}
{{- end -}}
{{- if and $int.securityGroupId $int.openToVpc -}}
{{- fail "ingress.internal: securityGroupId and openToVpc can't both be set" -}}
{{- end -}}
{{- if and (eq $pub.className "alb") (eq $int.className "alb") (not .Values.ingress.certificateArn) -}}
{{- fail "ingress.certificateArn must be the ACM certificate (Terraform's certificate_arn)" -}}
{{- end -}}
{{- range $path := (include "switchServer.hostedPaths" . | fromJsonArray) -}}
{{- if not (has $path ($s.gateway.refusedPaths | default list)) -}}
{{- fail (printf "switch.gateway.refusedPaths must hold %s: the public load balancer's catch-all reaches the gateway, which would pass it to switch-core" $path) -}}
{{- end -}}
{{- end -}}
{{- if not (has (index ($pub.annotations | default dict) "alb.ingress.kubernetes.io/actions.hosted-refused" | default "") (list "")) -}}
{{- fail "ingress.public.annotations: actions.hosted-refused is the chart's own (the box cluster's routes answered 404); leave it out" -}}
{{- end -}}
{{- $scheme := index ($int.annotations | default dict) "alb.ingress.kubernetes.io/scheme" -}}
{{- if and $scheme (ne $scheme "internal") -}}
{{- fail "ingress.internal.annotations: alb.ingress.kubernetes.io/scheme must stay internal" -}}
{{- end -}}
{{- $groupPub := index ($pub.annotations | default dict) "alb.ingress.kubernetes.io/group.name" -}}
{{- $groupInt := index ($int.annotations | default dict) "alb.ingress.kubernetes.io/group.name" -}}
{{- if and $groupPub $groupInt (eq $groupPub $groupInt) -}}
{{- fail "ingress.public and ingress.internal share an ALB group: they must be two load balancers" -}}
{{- end -}}
{{- if ne $int.className "alb" -}}
{{- $body := index ($int.annotations | default dict) "nginx.ingress.kubernetes.io/proxy-body-size" -}}
{{- if $body -}}
{{- $mib := regexReplaceAll "[mM]$" (toString $body) "" -}}
{{- if or (not (regexMatch "^[0-9]+[mM]$" (toString $body))) (lt (atoi $mib) 5) -}}
{{- fail "ingress.internal.annotations: proxy-body-size must be at least 5m: the box cluster's claims and reports can be 4 MiB" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- /* External Secrets: the names agree, and nothing is a value. */ -}}
{{- if .Values.externalSecrets.enabled -}}
{{- if not (regexMatch "^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$" (toString .Values.deployment)) -}}
{{- fail "deployment must be this install's name (Terraform's deployment_name): lower case letters, digits and -" -}}
{{- end -}}
{{- if not (regexMatch "^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$" (toString .Values.adminEmail)) -}}
{{- fail "adminEmail must be the first admin's e-mail address" -}}
{{- end -}}
{{- if and .Values.externalSecrets.store.create (ne .Values.externalSecrets.store.kind "SecretStore") -}}
{{- fail "externalSecrets.store.kind must be SecretStore when this chart makes it: a namespaced store serves this namespace only" -}}
{{- end -}}
{{- if and .Values.externalSecrets.store.create (not (regexMatch "^[a-z]{2}(-gov)?-[a-z]+-[0-9]$" (toString .Values.externalSecrets.store.region))) -}}
{{- fail "externalSecrets.store.region must be the AWS region (Terraform's region)" -}}
{{- end -}}
{{- if not .Values.externalSecrets.dbOwner.key -}}
{{- fail "externalSecrets.dbOwner.key must name the RDS master's secret (Terraform's db_master_secret_arn)" -}}
{{- end -}}
{{- with .Values.switch.switchCore.hostedMore -}}
{{- if and .awsAccountLast4 (not (regexMatch "^[0-9]{4}$" (toString .awsAccountLast4))) -}}
{{- fail "switch.switchCore.hostedMore.awsAccountLast4 must be the account id's last 4 digits, never more (the full id never reaches Switch)" -}}
{{- end -}}
{{- if and .costDeploymentTag (ne (toString .costDeploymentTag) (toString $.Values.deployment)) -}}
{{- fail "switch.switchCore.hostedMore.costDeploymentTag must be this install's deployment (the switch:deployment tag on everything Terraform made)" -}}
{{- end -}}
{{- if and .awsRegion (not (regexMatch "^[a-z]{2}(-gov)?-[a-z]+-[0-9]$" (toString .awsRegion))) -}}
{{- fail "switch.switchCore.hostedMore.awsRegion must be an AWS region" -}}
{{- end -}}
{{- if and (hasKey . "alertTargetSet") (not (has (toString .alertTargetSet) (list "" "true" "false"))) -}}
{{- fail "switch.switchCore.hostedMore.alertTargetSet must be true or false (never the address)" -}}
{{- end -}}
{{- if and .boxUpdateMode (not (has .boxUpdateMode (list "pinned" "automatic"))) -}}
{{- fail "switch.switchCore.hostedMore.boxUpdateMode must be pinned or automatic" -}}
{{- end -}}
{{- if and .awsAccountAlias (not (regexMatch "^[a-z0-9]([a-z0-9-]{1,61}[a-z0-9])?$" (toString .awsAccountAlias))) -}}
{{- fail "switch.switchCore.hostedMore.awsAccountAlias must be an AWS account alias" -}}
{{- end -}}
{{- end -}}
{{- with .Values.externalSecrets.keys.selfcheckToken -}}
{{- if not (hasPrefix "shared/" .) -}}
{{- fail "externalSecrets.keys.selfcheckToken must be under shared/: the boxes cluster's self-check presents it" -}}
{{- end -}}
{{- end -}}
{{- range $name, $key := .Values.externalSecrets.keys -}}
{{- if and (not (and (eq $name "selfcheckToken") (empty $key))) (not (regexMatch "^(server|shared)/[a-z0-9-]+$" (toString $key))) -}}
{{- fail (printf "externalSecrets.keys.%s must be server/<name> or shared/<name>" $name) -}}
{{- end -}}
{{- end -}}
{{- range $name := list "secretKeys" "controllerTokenSecret" "agentRegistrationToken" "adminPassword" "dbRuntimePassword" "keyedIdKey" -}}
{{- if not (hasPrefix "server/" (get $.Values.externalSecrets.keys $name)) -}}
{{- fail (printf "externalSecrets.keys.%s must be under server/: the box cluster can read shared/*" $name) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
