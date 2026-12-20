{{/*
Full name, truncated for K8s name limits.
*/}}
{{- define "switch.fullname" -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels.
*/}}
{{- define "switch.labels" -}}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end }}

{{/*
Selector labels for a named component.
Usage: {{ include "switch.selectorLabels" (dict "Release" .Release "component" "switch-core") }}
*/}}
{{- define "switch.selectorLabels" -}}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end }}

{{/*
Secret name. Defaults to the chart-managed Secret; set secrets.existingSecret to
have every consumer read from a pre-existing Secret instead (e.g. one synced by
the External Secrets Operator / sealed-secrets). When set, the chart renders no
Secret of its own.
*/}}
{{- define "switch.secretName" -}}
{{- if .secretNameOverride -}}
{{- .secretNameOverride -}}
{{- else if .Values.secrets.existingSecret -}}
{{- .Values.secrets.existingSecret -}}
{{- else -}}
{{- include "switch.fullname" . }}-secrets
{{- end -}}
{{- end }}

{{/*
"true" when GATEWAY_ADMIN_PASSWORD must be set: while password login is on
(it is the seeded admin's credential). Empty otherwise: with OIDC-only sign-in
the admin is seeded without a password.
*/}}
{{- define "switch.adminPasswordRequired" -}}
{{- $passwordLogin := or (not .Values.switchCore.oidc.enabled) (include "switch.passwordLoginEnabled" .) }}
{{- if $passwordLogin }}true{{ end }}
{{- end }}

{{/*
"true" when Switch's own password form is on: switchCore.oidc.passwordLoginEnabled
as set, or, unset, off under organizationDirectory.mode workos (WorkOS holds
every password there) and on otherwise. Mirrors switch-core's own default
(config.py).
*/}}
{{- define "switch.passwordLoginEnabled" -}}
{{- $set := .Values.switchCore.oidc.passwordLoginEnabled }}
{{- if kindIs "invalid" $set }}
{{- if ne .Values.switchCore.organizationDirectory.mode "workos" }}true{{ end }}
{{- else if $set }}true{{ end }}
{{- end }}

{{/*
How single sign-on works, once switchCore.oidc.enabled turns it on: "oidc"
(the generic OIDC client) or "workos" (WorkOS AuthKit). The checks mirror the
ones switch-core makes at startup (config.py), so a bad combination fails the
render instead of a pod.
*/}}
{{- define "switch.signInProvider" -}}
{{- $provider := .Values.switchCore.signIn.provider }}
{{- if not (has $provider (list "oidc" "workos")) }}
{{- fail (printf "switchCore.signIn.provider must be oidc or workos. Got %q." $provider) }}
{{- end }}
{{- if and (eq $provider "workos") (not .Values.switchCore.oidc.enabled) }}
{{- fail "switchCore.signIn.provider workos needs switchCore.oidc.enabled, which turns single sign-on on." }}
{{- end }}
{{- if and (ne $provider "workos") .Values.switchCore.signIn.workosClientId }}
{{- fail "switchCore.signIn.workosClientId is for switchCore.signIn.provider workos. For member changes alone, set switchCore.organizationDirectory.workosClientId." }}
{{- end }}
{{- $provider }}
{{- end }}

{{/*
WORKOS_CLIENT_ID: the AuthKit application people sign in through, which
member changes use too. Named in signIn.workosClientId or
organizationDirectory.workosClientId; both may be set only alike.
*/}}
{{- define "switch.workosClientId" -}}
{{- $signIn := .Values.switchCore.signIn.workosClientId }}
{{- $directory := .Values.switchCore.organizationDirectory.workosClientId }}
{{- if and $signIn $directory (ne $signIn $directory) }}
{{- fail "switchCore.signIn.workosClientId and switchCore.organizationDirectory.workosClientId name different AuthKit applications, but sign-in and member changes use one: set it in signIn.workosClientId alone." }}
{{- end }}
{{- $signIn | default $directory }}
{{- end }}

{{/*
"true" when WORKOS_API_KEY must be set: signing in through AuthKit, or
keeping organizations in WorkOS.
*/}}
{{- define "switch.workosApiKeyRequired" -}}
{{- if or (eq (include "switch.signInProvider" .) "workos") (eq .Values.switchCore.organizationDirectory.mode "workos") }}true{{ end }}
{{- end }}

{{/*
The Secret's data block, so the pre-upgrade copy the migration reads is
rendered from this one source and cannot drift from the release's own.
*/}}
{{- define "switch.secretData" -}}
{{- if not .Values.postgresql.existingSecret }}
POSTGRES_PASSWORD: {{ required "secrets.postgresPassword is required (unless postgresql.existingSecret is set)" .Values.secrets.postgresPassword | b64enc | quote }}
{{- end }}
{{- if and (eq .Values.postgresql.mode "managed") .Values.secrets.dbRuntimePassword (not .Values.postgresql.managed.runtimeExistingSecret) }}
DB_RUNTIME_PASSWORD: {{ .Values.secrets.dbRuntimePassword | b64enc | quote }}
{{- end }}
{{- if and .Values.postgresql.owner.username (not .Values.postgresql.owner.existingSecret) }}
DB_OWNER_PASSWORD: {{ required "secrets.dbOwnerPassword is required when postgresql.owner.username is set (unless postgresql.owner.existingSecret is set)" .Values.secrets.dbOwnerPassword | b64enc | quote }}
{{- end }}
AGENT_REGISTRATION_TOKEN: {{ required "secrets.agentRegistrationToken is required" .Values.secrets.agentRegistrationToken | b64enc | quote }}
SECRET_KEYS: {{ required "secrets.secretKeys is required (\"<id>:<secret>\", see values.yaml)" .Values.secrets.secretKeys | b64enc | quote }}
{{- with .Values.secrets.jwtSecretKey }}
JWT_SECRET_KEY: {{ . | b64enc | quote }}
{{- end }}
{{- $controllerSecret := required "secrets.controllerTokenSecret is required (at least 32 characters, see values.yaml)" .Values.secrets.controllerTokenSecret }}
{{- if lt (len $controllerSecret) 32 }}
{{- fail "secrets.controllerTokenSecret must be at least 32 characters; switch-core refuses to start with a shorter one." }}
{{- end }}
CONTROLLER_TOKEN_SECRET: {{ $controllerSecret | b64enc | quote }}
GATEWAY_ADMIN_EMAIL: {{ required "secrets.gatewayAdminEmail is required" .Values.secrets.gatewayAdminEmail | b64enc | quote }}
{{- if include "switch.adminPasswordRequired" . }}
GATEWAY_ADMIN_PASSWORD: {{ required "secrets.gatewayAdminPassword is required while password login is enabled" .Values.secrets.gatewayAdminPassword | b64enc | quote }}
{{- else if .Values.secrets.gatewayAdminPassword }}
GATEWAY_ADMIN_PASSWORD: {{ .Values.secrets.gatewayAdminPassword | b64enc | quote }}
{{- end }}
{{- if and .Values.switchCore.oidc.enabled (eq (include "switch.signInProvider" .) "oidc") }}
GATEWAY_OIDC_CLIENT_SECRET: {{ required "secrets.gatewayOidcClientSecret is required when switchCore.oidc.enabled" .Values.secrets.gatewayOidcClientSecret | b64enc | quote }}
{{- end }}
{{- if include "switch.workosApiKeyRequired" . }}
WORKOS_API_KEY: {{ required "secrets.workosApiKey is required when switchCore.signIn.provider or switchCore.organizationDirectory.mode is workos" .Values.secrets.workosApiKey | b64enc | quote }}
{{- end }}
{{- if and .Values.switchCore.smtp.enabled (or .Values.switchCore.smtp.username .Values.switchCore.smtp.usernameFromSecret) }}
GATEWAY_SMTP_PASSWORD: {{ required "secrets.gatewaySmtpPassword is required when an SMTP username is set" .Values.secrets.gatewaySmtpPassword | b64enc | quote }}
{{- end }}
{{- if and .Values.switchCore.smtp.enabled .Values.switchCore.smtp.usernameFromSecret }}
GATEWAY_SMTP_USERNAME: {{ required "secrets.gatewaySmtpUsername is required when switchCore.smtp.usernameFromSecret is true" .Values.secrets.gatewaySmtpUsername | b64enc | quote }}
{{- end }}
{{- if .Values.secrets.otlpHeaders }}
OTLP_HEADERS: {{ .Values.secrets.otlpHeaders | b64enc | quote }}
{{- end }}
{{- if .Values.switchCore.slackApp.enabled }}
SLACK_APP_CLIENT_SECRET: {{ required "secrets.slackAppClientSecret is required when switchCore.slackApp.enabled" .Values.secrets.slackAppClientSecret | b64enc | quote }}
SLACK_APP_SIGNING_SECRET: {{ required "secrets.slackAppSigningSecret is required when switchCore.slackApp.enabled" .Values.secrets.slackAppSigningSecret | b64enc | quote }}
{{- end }}
{{- if .Values.switchCore.discordApp.enabled }}
DISCORD_APP_CLIENT_SECRET: {{ required "secrets.discordAppClientSecret is required when switchCore.discordApp.enabled" .Values.secrets.discordAppClientSecret | b64enc | quote }}
DISCORD_APP_BOT_TOKEN: {{ required "secrets.discordAppBotToken is required when switchCore.discordApp.enabled" .Values.secrets.discordAppBotToken | b64enc | quote }}
{{- end }}
{{- if .Values.switchCore.teamsApp.enabled }}
{{- if eq .Values.switchCore.teamsApp.credential "secret" }}
TEAMS_APP_CLIENT_SECRET: {{ required "secrets.teamsAppClientSecret is required when switchCore.teamsApp.credential is secret" .Values.secrets.teamsAppClientSecret | b64enc | quote }}
{{- end }}
{{- if eq .Values.switchCore.teamsApp.credential "certificate" }}
TEAMS_APP_CERTIFICATE: {{ required "secrets.teamsAppCertificate is required when switchCore.teamsApp.credential is certificate" .Values.secrets.teamsAppCertificate | b64enc | quote }}
TEAMS_APP_CERTIFICATE_PRIVATE_KEY: {{ required "secrets.teamsAppCertificatePrivateKey is required when switchCore.teamsApp.credential is certificate" .Values.secrets.teamsAppCertificatePrivateKey | b64enc | quote }}
{{- end }}
TEAMS_APP_NOTIFICATION_CERTIFICATE: {{ required "secrets.teamsAppNotificationCertificate is required when switchCore.teamsApp.enabled" .Values.secrets.teamsAppNotificationCertificate | b64enc | quote }}
TEAMS_APP_NOTIFICATION_PRIVATE_KEY: {{ required "secrets.teamsAppNotificationPrivateKey is required when switchCore.teamsApp.enabled" .Values.secrets.teamsAppNotificationPrivateKey | b64enc | quote }}
{{- if .Values.secrets.teamsAppNotificationPreviousPrivateKey }}
TEAMS_APP_NOTIFICATION_PREVIOUS_PRIVATE_KEY: {{ .Values.secrets.teamsAppNotificationPreviousPrivateKey | b64enc | quote }}
{{- end }}
{{- end }}
{{- if .Values.switchCore.telegramApp.enabled }}
TELEGRAM_APP_BOT_TOKEN: {{ required "secrets.telegramAppBotToken is required when switchCore.telegramApp.enabled" .Values.secrets.telegramAppBotToken | b64enc | quote }}
TELEGRAM_APP_WEBHOOK_SECRET: {{ required "secrets.telegramAppWebhookSecret is required when switchCore.telegramApp.enabled" .Values.secrets.telegramAppWebhookSecret | b64enc | quote }}
{{- end }}
{{- end }}

{{/*
PostgreSQL connection details.

  mode: managed  -> the chart's in-cluster StatefulSet.
  mode: existing -> an operator-supplied external database (RDS / Cloud SQL /
                    Azure / self-run), configured under postgresql.external.

Every consumer (switch-core, the wait-for init containers) resolves
the host/port/user/database and the password secret through these helpers so the
two modes stay in lockstep.
*/}}
{{- define "switch.postgresHost" -}}
{{- if eq .Values.postgresql.mode "existing" -}}
{{- required "postgresql.external.host is required when postgresql.mode=existing" .Values.postgresql.external.host -}}
{{- else -}}
{{- include "switch.fullname" . }}-postgresql
{{- end -}}
{{- end }}

{{- define "switch.postgresPort" -}}
{{- if eq .Values.postgresql.mode "existing" -}}
{{- .Values.postgresql.external.port | default 5432 -}}
{{- else -}}
5432
{{- end -}}
{{- end }}

{{/*
The bootstrapped Postgres superuser: "postgres" in managed mode (the account
POSTGRES_USER creates on the StatefulSet below), or postgresql.external.username
in existing mode. The identity the managed StatefulSet, its initdb scripts and
the create-runtime-role Job bootstrap and administer with. Distinct from
switch.postgresUser below, which is DB_USER: the restricted role the RLS
policies apply to.

In managed mode those two are genuinely different accounts. In existing mode
they are the same value, because the chart does not manage that database and
has only the one username to go on.
*/}}
{{- define "switch.postgresSuperUser" -}}
{{- if eq .Values.postgresql.mode "existing" -}}
{{- .Values.postgresql.external.username | default "postgres" -}}
{{- else -}}
postgres
{{- end -}}
{{- end }}

{{/*
DB_USER: the runtime role every request is actually served over, and the one
the row-level-security policies apply to.

  mode: existing -> postgresql.external.username, unchanged from what this
                    chart has always sent. The chart does not manage that
                    database, so it cannot create a role in it — DB_USER keeps
                    pointing at whatever account you configure until you
                    create a restricted one yourself and repoint this at it.
  mode: managed  -> postgresql.managed.runtimeUsername, a role this chart
                    creates itself (fresh installs: templates/postgresql/
                    configmap-init.yaml; upgrades of a deployment that
                    predates it: the create-runtime-role pre-upgrade hook Job).
                    Managed mode is the one mode where the chart owns the
                    Postgres it points at, so it is the only mode where it
                    *can* create the role — leaving this at the superuser by
                    default there would make the chart's own default install
                    the one deployment shape with no tenant isolation in it,
                    which is the opposite of what this change is for.
*/}}
{{- define "switch.postgresUser" -}}
{{- if eq .Values.postgresql.mode "existing" -}}
{{- .Values.postgresql.external.username | default "postgres" -}}
{{- else -}}
{{- .Values.postgresql.managed.runtimeUsername -}}
{{- end -}}
{{- end }}

{{- define "switch.postgresDatabase" -}}
{{- if eq .Values.postgresql.mode "existing" -}}
{{- .Values.postgresql.external.database | default "switch" -}}
{{- else -}}
{{- .Values.postgresql.database -}}
{{- end -}}
{{- end }}

{{/*
Name/key of the Secret holding the Postgres password. Defaults to the
chart-managed Secret; set postgresql.existingSecret to source it from an
external secret (e.g. one synced by external-secrets / sealed-secrets).
*/}}
{{- define "switch.postgresSecretName" -}}
{{- if .Values.postgresql.existingSecret -}}
{{- .Values.postgresql.existingSecret -}}
{{- else -}}
{{- include "switch.secretName" . -}}
{{- end -}}
{{- end }}

{{- define "switch.postgresSecretKey" -}}
{{- .Values.postgresql.existingSecretKey | default "POSTGRES_PASSWORD" -}}
{{- end }}

{{/*
Where DB_USER's password comes from. In mode: managed the runtime role has a
password of its own when secrets.dbRuntimePassword or
postgresql.managed.runtimeExistingSecret is set, and shares the superuser's
otherwise. In mode: existing DB_USER's password is POSTGRES_PASSWORD, as
before.
*/}}
{{- define "switch.runtimePasswordSeparate" -}}
{{- if and .Values.secrets.existingSecret .Values.secrets.dbRuntimePassword -}}
{{- fail "secrets.dbRuntimePassword cannot be used with secrets.existingSecret: the chart renders no Secret to put it in. Store the password in a Secret and name it in postgresql.managed.runtimeExistingSecret (it may be the same Secret as secrets.existingSecret)." -}}
{{- end -}}
{{- if and (eq .Values.postgresql.mode "managed") (or .Values.postgresql.managed.runtimeExistingSecret .Values.secrets.dbRuntimePassword) -}}
true
{{- end -}}
{{- end }}

{{- define "switch.runtimeSecretName" -}}
{{- if not (include "switch.runtimePasswordSeparate" .) -}}
{{- include "switch.postgresSecretName" . -}}
{{- else if .Values.postgresql.managed.runtimeExistingSecret -}}
{{- .Values.postgresql.managed.runtimeExistingSecret -}}
{{- else -}}
{{- include "switch.secretName" . -}}
{{- end -}}
{{- end }}

{{- define "switch.runtimeSecretKey" -}}
{{- if not (include "switch.runtimePasswordSeparate" .) -}}
{{- include "switch.postgresSecretKey" . -}}
{{- else if .Values.postgresql.managed.runtimeExistingSecret -}}
{{- .Values.postgresql.managed.runtimeExistingSecretKey | default "DB_RUNTIME_PASSWORD" -}}
{{- else -}}
DB_RUNTIME_PASSWORD
{{- end -}}
{{- end }}

{{/*
DB_OWNER_USER: the schema owner switch-core migrates and grants as.

  owner.username set       -> exactly that value, in either postgresql mode.
  owner.username unset,
    mode: managed           -> "postgres", the bootstrapped superuser: it
                                already exists, already owns the schema, and
                                its password is already tracked as
                                secrets.postgresPassword, so a managed install
                                needs no separate owner credential configured
                                at all.
  owner.username unset,
    mode: existing          -> empty. The chart has no external database
                                superuser to default to, so an unconfigured
                                owner there really does mean "no owner
                                configured" — see the values.yaml comment on
                                postgresql.owner for what that implies at boot.
*/}}
{{- define "switch.postgresOwnerUser" -}}
{{- if .Values.postgresql.owner.username -}}
{{- .Values.postgresql.owner.username -}}
{{- else if eq .Values.postgresql.mode "managed" -}}
postgres
{{- end -}}
{{- end }}

{{/*
Name/key of the Secret holding the schema owner's password, mirroring
switch.postgresSecretName/Key above for the runtime role.

Only consulted when postgresql.owner.username is explicitly set — that is the
only case with a DB_OWNER_PASSWORD key of its own (see switch.secretData). The
managed default owner (switch.postgresOwnerUser resolving to "postgres" with
no owner.username set) has no such key: it is the bootstrapped superuser, so
its password is whatever switch.postgresSecretName/Key already resolve to, and
callers must fall back to those directly rather than through this helper.
*/}}
{{- define "switch.postgresOwnerSecretName" -}}
{{- if .Values.postgresql.owner.existingSecret -}}
{{- .Values.postgresql.owner.existingSecret -}}
{{- else -}}
{{- include "switch.secretName" . -}}
{{- end -}}
{{- end }}

{{- define "switch.postgresOwnerSecretKey" -}}
{{- .Values.postgresql.owner.existingSecretKey | default "DB_OWNER_PASSWORD" -}}
{{- end }}

{{/*
Other service hostnames (used in env vars and init containers).
*/}}

{{- define "switch.switchCoreHost" -}}
{{- include "switch.fullname" . }}-switch-core
{{- end }}

{{- define "switch.gatewayHost" -}}
{{- include "switch.fullname" . }}-gateway
{{- end }}

{{- define "switch.decisionHost" -}}
{{- include "switch.fullname" . }}-decision
{{- end }}

{{/*
DECISION_ENDPOINT_URL for switch-core: the chart's own decision service when
decision.enabled, else switchCore.decision.endpointUrl (empty: none, and
auto-route is unavailable until a workspace admin sets a backend up).
*/}}
{{- define "switch.decisionEndpointUrl" -}}
{{- if .Values.decision.enabled -}}
{{- if .Values.switchCore.decision.endpointUrl -}}
{{- fail (printf "decision.enabled runs the decision service in this release and points switch-core at it, but switchCore.decision.endpointUrl is also set (%q). Clear one of them." .Values.switchCore.decision.endpointUrl) -}}
{{- end -}}
{{- printf "http://%s:%v" (include "switch.decisionHost" .) .Values.decision.port -}}
{{- else -}}
{{- .Values.switchCore.decision.endpointUrl -}}
{{- end -}}
{{- end }}

{{/*
The Secret holding the decision service's bearer token:
decision.token.existingSecret, or the one the chart generates.
*/}}
{{- define "switch.decisionTokenSecret" -}}
{{- .Values.decision.token.existingSecret | default (printf "%s-decision-token" (include "switch.fullname" .)) -}}
{{- end }}

{{/*
An env entry `name` read from the decision token Secret.
Usage: {{ include "switch.decisionTokenEnv" (dict "root" . "name" "DECISION_API_KEY") }}
*/}}
{{- define "switch.decisionTokenEnv" -}}
- name: {{ .name }}
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.decisionTokenSecret" .root }}
      key: {{ .root.Values.decision.token.existingSecretKey }}
{{- end }}

{{/*
Decision pod selector labels, shared by its Deployment, Service and
NetworkPolicy.
*/}}
{{- define "switch.decisionSelectorLabels" -}}
{{- include "switch.selectorLabels" (dict "Release" .Release "component" "decision") }}
{{- end }}

{{/*
The origin (scheme://host[:port]) of an absolute http(s) URL, refusing
anything else, so what is written into nginx's config or a header is only ever
an origin. With `origin` true the value itself must be an origin (a trailing
`/` aside); otherwise its path is dropped.
Usage: {{ include "switch.origin" (dict "name" "playground.publicUrl" "url" $url "origin" true) }}
*/}}
{{- define "switch.origin" -}}
{{- $u := urlParse .url -}}
{{- if not (and (has $u.scheme (list "http" "https")) (regexMatch "^[A-Za-z0-9.-]+(:[0-9]+)?$" $u.host)) -}}
{{- fail (printf "%s must be an absolute http(s) URL, such as https://host.example.com. Got %q." .name .url) -}}
{{- end -}}
{{- if and .origin (or (not (has $u.path (list "" "/"))) $u.query $u.fragment $u.userinfo) -}}
{{- fail (printf "%s must be an origin, scheme and host with no path, such as https://host.example.com. Got %q." .name .url) -}}
{{- end -}}
{{- printf "%s://%s" $u.scheme $u.host -}}
{{- end }}

{{/*
The design playground's public origin: playground.publicUrl, else the
dashboard's, by the dashboard's own rule: switchCore.gatewayPublicUrl when
switch-core serves the dashboard (and so the playground) and
switchCore.frontendBaseUrl is empty; else switchCore.frontendBaseUrl (the
gateway image serving both answers there); else switchCore.gatewayPublicUrl,
else https://<ingress.host>. Standalone (playground.standalone.enabled),
playground.publicUrl else https://<playground.standalone.ingress.host>.
Empty when none is set.
*/}}
{{- define "switch.playgroundOrigin" -}}
{{- $core := .Values.switchCore -}}
{{- if .Values.playground.publicUrl -}}
{{- include "switch.origin" (dict "name" "playground.publicUrl" "url" .Values.playground.publicUrl "origin" true) -}}
{{- else if .Values.playground.standalone.enabled -}}
{{- if .Values.playground.standalone.ingress.host -}}
{{- printf "https://%s" .Values.playground.standalone.ingress.host -}}
{{- end -}}
{{- else if and $core.serveDashboard (not $core.frontendBaseUrl) $core.gatewayPublicUrl -}}
{{- include "switch.origin" (dict "name" "switchCore.gatewayPublicUrl" "url" $core.gatewayPublicUrl) -}}
{{- else if $core.frontendBaseUrl -}}
{{- include "switch.origin" (dict "name" "switchCore.frontendBaseUrl" "url" $core.frontendBaseUrl) -}}
{{- else if $core.gatewayPublicUrl -}}
{{- include "switch.origin" (dict "name" "switchCore.gatewayPublicUrl" "url" $core.gatewayPublicUrl) -}}
{{- else if .Values.ingress.host -}}
{{- printf "https://%s" .Values.ingress.host -}}
{{- end -}}
{{- end }}

{{/*
The one origin the playground may frame (its CSP frame-src): the design
store's. playground.designStoreUrl, else the store's public origin.
*/}}
{{- define "switch.playgroundFrameSrc" -}}
{{- if .Values.playground.designStoreUrl -}}
{{- include "switch.origin" (dict "name" "playground.designStoreUrl" "url" .Values.playground.designStoreUrl "origin" true) -}}
{{- else -}}
{{- $store := include "switch.designStorePublicUrl" . -}}
{{- if not $store -}}
{{- fail "playground.enabled needs the design store's public origin, the one the playground frames: set playground.designStoreUrl, designStore.publicUrl or designStore.ingress.host." -}}
{{- end -}}
{{- $store -}}
{{- end -}}
{{- end }}

{{/*
Refuse a playground nothing serves.
*/}}
{{- define "switch.validatePlayground" -}}
{{- if and .Values.playground.enabled (not .Values.gateway.enabled) (not .Values.playground.standalone.enabled) -}}
{{- fail "playground.enabled needs gateway.enabled: the playground is served by the gateway's nginx (or set playground.standalone.enabled to serve it on its own address)." -}}
{{- end -}}
{{- end }}

{{/*
Whether the playground is served on its own address (playground.standalone),
not the dashboard's.
*/}}
{{- define "switch.playgroundStandalone" -}}
{{- if and .Values.playground.enabled .Values.playground.standalone.enabled -}}true{{- end -}}
{{- end }}

{{- define "switch.playgroundHost" -}}
{{- include "switch.fullname" . }}-playground
{{- end }}

{{- define "switch.playgroundSelectorLabels" -}}
{{- include "switch.selectorLabels" (dict "Release" .Release "component" "playground") }}
{{- end }}

{{- define "switch.designStoreHost" -}}
{{- include "switch.fullname" . }}-design-store
{{- end }}

{{/*
Design store pod selector labels, shared by its Deployment, Service and
NetworkPolicy, and by switch-core's NetworkPolicy, which admits it.
*/}}
{{- define "switch.designStoreSelectorLabels" -}}
{{- include "switch.selectorLabels" (dict "Release" .Release "component" "design-store") }}
{{- end }}

{{/*
The design store's public origin: designStore.publicUrl, else
https://<designStore.ingress.host>. Empty when neither is set.
*/}}
{{- define "switch.designStorePublicUrl" -}}
{{- $store := .Values.designStore -}}
{{- if $store.publicUrl -}}
{{- include "switch.origin" (dict "name" "designStore.publicUrl" "url" $store.publicUrl "origin" true) -}}
{{- else if $store.ingress.host -}}
{{- printf "https://%s" $store.ingress.host -}}
{{- end -}}
{{- end }}

{{/*
The Secret holding the design store's plug-in secret, and its key:
designStore.pluginSecret.existingSecret, or the one the chart generates. The
store reads it as DESIGN_STORE_PLUGIN_SECRET, and switch-core the same entry as
the secret of the playground plug-in's declaration (switch.pluginDeclarations).
*/}}
{{- define "switch.designStorePluginSecretName" -}}
{{- .Values.designStore.pluginSecret.existingSecret | default (printf "%s-design-store-plugin" (include "switch.fullname" .)) -}}
{{- end }}

{{- define "switch.designStorePluginSecretKey" -}}
{{- .Values.designStore.pluginSecret.existingSecretKey -}}
{{- end }}

{{/*
The env var switch-core reads the design store's shared secret from, named by
the playground plug-in's entry in SWITCH_PLUGINS.
*/}}
{{- define "switch.designStorePluginSecretEnv" -}}
SWITCH_PLUGIN_SECRET_PLAYGROUND
{{- end }}

{{/*
How the store is known to Switch: designStore.pluginSlug, the slug of the
playground plug-in declared in switch-core's SWITCH_PLUGINS so every workspace
has it, or designStore.pluginId for a plug-in installed by hand. Exactly one.
Prints the slug, or nothing.
*/}}
{{- define "switch.designStorePluginSlug" -}}
{{- $store := .Values.designStore -}}
{{- if and $store.pluginSlug $store.pluginId -}}
{{- fail "designStore.pluginSlug and designStore.pluginId are both set. With the slug (the default) switch-core declares the playground plug-in itself; pluginId is for a plug-in installed by hand. Clear one." -}}
{{- end -}}
{{- if not (or $store.pluginSlug $store.pluginId) -}}
{{- fail "designStore.enabled needs designStore.pluginSlug (default playground), or designStore.pluginId for a plug-in installed by hand." -}}
{{- end -}}
{{- with $store.pluginSlug -}}
{{- if not (regexMatch "^[a-z][a-z0-9-]{0,39}$" .) -}}
{{- fail (printf "designStore.pluginSlug must be a lowercase letter, then up to 39 lowercase letters, digits or hyphens. Got %q." .) -}}
{{- end -}}
{{- . -}}
{{- end -}}
{{- end }}

{{/*
SWITCH_PLUGINS for switch-core: the design playground's plug-in, declared by
its slug (designStore.pluginSlug) so switch-core keeps it in every workspace
with the secret the store holds. It is playground/plugin.json, copied to
files/playground/ with the designer's instructions beside it, as a chart
cannot read files outside itself (check_chart_playground_plugin.py holds the
copies equal): its store at the store's public origin, the designer's
instructions written in, and the slug its actions' items name set to the
declared one. With playground.enabled its screens are at the playground's
public origin plus /playground/ and settings.designerAgent is
playground.designerAgent. Empty with designStore off or registered by hand.
*/}}
{{- define "switch.pluginDeclarations" -}}
{{- if .Values.designStore.enabled -}}
{{- with include "switch.designStorePluginSlug" . -}}
{{- $slug := . -}}
{{- $url := include "switch.designStorePublicUrl" $ -}}
{{- if not $url -}}
{{- fail "designStore.enabled declares the playground's plug-in to switch-core with its store at its public origin: set designStore.publicUrl or designStore.ingress.host." -}}
{{- end -}}
{{- $plugin := $.Files.Get "files/playground/plugin.json" | fromJson -}}
{{- $own := $plugin.slug -}}
{{- $_ := set $plugin "slug" $slug -}}
{{- $_ := set $plugin.items "baseUrl" $url -}}
{{- range $plugin.rooms.actions -}}
{{- range $resource := .template.resources -}}
{{- range $resource.items | default list -}}
{{- if eq .plugin $own -}}
{{- $_ := set . "plugin" $slug -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $agents := list -}}
{{- range $plugin.agents -}}
{{- $agent := omit . "instructionsFile" -}}
{{- with .instructionsFile -}}
{{- $_ := set $agent "instructions" ($.Files.Get (printf "files/playground/%s" .)) -}}
{{- end -}}
{{- $agents = append $agents $agent -}}
{{- end -}}
{{- $_ := set $plugin "agents" $agents -}}
{{- if $.Values.playground.enabled -}}
{{- $origin := include "switch.playgroundOrigin" $ -}}
{{- if not $origin -}}
{{- fail "playground.enabled needs the playground's public origin, where single sign-on lands back: set playground.publicUrl, switchCore.frontendBaseUrl or switchCore.gatewayPublicUrl." -}}
{{- end -}}
{{- if not $.Values.playground.designerAgent -}}
{{- fail "playground.enabled needs playground.designerAgent: the unique name of the agent a new design gets as its designer." -}}
{{- end -}}
{{- $_ := set $plugin "screens" (dict "urls" (list (printf "%s/playground/" $origin))) -}}
{{- $_ := set $plugin "settings" (merge (dict "designerAgent" $.Values.playground.designerAgent) ($plugin.settings | default dict)) -}}
{{- else -}}
{{- $_ := unset $plugin "screens" -}}
{{- end -}}
{{- $_ := set $plugin "secretEnv" (include "switch.designStorePluginSecretEnv" $) -}}
{{- list $plugin | toJson -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/*
The env var switch-core reads a plug-in's shared secret from, for an entry of
plugins.declared: SWITCH_PLUGIN_SECRET_<SLUG>, the slug upper-cased with
hyphens as underscores. Pass the slug.
*/}}
{{- define "switch.pluginSecretEnv" -}}
{{- printf "SWITCH_PLUGIN_SECRET_%s" (. | upper | replace "-" "_") -}}
{{- end }}

{{/*
plugins.declared, checked and as switch-core's SWITCH_PLUGINS takes them: each
entry's manifest with secretEnv set where it has items. A JSON list, empty
when none.
*/}}
{{- define "switch.declaredPlugins" -}}
{{- $out := list -}}
{{- range $index, $entry := .Values.plugins.declared -}}
{{- $where := printf "plugins.declared[%d]" $index -}}
{{- if not (kindIs "map" $entry.manifest) -}}
{{- fail (printf "%s needs manifest: the plug-in's whole manifest (slug, name and its parts)." $where) -}}
{{- end -}}
{{- $manifest := deepCopy $entry.manifest -}}
{{- if not (regexMatch "^[a-z][a-z0-9-]{0,39}$" (toString $manifest.slug)) -}}
{{- fail (printf "%s.manifest.slug must be a lowercase letter, then up to 39 lowercase letters, digits or hyphens. Got %q." $where (toString $manifest.slug)) -}}
{{- end -}}
{{- if hasKey $manifest "secretEnv" -}}
{{- fail (printf "%s.manifest sets secretEnv: leave it out and name the Secret in secret (name, key); the chart sets it." $where) -}}
{{- end -}}
{{- $secret := $entry.secret | default dict -}}
{{- if $manifest.items -}}
{{- if not (and $secret.name $secret.key) -}}
{{- fail (printf "%s keeps items, so it shares a secret with Switch: set secret.name and secret.key, the existing Secret and its entry holding it." $where) -}}
{{- end -}}
{{- $_ := set $manifest "secretEnv" (include "switch.pluginSecretEnv" $manifest.slug) -}}
{{- else if or $secret.name $secret.key -}}
{{- fail (printf "%s keeps no items, so it shares no secret: leave out secret." $where) -}}
{{- end -}}
{{- $out = append $out $manifest -}}
{{- end -}}
{{- $out | toJson -}}
{{- end }}

{{/*
SWITCH_PLUGINS for switch-core: the playground's (switch.pluginDeclarations)
and plugins.declared, with no slug twice. Empty when there are none.
*/}}
{{- define "switch.allPluginDeclarations" -}}
{{- $all := include "switch.declaredPlugins" . | fromJsonArray -}}
{{- with include "switch.pluginDeclarations" . -}}
{{- $all = concat (fromJsonArray .) $all -}}
{{- end -}}
{{- $slugs := dict -}}
{{- range $all -}}
{{- if hasKey $slugs .slug -}}
{{- fail (printf "Plug-in %q is declared twice (plugins.declared, or the playground's designStore.pluginSlug): give each its own slug." .slug) -}}
{{- end -}}
{{- $_ := set $slugs .slug true -}}
{{- end -}}
{{- if $all -}}
{{- $all | toJson -}}
{{- end -}}
{{- end }}

{{/*
DESIGN_STORE_FRAME_ANCESTORS: designStore.frameAncestors, else the
playground's origin, comma-separated.
*/}}
{{- define "switch.designStoreFrameAncestors" -}}
{{- $origins := list -}}
{{- range .Values.designStore.frameAncestors -}}
{{- $origins = append $origins (include "switch.origin" (dict "name" "designStore.frameAncestors" "url" . "origin" true)) -}}
{{- end -}}
{{- if not $origins -}}
{{- with include "switch.playgroundOrigin" . -}}
{{- $origins = list . -}}
{{- end -}}
{{- end -}}
{{- if not $origins -}}
{{- fail "designStore.enabled needs the origin allowed to frame its pages, the playground's: set designStore.frameAncestors, playground.publicUrl, switchCore.frontendBaseUrl or switchCore.gatewayPublicUrl." -}}
{{- end -}}
{{- join "," $origins -}}
{{- end }}

{{/*
nginx's client_max_body_size / ingress-nginx's proxy-body-size for the design
store: its upload limit (designStore.maxUploadBytes, empty for the store's
default of 50 MiB) rounded up to MiB, + 1 MiB.
*/}}
{{- define "switch.designStoreProxyBodySize" -}}
{{- $raw := .Values.designStore.maxUploadBytes | default 52428800 -}}
{{- $bytes := int64 (include "switch.skillLimitInt" (dict "name" "designStore.maxUploadBytes" "value" $raw "min" 1)) -}}
{{- printf "%dm" (add (div (add $bytes 1048575) 1048576) 1) -}}
{{- end }}

{{/*
Public origin of the Teams bridge listener: the value the bridge's
public_base_url must be set to.

Always https, whatever `tls.enabled` says. That flag governs whether *this*
Ingress carries a certificate, not what Microsoft dials — and Graph refuses a
plaintext URL, so http is never the answer. Deriving the scheme from the flag
printed `http://<host>` as the value to use whenever TLS terminated upstream,
which is the documented ALB pattern.

Empty only when the host is genuinely unknown to the chart: a host-less rule
behind a CDN that owns the public name. The caller must then ask the operator
rather than print a guess.
*/}}
{{- define "switch.teamsPublicOrigin" -}}
{{- $teams := .Values.switchCore.teamsBridge -}}
{{- if and (eq $teams.ingress.mode "dedicated") $teams.ingress.host -}}
{{- printf "https://%s" $teams.ingress.host -}}
{{- else if and (eq $teams.ingress.mode "shared") .Values.ingress.host -}}
{{- printf "https://%s" .Values.ingress.host -}}
{{- end -}}
{{- end }}

{{/*
Reject Teams bridge configurations that would deploy a listener nothing can
reach. Publishing the port without routing it produces a bridge that creates
channels and posts fine while silently receiving nothing, which is the exact
failure this block exists to prevent — so these are render-time errors rather
than something you discover hours later at Graph subscription time.
*/}}
{{- define "switch.validateTeamsBridge" -}}
{{- $teams := .Values.switchCore.teamsBridge -}}
{{- $mode := $teams.ingress.mode -}}
{{- $modes := list "dedicated" "shared" "external" -}}
{{- if not $teams.enabled -}}
{{- if $mode -}}
{{- fail (printf "switchCore.teamsBridge.ingress.mode is %q but switchCore.teamsBridge.enabled is false: nothing publishes port %v for it to route to. Set enabled=true, or clear the mode." $mode $teams.port) -}}
{{- end -}}
{{- else -}}
{{- if not $mode -}}
{{- fail "switchCore.teamsBridge.enabled is true but switchCore.teamsBridge.ingress.mode is unset. Microsoft calls the Teams listener from the public internet, so publishing the port is only half the job — choose how the two callback paths are routed: \"dedicated\" (the chart renders an Ingress for them on their own host), \"shared\" (add them to the chart's managed Ingress), or \"external\" (you route them yourself; see samples/ingress.example.yaml)." -}}
{{- end -}}
{{- if not (has $mode $modes) -}}
{{- fail (printf "switchCore.teamsBridge.ingress.mode must be one of dedicated, shared or external — got %q." $mode) -}}
{{- end -}}
{{- if and (eq $mode "shared") (ne .Values.ingress.mode "managed") -}}
{{- fail (printf "switchCore.teamsBridge.ingress.mode is \"shared\" but ingress.mode is %q: there is no chart-managed Ingress to add the Teams paths to. Set ingress.mode=managed, or use teamsBridge.ingress.mode=dedicated to give Teams its own Ingress, or \"external\" to route it yourself." .Values.ingress.mode) -}}
{{- end -}}
{{- if and (eq $mode "shared") (not .Values.ingress.host) -}}
{{- fail "switchCore.teamsBridge.ingress.mode is \"shared\" but ingress.host is empty. Microsoft resolves the notification URL from public DNS, so the Ingress needs a real hostname rather than a catch-all rule." -}}
{{- end -}}
{{- if and (ne $mode "external") (not .Values.ingress.teamsPaths) -}}
{{- fail "ingress.teamsPaths is empty, so the Teams Ingress would render a rule with no paths — which Helm accepts and the Kubernetes API rejects at apply time. Restore the two callback paths, or set switchCore.teamsBridge.ingress.mode=external if you route them yourself." -}}
{{- end -}}
{{- if and (eq $mode "dedicated") (not $teams.ingress.host) $teams.ingress.tls.enabled -}}
{{- fail "switchCore.teamsBridge.ingress.mode is \"dedicated\" with TLS enabled but switchCore.teamsBridge.ingress.host is empty: a host-less rule cannot carry a TLS certificate. Either set the host, or set tls.enabled=false if something upstream terminates TLS and owns the public name (a CDN or reverse proxy — then public_base_url is that name, not this Ingress's)." -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/*
preStop drain for a pod that rolls with a surge (a new pod is Ready before the
old one stops): hold the old pod for a few seconds after it is marked
terminating, so endpoint and load-balancer deregistration land before the
process gets SIGTERM. Not for a Recreate Deployment, where nothing else is
serving and the wait only lengthens the outage. Not for switch-core either:
with more than one replica it drains itself after SIGTERM, first handing the
work it owns to the other pods and then serving on for a few seconds out of
readiness, and a sleep here would only hold that hand-over back. The native
`sleep` action needs no shell (the images are distroless) but needs Kubernetes
1.30+, so nothing renders on an older cluster.
Usage: {{- include "switch.preStopDrain" . | nindent 10 }}
*/}}
{{- define "switch.preStopDrain" -}}
{{- if and .Values.global.preStopSleepSeconds (semverCompare ">=1.30-0" .Capabilities.KubeVersion.Version) -}}
lifecycle:
  preStop:
    sleep:
      seconds: {{ .Values.global.preStopSleepSeconds }}
{{- end }}
{{- end }}

{{/*
Prepend the global image registry if set, unless the reference already names
a registry: a first path component with a "." or ":" in it, or "localhost",
which is how a container runtime tells a registry host from a repository
namespace. So `ghcr.io/acme/switch-core:1.0` is used as written whatever
global.imageRegistry says.
Usage: {{ include "switch.image" (dict "global" .Values.global "image" .Values.switchCore.image) }}
*/}}
{{- define "switch.image" -}}
{{- $parts := splitList "/" .image -}}
{{- $host := first $parts -}}
{{- $hasRegistry := and (gt (len $parts) 1) (or (contains "." $host) (contains ":" $host) (eq $host "localhost")) -}}
{{- if and .global.imageRegistry (not $hasRegistry) -}}
{{- printf "%s/%s" .global.imageRegistry .image }}
{{- else -}}
{{- .image }}
{{- end -}}
{{- end }}

{{/*
Pull policy for a first-party image. An explicit policy wins. Otherwise a
digest-pinned reference cannot change, so IfNotPresent; anything else may be a
mutable tag, so Always, or nodes would keep running a stale cached image.
Usage: {{ include "switch.imagePullPolicy" (dict "policy" .Values.switchCore.imagePullPolicy "image" .Values.switchCore.image) }}
*/}}
{{- define "switch.imagePullPolicy" -}}
{{- if .policy -}}
{{- .policy -}}
{{- else if contains "@sha256:" .image -}}
IfNotPresent
{{- else -}}
Always
{{- end -}}
{{- end }}

{{/*
imagePullSecrets block from .Values.global.imagePullSecrets (a list of Secret
names) — for pulling images from a private registry. Renders nothing when the
list is empty. Guard the include so the empty case leaves no stray line:
  {{- if .Values.global.imagePullSecrets }}
  {{- include "switch.imagePullSecrets" . | nindent 6 }}
  {{- end }}
*/}}
{{- define "switch.imagePullSecrets" -}}
imagePullSecrets:
{{- range .Values.global.imagePullSecrets }}
  - name: {{ . }}
{{- end }}
{{- end }}

{{/*
Name of the ConfigMap holding the database CA bundle — the user's own, or the
chart-managed one rendered from postgresql.caBundle.contents. Empty when no
bundle is configured, which is what every caller tests to decide whether to
mount anything.
*/}}
{{- define "switch.dbCaBundleConfigMap" -}}
{{- if .dbCaConfigMapOverride -}}
{{- .dbCaConfigMapOverride -}}
{{- else if .Values.postgresql.caBundle.existingConfigMap -}}
{{- .Values.postgresql.caBundle.existingConfigMap -}}
{{- else if .Values.postgresql.caBundle.contents -}}
{{- include "switch.fullname" . }}-db-ca
{{- end -}}
{{- end }}

{{/*
The CA ConfigMap's data block, shared with the pre-upgrade copy for the same
reason as the Secret's.
*/}}
{{- define "switch.dbCaBundleData" -}}
{{ .Values.postgresql.caBundle.key }}: |
{{ .Values.postgresql.caBundle.contents | indent 2 }}
{{- end }}

{{/*
Path the CA bundle is mounted at inside every container that connects to the
database.
*/}}
{{- define "switch.dbCaBundlePath" -}}
{{- printf "%s/%s" (trimSuffix "/" .Values.postgresql.caBundle.mountPath) .Values.postgresql.caBundle.key -}}
{{- end }}

{{- define "switch.dbCaBundleVolume" -}}
- name: db-ca-bundle
  configMap:
    name: {{ include "switch.dbCaBundleConfigMap" . }}
    items:
      - key: {{ .Values.postgresql.caBundle.key }}
        path: {{ .Values.postgresql.caBundle.key }}
{{- end }}

{{- define "switch.dbCaBundleVolumeMount" -}}
- name: db-ca-bundle
  mountPath: {{ .Values.postgresql.caBundle.mountPath }}
  readOnly: true
{{- end }}

{{/*
Refuse a TLS configuration that cannot work, at template time rather than on
the first connection of a rolled-out pod.
*/}}
{{- define "switch.validateDbTls" -}}
{{- $ca := .Values.postgresql.caBundle -}}
{{- if and $ca.contents $ca.existingConfigMap -}}
{{- fail "postgresql.caBundle: set contents or existingConfigMap, not both." -}}
{{- end -}}
{{- $bundle := include "switch.dbCaBundleConfigMap" . -}}
{{- $verifying := has .Values.postgresql.sslMode (list "verify-ca" "verify-full") -}}
{{- if and $verifying (not $bundle) -}}
{{- fail (printf "postgresql.sslMode=%s checks the server certificate against a CA bundle, but postgresql.caBundle is empty. Supply the provider's root CA (for RDS, https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem) or use sslMode=require." .Values.postgresql.sslMode) -}}
{{- end -}}
{{- if and $bundle (not $verifying) -}}
{{- fail (printf "postgresql.caBundle is set but postgresql.sslMode=%s never checks the server certificate, so the bundle would have no effect. Use verify-ca or verify-full." .Values.postgresql.sslMode) -}}
{{- end -}}
{{- end }}

{{/*
Reject a log format switch-core would refuse at startup, so a typo is a render
error rather than a crash loop.
*/}}
{{- define "switch.validateLogging" -}}
{{- if not (has .Values.switchCore.logging.format (list "text" "json")) -}}
{{- fail (printf "switchCore.logging.format must be text or json, not %q." .Values.switchCore.logging.format) -}}
{{- end -}}
{{- end }}

{{/*
Refuse to render an observability config that would report nothing.

The collector drops payloads that do not identify the deployment, silently and
with a 200, so a chart that shipped without an id would produce a pod that
looks configured and appears on no dashboard. switch-core refuses to start in
that state too; failing here means the operator finds out at `helm upgrade`
rather than from a CrashLoopBackOff.
*/}}
{{- define "switch.validateObservability" -}}
{{- with .Values.switchCore.observability }}
{{- if and .otlpEndpoint (not .deploymentId) -}}
{{- fail "switchCore.observability.deploymentId must be set when otlpEndpoint is: the collector drops payloads it cannot attribute to a deployment, so this server would report nothing while looking correctly configured. Use a UUID, and keep it stable across upgrades." -}}
{{- end -}}
{{- if and .deploymentId (not .otlpEndpoint) -}}
{{- fail "switchCore.observability.deploymentId is set but otlpEndpoint is not, so nothing is reported anywhere. Set the endpoint, or remove the id." -}}
{{- end -}}
{{- if and .logs (not .otlpEndpoint) -}}
{{- fail "switchCore.observability.logs is on but no otlpEndpoint is set." -}}
{{- end -}}
{{- if and .deploymentId (not (regexMatch "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$" .deploymentId)) -}}
{{- fail (printf "switchCore.observability.deploymentId must be a UUID, got %q. switch-core validates the same thing and refuses to start, so without this check the render succeeds and the pod CrashLoopBackOffs instead. Generate one with `uuidgen`." .deploymentId) -}}
{{- end -}}
{{- if and .otlpEndpoint (not (regexMatch "^https?://[^/?#]+/?$" .otlpEndpoint)) -}}
{{- fail (printf "switchCore.observability.otlpEndpoint must be an http(s) base URL with no path, query or fragment, got %q. The signal path is appended to it, so `.../v1/logs` would be posted to `.../v1/logs/v1/metrics`, and a query string is discarded entirely when the signal path is resolved against it. Put a credential in `headers`." .otlpEndpoint) -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/*
Refuse a controller release switch-core would refuse at startup: all three
values or none, an x.y.z or x.y.z-<prerelease> version, an https URL, a lowercase
SHA-256.
*/}}
{{- define "switch.validateControllerRelease" -}}
{{- with .Values.switchCore.controllerRelease }}
{{- if or .version .url .sha256 -}}
{{- if not (and .version .url .sha256) -}}
{{- fail "switchCore.controllerRelease.version, .url and .sha256 are set all together or not at all: switch-core refuses to start with only some of them." -}}
{{- end -}}
{{- if not (regexMatch "^[0-9]+\\.[0-9]+\\.[0-9]+(-[0-9A-Za-z]+(\\.[0-9A-Za-z]+)*)?$" .version) -}}
{{- fail (printf "switchCore.controllerRelease.version must be x.y.z or x.y.z-<prerelease>, got %q." .version) -}}
{{- end -}}
{{- if not (regexMatch "^https://[^/?#\\s]+" .url) -}}
{{- fail (printf "switchCore.controllerRelease.url must be an https URL, got %q." .url) -}}
{{- end -}}
{{- if not (regexMatch "^[0-9a-f]{64}$" .sha256) -}}
{{- fail (printf "switchCore.controllerRelease.sha256 must be 64 lowercase hex characters, got %q." .sha256) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/*
Where to send OTLP, from switchCore.observability: nothing when no collector is
named. switch-core passes `metrics: true`; the decision service exports logs
only, so it gets no metrics settings. Each line starts with a newline.
Usage: {{- include "switch.otlpEnv" (dict "root" . "metrics" true) }}
*/}}
{{- define "switch.otlpEnv" -}}
{{- $root := .root }}
{{- $metrics := .metrics }}
{{- with $root.Values.switchCore.observability }}
{{- if .otlpEndpoint }}
- name: OTLP_ENDPOINT
  value: {{ .otlpEndpoint | quote }}
- name: DEPLOYMENT_ID
  value: {{ .deploymentId | quote }}
{{- if $metrics }}
- name: OTLP_METRICS_ENABLED
  value: {{ .metrics | quote }}
{{- end }}
- name: OTLP_LOGS_ENABLED
  value: {{ .logs | quote }}
{{- if $metrics }}
- name: OTLP_EXPORT_INTERVAL_SECONDS
  value: {{ .exportIntervalSeconds | quote }}
{{- end }}
- name: OTLP_TIMEOUT_SECONDS
  value: {{ .timeoutSeconds | quote }}
{{- if $root.Values.secrets.otlpHeaders }}
- name: OTLP_HEADERS
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.secretName" $root }}
      key: OTLP_HEADERS
{{- end }}
{{- end }}
{{- end }}
{{- end }}

{{/*
switch-core container env. Shared by the switch-core Deployment and the
pre-upgrade migration Job so they always run against the same configuration
(env.py builds a full SwitchConfig, so the migration Job needs every var too).
Include with `nindent 12`.

Pass `omitOwnerCredentials: true` in the context for the serving container:
it gets no DB_OWNER_* and DB_MIGRATE_ON_BOOT=false, because its init container
has already migrated as the owner. Only the init container and the Job hold
the owner's password.

Pass `declarePlugins: true` for the serving container alone: SWITCH_PLUGINS
and the secrets it names (the design store's) are what it serves with, and
the migrating containers and hooks neither need them nor may read a Secret
the release has not applied yet.

Pass `omitTeamsApp: true` for the two that migrate: they run no Teams app and
mount no federated token, so TEAMS_APP_FEDERATED_TOKEN_FILE would name a file
that is not there, and SwitchConfig refuses to load on that.
*/}}
{{- define "switch.coreEnv" -}}
- name: DB_HOST
  value: {{ include "switch.postgresHost" . | quote }}
- name: DB_PORT
  value: {{ include "switch.postgresPort" . | quote }}
- name: DB_USER
  value: {{ include "switch.postgresUser" . | quote }}
- name: DB_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.runtimeSecretName" . }}
      key: {{ include "switch.runtimeSecretKey" . }}
- name: DB_NAME
  value: {{ include "switch.postgresDatabase" . | quote }}
{{- $ownerUser := include "switch.postgresOwnerUser" . }}
{{- if .omitOwnerCredentials }}
- name: DB_MIGRATE_ON_BOOT
  value: "false"
{{- else if $ownerUser }}
- name: DB_OWNER_USER
  value: {{ $ownerUser | quote }}
- name: DB_OWNER_PASSWORD
  valueFrom:
    secretKeyRef:
      {{- if .Values.postgresql.owner.username }}
      name: {{ include "switch.postgresOwnerSecretName" . }}
      key: {{ include "switch.postgresOwnerSecretKey" . }}
      {{- else }}
      name: {{ include "switch.postgresSecretName" . }}
      key: {{ include "switch.postgresSecretKey" . }}
      {{- end }}
{{- end }}
{{- if not .Values.postgresql.requireRestrictedRole }}
- name: DB_REQUIRE_RESTRICTED_ROLE
  value: "false"
{{- end }}
- name: DB_SSL_MODE
  value: {{ .Values.postgresql.sslMode | quote }}
{{- if include "switch.dbCaBundleConfigMap" . }}
- name: DB_SSL_ROOT_CERT
  value: {{ include "switch.dbCaBundlePath" . | quote }}
{{- end }}
- name: DB_POOL_SIZE
  value: {{ .Values.postgresql.pool.size | quote }}
- name: DB_MAX_OVERFLOW
  value: {{ .Values.postgresql.pool.maxOverflow | quote }}
- name: DB_POOL_TIMEOUT
  value: {{ .Values.postgresql.pool.timeout | quote }}
- name: DB_TCP_KEEPALIVE_IDLE
  value: {{ .Values.postgresql.tcp.keepaliveIdle | quote }}
- name: DB_TCP_KEEPALIVE_INTERVAL
  value: {{ .Values.postgresql.tcp.keepaliveInterval | quote }}
- name: DB_TCP_KEEPALIVE_COUNT
  value: {{ .Values.postgresql.tcp.keepaliveCount | quote }}
- name: DB_TCP_USER_TIMEOUT
  value: {{ .Values.postgresql.tcp.userTimeout | quote }}
{{- with .Values.postgresql.idleInTransactionSessionTimeout }}
- name: DB_IDLE_IN_TRANSACTION_SESSION_TIMEOUT
  value: {{ . | quote }}
{{- end }}
- name: DB_MIGRATION_LOCK_TIMEOUT
  value: {{ .Values.postgresql.migrationLockTimeout | quote }}
{{- /* The pod's own name names the process on its lease, its signals, its
logs and its metrics, so one pod can be told from another. */}}
- name: POD_NAME
  valueFrom:
    fieldRef:
      fieldPath: metadata.name
{{- /* How many replicas share the database: sizes the connection budget
switch-core checks at boot, and decides whether a dead LISTEN connection takes
a pod out of service. */}}
- name: CORE_REPLICAS
  value: {{ .Values.switchCore.replicaCount | quote }}
- name: AGENT_AUTH_CACHE_TTL_SECONDS
  value: {{ .Values.switchCore.authCache.ttlSeconds | quote }}
- name: ID_SERVER_NAME
  value: {{ .Values.clientIdentity.serverName | quote }}
{{- /* The old name, for an image released before the rename, which reads only
this one. Drop it once the oldest supported image reads ID_SERVER_NAME. */}}
- name: MATRIX_SERVER_NAME
  value: {{ .Values.clientIdentity.serverName | quote }}
- name: AGENT_REGISTRATION_TOKEN
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.secretName" . }}
      key: AGENT_REGISTRATION_TOKEN
- name: SECRET_KEYS
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.secretName" . }}
      key: SECRET_KEYS
- name: JWT_SECRET_KEY
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.secretName" . }}
      key: JWT_SECRET_KEY
      optional: true
- name: CONTROLLER_TOKEN_SECRET
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.secretName" . }}
      key: CONTROLLER_TOKEN_SECRET
- name: CONTROLLER_STATUS_INTERVAL_SECONDS
  value: {{ .Values.switchCore.agentManagement.statusIntervalSeconds | quote }}
{{- with .Values.switchCore.controllerRelease }}
{{- if .version }}
- name: CONTROLLER_RELEASE_VERSION
  value: {{ .version | quote }}
- name: CONTROLLER_RELEASE_URL
  value: {{ .url | quote }}
- name: CONTROLLER_RELEASE_SHA256
  value: {{ .sha256 | quote }}
{{- end }}
{{- end }}
- name: GATEWAY_ADMIN_EMAIL
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.secretName" . }}
      key: GATEWAY_ADMIN_EMAIL
- name: GATEWAY_ADMIN_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.secretName" . }}
      key: GATEWAY_ADMIN_PASSWORD
      {{- if not (include "switch.adminPasswordRequired" .) }}
      optional: true
      {{- end }}
{{- if .Values.switchCore.oidc.enabled }}
{{- if eq (include "switch.signInProvider" .) "workos" }}
{{- $oidc := .Values.switchCore.oidc }}
{{- if or $oidc.issuerUrl $oidc.clientId }}
{{- fail "switchCore.signIn.provider workos signs in through AuthKit, not the generic OIDC client: leave switchCore.oidc.issuerUrl and switchCore.oidc.clientId empty." }}
{{- end }}
{{- if $oidc.loginOptions }}
{{- fail "switchCore.oidc.loginOptions is not used with switchCore.signIn.provider workos: AuthKit's own page offers the ways to sign in, and going around it skips what it handles (email verification, multi-factor sign-in, an organization's own single sign-on)." }}
{{- end }}
{{- if not (include "switch.workosClientId" .) }}
{{- fail "switchCore.signIn.provider workos needs switchCore.signIn.workosClientId, the AuthKit application people sign in through." }}
{{- end }}
- name: GATEWAY_SIGN_IN_PROVIDER
  value: "workos"
- name: GATEWAY_OIDC_REDIRECT_URL
  value: {{ required "switchCore.oidc.redirectUrl is required with switchCore.signIn.provider workos: https://<dashboard host>/gateway/auth/oidc/callback, registered on the AuthKit application" $oidc.redirectUrl | quote }}
{{- else }}
- name: GATEWAY_OIDC_ISSUER_URL
  value: {{ required "switchCore.oidc.issuerUrl is required when oidc.enabled" .Values.switchCore.oidc.issuerUrl | quote }}
- name: GATEWAY_OIDC_CLIENT_ID
  value: {{ required "switchCore.oidc.clientId is required when oidc.enabled" .Values.switchCore.oidc.clientId | quote }}
- name: GATEWAY_OIDC_CLIENT_SECRET
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.secretName" . }}
      key: GATEWAY_OIDC_CLIENT_SECRET
{{- $oidcScopes := required "switchCore.oidc.scopes is required when oidc.enabled" .Values.switchCore.oidc.scopes }}
{{- if not (has "openid" (regexSplit "\\s+" (trim $oidcScopes) -1)) }}
{{- fail (printf "switchCore.oidc.scopes must include \"openid\" — without it the provider issues no id_token and the gateway falls back to a userinfo call it may not answer. Got %q." $oidcScopes) }}
{{- end }}
- name: GATEWAY_OIDC_SCOPES
  value: {{ $oidcScopes | quote }}
{{- with .Values.switchCore.oidc.loginOptions }}
- name: GATEWAY_OIDC_LOGIN_OPTIONS
  value: {{ toJson . | quote }}
{{- end }}
{{- if .Values.switchCore.oidc.redirectUrl }}
- name: GATEWAY_OIDC_REDIRECT_URL
  value: {{ .Values.switchCore.oidc.redirectUrl | quote }}
{{- end }}
{{- end }}
{{- /* The default label names the generic client's protocol, which means
nothing on an AuthKit sign-in's button: shown as the dashboard's own default. */}}
{{- $providerLabel := .Values.switchCore.oidc.providerLabel }}
{{- if and (eq (include "switch.signInProvider" .) "workos") (eq $providerLabel "OIDC") }}
{{- $providerLabel = "SSO" }}
{{- end }}
- name: GATEWAY_OIDC_PROVIDER_LABEL
  value: {{ $providerLabel | quote }}
{{- if not .Values.switchCore.oidc.requireEmailVerified }}
- name: GATEWAY_OIDC_REQUIRE_EMAIL_VERIFIED
  value: "false"
{{- end }}
- name: GATEWAY_PASSWORD_LOGIN_ENABLED
  value: {{ include "switch.passwordLoginEnabled" . | eq "true" | quote }}
{{- end }}
- name: GATEWAY_SIGNUP_ENABLED
  value: {{ .Values.switchCore.signupEnabled | quote }}
- name: GATEWAY_SIGNUP_MAX_PER_HOUR
  value: {{ .Values.switchCore.signupMaxPerHour | quote }}
{{- if .Values.switchCore.allowAccountDeletion }}
- name: GATEWAY_ALLOW_ACCOUNT_DELETION
  value: "true"
{{- end }}
{{- if .Values.switchCore.allowTestAccountReset }}
- name: GATEWAY_ALLOW_TEST_ACCOUNT_RESET
  value: "true"
{{- end }}
{{- $signupMode := .Values.switchCore.signup.mode }}
{{- if not (has $signupMode (list "default_tenant" "invite_only" "open")) }}
{{- fail (printf "switchCore.signup.mode must be one of default_tenant, invite_only, open. Got %q." $signupMode) }}
{{- end }}
- name: GATEWAY_SIGNUP_MODE
  value: {{ $signupMode | quote }}
- name: GATEWAY_MAX_WORKSPACES_PER_USER
  value: {{ .Values.switchCore.signup.maxWorkspacesPerUser | quote }}
{{- with .Values.switchCore.signup.refusedHeader }}
- name: GATEWAY_SIGNUP_REFUSED_HEADER
  value: {{ . | quote }}
{{- end }}
{{- include "switch.organizationDirectoryEnv" . }}
- name: GATEWAY_TENANT_CHOICE_ENABLED
  value: {{ .Values.switchCore.tenantChoiceEnabled | quote }}
{{- with .Values.switchCore.outbound.allowedPrivateHosts }}
- name: OUTBOUND_ALLOWED_PRIVATE_HOSTS
  value: {{ join "," . | quote }}
{{- end }}
{{- with .Values.switchCore.featureFlags.enabled }}
- name: FEATURE_FLAGS_ENABLED
  value: {{ join "," . | quote }}
{{- end }}
{{- with .Values.switchCore.skills }}
{{- if ne (toString .uploadMaxBytes) "" }}
- name: SKILL_UPLOAD_MAX_BYTES
  value: {{ include "switch.skillLimitInt" (dict "name" "switchCore.skills.uploadMaxBytes" "value" .uploadMaxBytes "min" 1) | quote }}
{{- end }}
{{- if ne (toString .maxSkillBytes) "" }}
- name: SKILL_MAX_BYTES
  value: {{ include "switch.skillLimitInt" (dict "name" "switchCore.skills.maxSkillBytes" "value" .maxSkillBytes "min" 1) | quote }}
{{- end }}
{{- if ne (toString .maxFileBytes) "" }}
- name: SKILL_MAX_FILE_BYTES
  value: {{ include "switch.skillLimitInt" (dict "name" "switchCore.skills.maxFileBytes" "value" .maxFileBytes "min" 1) | quote }}
{{- end }}
{{- if ne (toString .maxTotalBytes) "" }}
- name: SKILL_MAX_TOTAL_BYTES
  value: {{ include "switch.skillLimitInt" (dict "name" "switchCore.skills.maxTotalBytes" "value" .maxTotalBytes "min" 1) | quote }}
{{- end }}
{{- if ne (toString .maxExtraFiles) "" }}
- name: SKILL_MAX_EXTRA_FILES
  value: {{ include "switch.skillLimitInt" (dict "name" "switchCore.skills.maxExtraFiles" "value" .maxExtraFiles "min" 0) | quote }}
{{- end }}
{{- if ne (toString .maxSkillsPerAgent) "" }}
- name: SKILL_MAX_PER_AGENT
  value: {{ include "switch.skillLimitInt" (dict "name" "switchCore.skills.maxSkillsPerAgent" "value" .maxSkillsPerAgent "min" 1) | quote }}
{{- end }}
{{- end }}
{{- with .Values.switchCore.disabledServices }}
- name: DISABLED_SERVICES
  value: {{ toJson . | quote }}
{{- end }}
{{- with .Values.switchCore.serviceAccessProfiles }}
- name: SERVICE_ACCESS_PROFILES
  value: {{ toJson . | quote }}
{{- end }}
{{- with .Values.switchCore.serviceAppsInReview }}
- name: SERVICE_APPS_IN_REVIEW
  value: {{ toJson . | quote }}
{{- end }}
{{- with .Values.switchCore.serviceSignInRedirect }}
- name: SERVICE_SIGN_IN_REDIRECT
  value: {{ toJson . | quote }}
{{- end }}
{{- with .Values.switchCore.allowNonExpiringKeys }}
- name: ALLOW_NON_EXPIRING_KEYS
  value: {{ if kindIs "slice" . }}{{ join "," . | quote }}{{ else }}"true"{{ end }}
{{- end }}
- name: FOLLOW_THE_CONVERSATION_WINDOW_SECONDS
  value: {{ .Values.switchCore.followTheConversation.windowSeconds | quote }}
{{- with include "switch.decisionEndpointUrl" . }}
- name: DECISION_ENDPOINT_URL
  value: {{ . | quote }}
{{- end }}
{{- if .Values.decision.enabled }}
{{- if .Values.switchCore.decision.apiKey.existingSecret }}
{{- fail "switchCore.decision.apiKey.existingSecret is the key for a decision service run elsewhere (switchCore.decision.endpointUrl); with decision.enabled the chart sends its own token. Clear it, or use decision.token.existingSecret." }}
{{- end }}
{{ include "switch.decisionTokenEnv" (dict "root" . "name" "DECISION_API_KEY") }}
{{- else if .Values.switchCore.decision.apiKey.existingSecret }}
{{- if not .Values.switchCore.decision.endpointUrl }}
{{- fail "switchCore.decision.apiKey.existingSecret is set but switchCore.decision.endpointUrl is not: there is no endpoint to send the key to." }}
{{- end }}
- name: DECISION_API_KEY
  valueFrom:
    secretKeyRef:
      name: {{ .Values.switchCore.decision.apiKey.existingSecret }}
      key: {{ .Values.switchCore.decision.apiKey.existingSecretKey }}
{{- end }}
{{- with .Values.switchCore.decision.timeoutSeconds }}
- name: DECISION_TIMEOUT_SECONDS
  value: {{ . | quote }}
{{- end }}
{{- with .Values.switchCore.decision.breakerFailures }}
- name: DECISION_BREAKER_FAILURES
  value: {{ . | quote }}
{{- end }}
{{- with .Values.switchCore.decision.breakerCooloffSeconds }}
- name: DECISION_BREAKER_COOLOFF_S
  value: {{ . | quote }}
{{- end }}
{{- $defaultRouting := .Values.switchCore.decision.defaultRouting }}
{{- if and (not $defaultRouting) (eq (toString .Values.switchCore.decision.autoRouteDefaultOn) "false") }}
{{- $defaultRouting = "follow_ups" }}
{{- end }}
{{- with $defaultRouting }}
{{- if not (has . (list "auto_route" "follow_ups" "mentions_only")) }}
{{- fail (printf "switchCore.decision.defaultRouting must be auto_route, follow_ups or mentions_only. Got %q." .) }}
{{- end }}
- name: DECISION_DEFAULT_ROUTING
  value: {{ . | quote }}
{{- end }}
{{- if not (or .Values.gateway.enabled .Values.switchCore.serveDashboard) }}
{{- fail "gateway.enabled and switchCore.serveDashboard are both off, so nothing serves the operator dashboard. Turn one of them on." }}
{{- end }}
{{- with .Values.switchCore.smtp }}
{{- if .enabled }}
{{- if not (or $.Values.switchCore.frontendBaseUrl (and $.Values.switchCore.serveDashboard $.Values.switchCore.gatewayPublicUrl)) }}
{{- fail "switchCore.frontendBaseUrl is required when switchCore.smtp.enabled — invitation e-mails link to the dashboard at that origin. (With switchCore.serveDashboard on, switchCore.gatewayPublicUrl does instead.)" }}
{{- end }}
{{- if not (has .tls (list "starttls" "tls" "none")) }}
{{- fail (printf "switchCore.smtp.tls must be one of starttls, tls, none. Got %q." .tls) }}
{{- end }}
- name: GATEWAY_SMTP_HOST
  value: {{ required "switchCore.smtp.host is required when smtp.enabled" .host | quote }}
- name: GATEWAY_SMTP_PORT
  value: {{ .port | quote }}
- name: GATEWAY_SMTP_TLS
  value: {{ .tls | quote }}
- name: GATEWAY_SMTP_FROM
  value: {{ required "switchCore.smtp.from is required when smtp.enabled" .from | quote }}
- name: GATEWAY_INVITE_EMAILS_PER_DAY
  value: {{ .emailsPerDayPerWorkspace | quote }}
- name: GATEWAY_EMAIL_CONFIRMATIONS_PER_DAY
  value: {{ .emailConfirmationsPerDay | quote }}
{{- if and .username .usernameFromSecret }}
{{- fail "switchCore.smtp.username and switchCore.smtp.usernameFromSecret are mutually exclusive: set one." }}
{{- end }}
{{- if or .username .usernameFromSecret }}
- name: GATEWAY_SMTP_USERNAME
{{- if .usernameFromSecret }}
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.secretName" $ }}
      key: GATEWAY_SMTP_USERNAME
{{- else }}
  value: {{ .username | quote }}
{{- end }}
- name: GATEWAY_SMTP_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.secretName" $ }}
      key: GATEWAY_SMTP_PASSWORD
{{- end }}
{{- end }}
{{- end }}
- name: GATEWAY_COOKIE_SECURE
  value: {{ .Values.switchCore.cookieSecure | quote }}
{{- $forwardedAllowIps := .Values.switchCore.forwardedAllowIps | default "127.0.0.1" }}
{{- if has "*" (splitList "," (nospace $forwardedAllowIps)) }}
{{- fail "switchCore.forwardedAllowIps must not be \"*\": it would let any caller forge its client address. Name the ingress or load balancer's source CIDR(s)." }}
{{- end }}
- name: FORWARDED_ALLOW_IPS
  value: {{ $forwardedAllowIps | quote }}
- name: SWITCH_LOG_LEVEL
  value: {{ .Values.switchCore.logLevel | default "INFO" | quote }}
- name: LOG_FORMAT
  value: {{ .Values.switchCore.logging.format | default "json" | quote }}
- name: LOG_LEVEL
  value: {{ .Values.switchCore.logging.rootLevel | quote }}
- name: TENANT_ID
  value: {{ .Values.switchCore.logging.tenantId | quote }}
- name: SERVICE_NAME
  value: {{ .Values.switchCore.logging.serviceName | quote }}
{{- with .Values.switchCore.logging.environment }}
- name: ENVIRONMENT
  value: {{ . | quote }}
{{- end }}
{{- include "switch.otlpEnv" (dict "root" . "metrics" true) }}
- name: TELEMETRY_ENABLED
  value: {{ .Values.switchCore.telemetry.enabled | quote }}
{{- if .Values.switchCore.telemetry.enabled }}
- name: TELEMETRY_ENDPOINT
  value: {{ .Values.switchCore.telemetry.endpoint | quote }}
- name: TELEMETRY_SNAPSHOT_INTERVAL_HOURS
  value: {{ .Values.switchCore.telemetry.snapshotIntervalHours | quote }}
{{- with .Values.switchCore.telemetry.environment }}
- name: TELEMETRY_ENVIRONMENT
  value: {{ . | quote }}
{{- end }}
- name: TELEMETRY_INTERNAL
  value: {{ .Values.switchCore.telemetry.internal | quote }}
{{- with .Values.switchCore.telemetry.excludedWorkspaces }}
- name: TELEMETRY_EXCLUDED_WORKSPACES
  value: {{ . | toJson | quote }}
{{- end }}
{{- end }}
- name: THIRD_PARTY_AVATARS_ENABLED
  value: {{ .Values.switchCore.thirdPartyAvatars.enabled | quote }}
# switch-core sits behind the cluster/ALB and enforces its own
# BearerAuthMiddleware, so fastmcp's browser-oriented DNS-rebinding
# Host/Origin guard (default-on since mcp 1.28) only rejects the
# in-cluster Host (e.g. switch-switch-core:8000) with a 421.
- name: FASTMCP_HTTP_HOST_ORIGIN_PROTECTION
  value: "false"
{{- if .Values.switchCore.frontendBaseUrl }}
- name: FRONTEND_BASE_URL
  value: {{ .Values.switchCore.frontendBaseUrl | quote }}
{{- end }}
{{- if .Values.switchCore.trustAppUrl }}
- name: TRUST_APP_URL
  value: {{ .Values.switchCore.trustAppUrl | quote }}
{{- end }}
{{- if .Values.switchCore.trustApiUrl }}
- name: TRUST_API_URL
  value: {{ .Values.switchCore.trustApiUrl | quote }}
{{- end }}
{{- if .Values.switchCore.gatewayPublicUrl }}
- name: GATEWAY_PUBLIC_URL
  value: {{ .Values.switchCore.gatewayPublicUrl | quote }}
{{- end }}
{{- include "switch.validatePlayground" . }}
{{- if .declarePlugins }}
{{- with include "switch.allPluginDeclarations" . }}
- name: SWITCH_PLUGINS
  value: {{ . | quote }}
{{- end }}
{{- if include "switch.pluginDeclarations" . }}
- name: {{ include "switch.designStorePluginSecretEnv" $ }}
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.designStorePluginSecretName" $ }}
      key: {{ include "switch.designStorePluginSecretKey" $ }}
{{- end }}
{{- range .Values.plugins.declared }}
{{- if .manifest.items }}
- name: {{ include "switch.pluginSecretEnv" .manifest.slug }}
  valueFrom:
    secretKeyRef:
      name: {{ .secret.name | quote }}
      key: {{ .secret.key | quote }}
{{- end }}
{{- end }}
{{- end }}
{{- if not .Values.switchCore.serveDashboard }}
{{- /* The image points it at its dashboard build; empty serves none. */}}
- name: GATEWAY_UI_DIR
  value: ""
{{- else if and .Values.playground.enabled (not .Values.playground.standalone.enabled) }}
{{- /* Where switch-core serves the dashboard, people's sign-in cookie lives on
its address, so it serves the playground beside it (gateway/app_ui.py). */}}
- name: GATEWAY_APP_UI_DIR
  value: /app/playground-ui
- name: GATEWAY_APP_UI_PATH
  value: /playground/
- name: GATEWAY_APP_UI_FRAME_SRC
  value: {{ list (include "switch.playgroundFrameSrc" .) | toJson | quote }}
{{- end }}
{{- if or .Values.switchCore.slackApp.enabled .Values.switchCore.discordApp.enabled .Values.switchCore.teamsApp.enabled .Values.switchCore.telegramApp.enabled }}
- name: MESSAGING_PUBLIC_URL
  value: {{ required "switchCore.messagingPublicUrl is required when a distributed messaging app is enabled" (include "switch.messagingPublicUrl" .) | quote }}
{{- end }}
{{- if .Values.switchCore.slackApp.enabled }}
- name: SLACK_APP_CLIENT_ID
  value: {{ required "switchCore.slackApp.clientId is required when switchCore.slackApp.enabled" .Values.switchCore.slackApp.clientId | quote }}
- name: SLACK_APP_CLIENT_SECRET
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.secretName" . }}
      key: SLACK_APP_CLIENT_SECRET
- name: SLACK_APP_SIGNING_SECRET
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.secretName" . }}
      key: SLACK_APP_SIGNING_SECRET
{{- end }}
{{- if .Values.switchCore.discordApp.enabled }}
- name: DISCORD_APP_CLIENT_ID
  value: {{ required "switchCore.discordApp.clientId is required when switchCore.discordApp.enabled" .Values.switchCore.discordApp.clientId | quote }}
- name: DISCORD_APP_APPLICATION_ID
  value: {{ required "switchCore.discordApp.applicationId is required when switchCore.discordApp.enabled" .Values.switchCore.discordApp.applicationId | quote }}
- name: DISCORD_APP_CLIENT_SECRET
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.secretName" . }}
      key: DISCORD_APP_CLIENT_SECRET
- name: DISCORD_APP_BOT_TOKEN
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.secretName" . }}
      key: DISCORD_APP_BOT_TOKEN
{{- if .Values.switchCore.discordApp.messageContent }}
- name: DISCORD_APP_MESSAGE_CONTENT
  value: "true"
{{- end }}
{{- if .Values.switchCore.discordApp.members }}
- name: DISCORD_APP_MEMBERS
  value: "true"
{{- end }}
{{- end }}
{{- if and .Values.switchCore.teamsApp.enabled (not .omitTeamsApp) }}
- name: TEAMS_APP_CLIENT_ID
  value: {{ required "switchCore.teamsApp.clientId is required when switchCore.teamsApp.enabled" .Values.switchCore.teamsApp.clientId | quote }}
- name: TEAMS_APP_TENANT_ID
  value: {{ required "switchCore.teamsApp.tenantId is required when switchCore.teamsApp.enabled" .Values.switchCore.teamsApp.tenantId | quote }}
- name: TEAMS_APP_PRIVACY_URL
  value: {{ required "switchCore.teamsApp.privacyUrl is required when switchCore.teamsApp.enabled" .Values.switchCore.teamsApp.privacyUrl | quote }}
- name: TEAMS_APP_TERMS_URL
  value: {{ required "switchCore.teamsApp.termsUrl is required when switchCore.teamsApp.enabled" .Values.switchCore.teamsApp.termsUrl | quote }}
{{- with .Values.switchCore.teamsApp.name }}
- name: TEAMS_APP_NAME
  value: {{ . | quote }}
{{- end }}
{{- with .Values.switchCore.teamsApp.partnerId }}
{{- if not (kindIs "string" .) }}
{{- fail "switchCore.teamsApp.partnerId must be a string: quote it in a values file, or pass it with --set-string, since a bare number can lose its digits" }}
{{- end }}
- name: TEAMS_APP_PARTNER_ID
  value: {{ . | quote }}
{{- end }}
{{- if eq .Values.switchCore.teamsApp.credential "secret" }}
- name: TEAMS_APP_CLIENT_SECRET
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.secretName" . }}
      key: TEAMS_APP_CLIENT_SECRET
{{- else if eq .Values.switchCore.teamsApp.credential "certificate" }}
- name: TEAMS_APP_CERTIFICATE
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.secretName" . }}
      key: TEAMS_APP_CERTIFICATE
- name: TEAMS_APP_CERTIFICATE_PRIVATE_KEY
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.secretName" . }}
      key: TEAMS_APP_CERTIFICATE_PRIVATE_KEY
{{- else if eq .Values.switchCore.teamsApp.credential "federated" }}
- name: TEAMS_APP_FEDERATED_TOKEN_FILE
  value: {{ include "switch.teamsAppTokenPath" . | quote }}
{{- else }}
{{- fail "switchCore.teamsApp.credential must be secret, certificate or federated" }}
{{- end }}
- name: TEAMS_APP_NOTIFICATION_CERTIFICATE
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.secretName" . }}
      key: TEAMS_APP_NOTIFICATION_CERTIFICATE
- name: TEAMS_APP_NOTIFICATION_PRIVATE_KEY
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.secretName" . }}
      key: TEAMS_APP_NOTIFICATION_PRIVATE_KEY
{{- if .Values.secrets.teamsAppNotificationPreviousPrivateKey }}
- name: TEAMS_APP_NOTIFICATION_PREVIOUS_PRIVATE_KEY
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.secretName" . }}
      key: TEAMS_APP_NOTIFICATION_PREVIOUS_PRIVATE_KEY
{{- end }}
{{- end }}
{{- if .Values.switchCore.telegramApp.enabled }}
- name: TELEGRAM_APP_BOT_TOKEN
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.secretName" . }}
      key: TELEGRAM_APP_BOT_TOKEN
- name: TELEGRAM_APP_WEBHOOK_SECRET
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.secretName" . }}
      key: TELEGRAM_APP_WEBHOOK_SECRET
{{- end }}
{{- include "switch.skillStorageEnv" . }}
{{- end }}

{{/*
Optional S3 object storage for skill blobs (switchCore.skills.storage).
Emits nothing when at default values (mode: database and no s3 settings), so
the default chart render stays unchanged.
*/}}
{{- define "switch.skillStorageEnv" -}}
{{- $storage := (.Values.switchCore.skills | default dict).storage | default dict -}}
{{- $mode := $storage.mode | default "database" -}}
{{- $s3 := $storage.s3 | default dict -}}
{{- $bucket := $s3.bucket | default "" -}}
{{- $prefix := $s3.prefix | default "" -}}
{{- $region := $s3.region | default "" -}}
{{- $endpointUrl := $s3.endpointUrl | default "" -}}
{{- $addressingStyle := $s3.addressingStyle | default "" -}}
{{- $allowInsecure := $s3.allowInsecureEndpoint | default false -}}
{{- $kmsKeyId := $s3.kmsKeyId | default "" -}}
{{- $cacheMaxBytes := $s3.cacheMaxBytes -}}
{{- $credentialsSecret := $s3.credentialsSecret | default "" -}}
{{- if not (has $mode (list "database" "s3")) -}}
{{- fail (printf "switchCore.skills.storage.mode must be \"database\" or \"s3\". Got %q." $mode) -}}
{{- end -}}
{{- if and (eq $mode "s3") (not $bucket) -}}
{{- fail "switchCore.skills.storage.s3.bucket is required when switchCore.skills.storage.mode is \"s3\"." -}}
{{- end -}}
{{- if $prefix -}}
{{- $cleanPrefix := $prefix | trim | trimSuffix "/" -}}
{{- if hasPrefix "/" $cleanPrefix -}}
{{- fail (printf "switchCore.skills.storage.s3.prefix must not start with '/'. Got %q." $prefix) -}}
{{- end -}}
{{- if contains "//" $cleanPrefix -}}
{{- fail (printf "switchCore.skills.storage.s3.prefix must not contain '//'. Got %q." $prefix) -}}
{{- end -}}
{{- if and $cleanPrefix (not (regexMatch "^[A-Za-z0-9._/-]+$" $cleanPrefix)) -}}
{{- fail (printf "switchCore.skills.storage.s3.prefix may contain only letters, digits, '.', '_', '-', and '/'. Got %q." $prefix) -}}
{{- end -}}
{{- if has ".." (splitList "/" $cleanPrefix) -}}
{{- fail (printf "switchCore.skills.storage.s3.prefix must not contain '..'. Got %q." $prefix) -}}
{{- end -}}
{{- end -}}
{{- if and $addressingStyle (not (has $addressingStyle (list "auto" "path" "virtual"))) -}}
{{- fail (printf "switchCore.skills.storage.s3.addressingStyle must be \"auto\", \"path\", or \"virtual\". Got %q." $addressingStyle) -}}
{{- end -}}
{{- $cacheMaxBytesStr := "" -}}
{{- if and (not (kindIs "invalid" $cacheMaxBytes)) (ne (toString $cacheMaxBytes) "") -}}
{{- $cacheMaxBytesStr = include "switch.skillLimitInt" (dict "name" "switchCore.skills.storage.s3.cacheMaxBytes" "value" $cacheMaxBytes "min" 0) -}}
{{- end -}}
{{- $saAnnotations := (.Values.switchCore.serviceAccount | default dict).annotations | default dict -}}
{{- if and $credentialsSecret (index $saAnnotations "eks.amazonaws.com/role-arn") -}}
{{- fail "switchCore.skills.storage.s3.credentialsSecret cannot be combined with switchCore.serviceAccount.annotations[\"eks.amazonaws.com/role-arn\"]: static AWS keys override IRSA. Use one or the other." -}}
{{- end -}}
{{- if or (eq $mode "s3") $bucket $credentialsSecret }}
- name: SKILL_STORAGE
  value: {{ $mode | quote }}
{{- with $bucket }}
- name: SKILL_S3_BUCKET
  value: {{ . | quote }}
{{- end }}
{{- with $prefix }}
- name: SKILL_S3_PREFIX
  value: {{ . | quote }}
{{- end }}
{{- with $region }}
- name: SKILL_S3_REGION
  value: {{ . | quote }}
{{- end }}
{{- with $endpointUrl }}
- name: SKILL_S3_ENDPOINT_URL
  value: {{ . | quote }}
{{- end }}
{{- with $addressingStyle }}
- name: SKILL_S3_ADDRESSING_STYLE
  value: {{ . | quote }}
{{- end }}
{{- if $allowInsecure }}
- name: SKILL_S3_ALLOW_INSECURE_ENDPOINT
  value: "true"
{{- end }}
{{- with $kmsKeyId }}
- name: SKILL_S3_KMS_KEY_ID
  value: {{ . | quote }}
{{- end }}
{{- with $cacheMaxBytesStr }}
- name: SKILL_S3_CACHE_MAX_BYTES
  value: {{ . | quote }}
{{- end }}
{{- if $credentialsSecret }}
- name: AWS_ACCESS_KEY_ID
  valueFrom:
    secretKeyRef:
      name: {{ $credentialsSecret }}
      key: AWS_ACCESS_KEY_ID
- name: AWS_SECRET_ACCESS_KEY
  valueFrom:
    secretKeyRef:
      name: {{ $credentialsSecret }}
      key: AWS_SECRET_ACCESS_KEY
- name: AWS_SESSION_TOKEN
  valueFrom:
    secretKeyRef:
      name: {{ $credentialsSecret }}
      key: AWS_SESSION_TOKEN
      optional: true
{{- end }}
{{- end }}
{{- end }}

{{/*
The one public origin every distributed messaging app is reached on. Read
from switchCore.messagingPublicUrl, falling back to the per-app values earlier
releases took, so an existing Slack or Discord deployment keeps working.
*/}}
{{- define "switch.messagingPublicUrl" -}}
{{- coalesce .Values.switchCore.messagingPublicUrl .Values.switchCore.slackApp.messagingPublicUrl .Values.switchCore.discordApp.messagingPublicUrl | default "" -}}
{{- end }}

{{/*
The ServiceAccount switch-core runs as. An account made elsewhere has to be
named: falling back to `default` would quietly hand switch-core's identity,
and whatever trusts it, to every pod in the namespace that names no account.
*/}}
{{- define "switch.coreServiceAccountName" -}}
{{- $sa := .Values.switchCore.serviceAccount -}}
{{- if $sa.name -}}
{{- $sa.name -}}
{{- else if $sa.create -}}
{{- printf "%s-switch-core" (include "switch.fullname" .) -}}
{{- else -}}
{{- fail "switchCore.serviceAccount.name is required when switchCore.serviceAccount.create is false: name the existing ServiceAccount switch-core should run as." -}}
{{- end -}}
{{- end }}

{{/*
Where the projected service-account token the distributed Teams app presents
to Microsoft (a federated credential, so no secret) is mounted.
*/}}
{{- define "switch.teamsAppTokenDir" -}}
/var/run/secrets/microsoft/teams-app
{{- end }}

{{- define "switch.teamsAppTokenPath" -}}
{{ include "switch.teamsAppTokenDir" . }}/token
{{- end }}

{{- define "switch.teamsAppFederated" -}}
{{- if and .Values.switchCore.teamsApp.enabled (eq .Values.switchCore.teamsApp.credential "federated") }}true{{- end }}
{{- end }}

{{/*
The wait-for init containers' own security context. They run as the user
their pod runs as (its securityContext), so they need no image user of their
own: busybox's nc and wget work as anyone.
*/}}
{{- define "switch.waitSecurityContext" -}}
securityContext:
  allowPrivilegeEscalation: false
  readOnlyRootFilesystem: true
  capabilities:
    drop: [ALL]
{{- end }}

{{/*
Wait-for init container template.
Usage: {{ include "switch.waitFor" (dict "name" "postgres" "host" (include "switch.postgresHost" .) "port" "5432") }}
*/}}
{{- define "switch.waitFor" -}}
- name: wait-for-{{ .name }}
  image: busybox:1.36@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662
  command: ["sh", "-c", "until nc -z {{ .host }} {{ .port }}; do echo 'waiting for {{ .name }}...'; sleep 2; done"]
  {{- include "switch.waitSecurityContext" . | nindent 2 }}
{{- end }}

{{/*
Wait-for-http init container template.
Usage: {{ include "switch.waitForHttp" (dict "name" "gateway" "url" "http://host:8000/health") }}
*/}}
{{- define "switch.waitForHttp" -}}
- name: wait-for-{{ .name }}
  image: busybox:1.36@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662
  command: ["sh", "-c", "until wget -q --spider {{ .url }}; do echo 'waiting for {{ .name }}...'; sleep 2; done"]
  {{- include "switch.waitSecurityContext" . | nindent 2 }}
{{- end }}

{{/*
The weights file name inside /models: decision.modelServer.llamacpp.model.file.
*/}}
{{- define "switch.decisionModelFile" -}}
{{- $file := required "decision.modelServer.llamacpp.model.file is required" .Values.decision.modelServer.llamacpp.model.file -}}
{{- if contains "/" $file -}}
{{- fail (printf "decision.modelServer.llamacpp.model.file must be a file name, not a path: %q" $file) -}}
{{- end -}}
{{- $file -}}
{{- end }}

{{/*
Which model server runs beside the decision service: decision.modelServer.kind,
strands or llamacpp.
*/}}
{{- define "switch.decisionModelServerKind" -}}
{{- $kind := .Values.decision.modelServer.kind -}}
{{- if not (has $kind (list "strands" "llamacpp")) -}}
{{- fail (printf "decision.modelServer.kind must be strands or llamacpp, not %q" $kind) -}}
{{- end -}}
{{- $kind -}}
{{- end }}

{{/*
DECISION_BACKEND: decision.backend, or else the API the model server speaks
(systemone for strands, llamacpp for llamacpp). Without a model server there is
nothing to derive it from, so it must be set (anthropic or bedrock).
*/}}
{{- define "switch.decisionBackend" -}}
{{- $d := .Values.decision -}}
{{- if $d.backend -}}
{{- $d.backend -}}
{{- else if $d.modelServer.enabled -}}
{{- ternary "systemone" "llamacpp" (eq (include "switch.decisionModelServerKind" .) "strands") -}}
{{- else -}}
{{- fail "decision.backend is required when decision.modelServer.enabled is false: anthropic or bedrock, say." -}}
{{- end -}}
{{- end }}

{{/*
DECISION_MODEL: decision.model, or else the model server's modelName. Empty
(without a model server) keeps the service's default for its backend.
*/}}
{{- define "switch.decisionModel" -}}
{{- $d := .Values.decision -}}
{{- if $d.model -}}
{{- $d.model -}}
{{- else if $d.modelServer.enabled -}}
{{- (get $d.modelServer (include "switch.decisionModelServerKind" .)).modelName -}}
{{- end -}}
{{- end }}

{{/*
HF_TOKEN env entry from decision.modelServer.hfTokenSecret, or nothing.
*/}}
{{- define "switch.decisionHfToken" -}}
{{- with .Values.decision.modelServer.hfTokenSecret.name }}
- name: HF_TOKEN
  valueFrom:
    secretKeyRef:
      name: {{ . }}
      key: {{ $.Values.decision.modelServer.hfTokenSecret.key }}
{{- end }}
{{- end }}

{{/*
switch-core's organization directory settings. The checks mirror the ones
switch-core makes at startup (config.py), so a bad combination fails the
render instead of a pod.
*/}}
{{- define "switch.organizationDirectoryEnv" -}}
{{- $directory := .Values.switchCore.organizationDirectory }}
{{- if $directory.workosRedirectUrl }}
{{- fail "switchCore.organizationDirectory.workosRedirectUrl is gone: member changes use the admin's own sign-in, so there is no second sign-in to come back to. Remove it, and its redirect URI from the AuthKit application." }}
{{- end }}
{{- if not (has $directory.mode (list "local" "workos")) }}
{{- fail (printf "switchCore.organizationDirectory.mode must be local or workos. Got %q." $directory.mode) }}
{{- end }}
{{- if eq $directory.mode "workos" }}
{{- if not .Values.switchCore.oidc.enabled }}
{{- fail "switchCore.organizationDirectory.mode workos needs switchCore.oidc.enabled, against the same WorkOS environment: the sign-in is what names the person there." }}
{{- end }}
{{- if ne (include "switch.signInProvider" .) "workos" }}
{{- fail "switchCore.organizationDirectory.mode workos needs switchCore.signIn.provider workos: people sign in through the WorkOS environment's AuthKit, as in every product that shares it." }}
{{- end }}
{{- if eq .Values.switchCore.signup.mode "default_tenant" }}
{{- fail "switchCore.organizationDirectory.mode workos cannot be combined with switchCore.signup.mode default_tenant; use invite_only or open." }}
{{- end }}
- name: ORGANIZATION_DIRECTORY
  value: "workos"
{{- with $directory.membersServiceUrl }}
- name: MEMBERS_SERVICE_URL
  value: {{ . | quote }}
{{- end }}
{{- else if or $directory.membersServiceUrl $directory.workosClientId }}
{{- fail "switchCore.organizationDirectory.membersServiceUrl and workosClientId are for mode workos." }}
{{- end }}
{{- include "switch.workosEnv" . }}
{{- end }}

{{/*
WORKOS_API_KEY and WORKOS_CLIENT_ID, for sign-in through AuthKit and for
organizations kept in WorkOS alike.
*/}}
{{- define "switch.workosEnv" -}}
{{- if include "switch.workosApiKeyRequired" . }}
- name: WORKOS_API_KEY
  valueFrom:
    secretKeyRef:
      name: {{ include "switch.secretName" . }}
      key: WORKOS_API_KEY
{{- end }}
{{- with include "switch.workosClientId" . }}
- name: WORKOS_CLIENT_ID
  value: {{ . | quote }}
{{- end }}
{{- end }}

{{/*
Validate and render a switchCore.skills.* integer limit without Go float64
scientific notation. Refuses non-numeric strings (e.g. "10m", "abc"),
fractional floats, and values below `min`.
*/}}
{{- define "switch.skillLimitInt" -}}
{{- $v := .value -}}
{{- $name := .name -}}
{{- $min := int64 .min -}}
{{- if kindIs "string" $v -}}
  {{- if not (regexMatch "^[0-9]+$" $v) -}}
    {{- fail (printf "%s must be a plain integer (got %q)" $name $v) -}}
  {{- end -}}
{{- else if not (or (kindIs "int" $v) (kindIs "int64" $v) (kindIs "float64" $v)) -}}
  {{- fail (printf "%s must be an integer (got %T)" $name $v) -}}
{{- end -}}
{{- $n := int64 $v -}}
{{- if and (kindIs "float64" $v) (ne (float64 $n) $v) -}}
  {{- fail (printf "%s must be a whole integer (got %v)" $name $v) -}}
{{- end -}}
{{- if lt $n $min -}}
  {{- fail (printf "%s must be at least %d (got %d)" $name $min $n) -}}
{{- end -}}
{{- printf "%d" $n -}}
{{- end }}

{{/*
Proxy body size (e.g. "26m") derived from switchCore.skills.uploadMaxBytes:
ceil(uploadMaxBytes / 1 MiB) + 1 MiB for multipart framing.
*/}}
{{- define "switch.skillsProxyBodySize" -}}
{{- $skills := .Values.switchCore.skills | default dict -}}
{{- $raw := $skills.uploadMaxBytes | default 26214400 -}}
{{- $bytes := int64 (include "switch.skillLimitInt" (dict "name" "switchCore.skills.uploadMaxBytes" "value" $raw "min" 1)) -}}
{{- $mib := add (div (add $bytes 1048575) 1048576) 1 -}}
{{- printf "%dm" $mib -}}
{{- end }}
