# Switch Helm chart

Deploys Switch into a Kubernetes cluster: switch-core (the API and all bridge
adapters), the gateway dashboard, and Postgres.

```bash
helm install switch oci://ghcr.io/<owner>/charts/switch --version <version> -f my-values.yaml
```

Everything is configured through `values.yaml`, which is commented per value —
read it as the reference. This page covers the two things that are not obvious
from a values file: **what has to be reachable from where**, and the operational
constraints you cannot configure away.

For backup and restore, see [`BACKUP.md`](BACKUP.md).

---

## What has to be reachable, and from where

Switch has three network surfaces, and they have genuinely different exposure
requirements. Getting this wrong is the most common deployment problem, because
two of the three fail *silently* — the pods are healthy and the dashboard works.

| Surface | Port | Who must reach it | Consequence if unreachable |
| --- | --- | --- | --- |
| Gateway dashboard | 3000 | Your operators | You cannot administer Switch |
| Agent API + MCP | 8000 | Agents, wherever they run | Remote agents cannot connect; local ones are fine |
| Teams bridge listener | 3978 | **Microsoft, from the public internet** | The Teams bridge half-works, silently |
| Collaboration callbacks | 8081 | Your Mattermost server | Cards still show buttons and every press fails |

**Only the Teams listener requires public internet exposure**, and only if you
run a Microsoft Teams bridge. Slack, Discord and Telegram connect *outbound*
over a WebSocket and need no ingress at all.

Mattermost is outbound for everything it receives, but not for what it sends
back: a button press is delivered by the Mattermost server over HTTP, to an
address Switch hands it when it draws the card. So it needs port 8081 reachable
from Mattermost — usually a cluster-internal Service port and nothing public.
Set `switchCore.collaborationCallback.enabled` and `helm install` prints the
address to configure on the bridge. The Mattermost server needs that address
on its `ServiceSettings.AllowedUntrustedInternalConnections`, or it refuses to
call it as a private host.

A bridge with no `callback_base_url` draws no buttons and its requests are
answered by typing, which is a reduced service and says so in the logs. A
bridge with an address the Mattermost server cannot reach is the failure this
port exists to prevent: the buttons are still drawn, and every press fails.

If your agents all run inside the cluster or on operator machines that can reach
it privately, nothing here needs to be on the public internet.

### The agent API

Port 8000 serves the agent bridge, MCP, and OAuth/MCP discovery. Expose it as
widely as your agents live and no wider — a VPN or private load balancer is
fine, and is the better default. `ingress.agentApiPaths` lists the prefixes
routed there.

Note it is Bearer-token authenticated, not unauthenticated, but it is still the
control plane: agents post messages and read room context through it.

### The Teams bridge listener

Unlike every other bridge, Teams pushes to you. Microsoft calls two paths —
`/api/messages` (Bot Framework activities) and `/api/teams/notifications` (Graph
change notifications) — and the adapter serves them from its own HTTP server on
port 3978, separate from the API on 8000.

That means:

- The address must resolve in **public DNS**. Tailscale, a VPN or an
  internal-only load balancer will not do; Microsoft's servers are on the
  internet.
- It must be **HTTPS with a certificate Microsoft trusts**. Graph answers a new
  subscription by calling your notification URL and expecting the validation
  token echoed back within 10 seconds, so a self-signed cert, a redirect or an
  auth proxy in front all fail the handshake.
- Those two paths are unauthenticated *at the network layer* by necessity — the
  adapter authenticates each request itself (Bot Connector JWT, and the
  `clientState` shared secret respectively). Do not put an auth proxy in front.

Because it is only two paths, you do not have to expose anything else. Set
`switchCore.teamsBridge.ingress.mode=dedicated` and the chart renders a second
Ingress carrying just those paths on their own hostname, leaving the gateway and
agent API wherever you put them:

```yaml
switchCore:
  teamsBridge:
    enabled: true
    ingress:
      mode: dedicated
      className: nginx
      host: teams.switch.example.com
      annotations:
        cert-manager.io/cluster-issuer: letsencrypt-prod
      tls:
        enabled: true
        secretName: switch-teams-tls
```

The other modes are `shared` (add the paths to the chart's managed Ingress, so
Teams shares the gateway's hostname) and `external` (you route them yourself —
see [`samples/ingress.example.yaml`](samples/ingress.example.yaml)).

**Enabling the bridge without choosing a mode is a render-time error.**
Publishing the port with nothing routing to it produces a bridge that creates
channels and posts messages while receiving nothing back, which is a failure you
would otherwise discover days later. The chart refuses instead.

Note the dedicated Ingress takes its annotations only from
`teamsBridge.ingress.annotations`; the top-level `ingress.annotations` are not
merged in, so anything org-wide has to be repeated there.

After install, `helm test` runs Graph's validation handshake against the Service
to prove the listener is bound and published. **It fails until a Teams bridge is
registered** — the chart opens the port, but only a configured bridge puts a
listener behind it — so keep it out of any automated gate that reads a failure
as broken. And it runs *inside* the cluster, so it cannot tell you whether
Microsoft can reach you. Check that from outside:

```bash
curl -i "https://teams.switch.example.com/api/teams/notifications?validationToken=ping"
```

Expect `200` with `ping` echoed back as `text/plain`. A timeout means it is not
public; a 404 means the path is missing or aimed at port 8000.

Full walkthrough, including the Azure side:
[`docs/old/bridges/TEAMS_SETUP.md`](../../../../docs/old/bridges/TEAMS_SETUP.md).

### Network policies

With `networkPolicy.enabled` (the default), the in-cluster Postgres admits only
this release's switch-core and migration Jobs, on 5432. Nothing
else in the namespace or the cluster can open a connection to it.

switch-core and the gateway are reached from outside the cluster,
through an ingress controller or load balancer the chart cannot name. They get
a policy once you name it in `networkPolicy.ingressFrom` (NetworkPolicyPeer
entries: your ingress controller's pods, a load balancer's address ranges, and
wherever agents connect from). Each then admits those peers on the ports it
serves, plus the release's own pods that call it, and nothing else. Without
`ingressFrom` they get no policy. A policy admitting everyone would only widen a
stricter policy of your own in the namespace.

Policies need a CNI that enforces them. Without one they are accepted and
ignored. The decision service and the Signal daemon have their own
(`decision.networkPolicy`, `signal.networkPolicy`).

---

## Pods run unprivileged

Every pod runs as a non-root user: the one its image runs as. switch-core runs
as 10001, the gateway's nginx as 101, Postgres as 70 (the Alpine image's
`postgres`) and the optional Signal daemon as 10001. Every pod also has privilege escalation off, every capability
dropped, the runtime's default seccomp profile and a read-only root
filesystem, with emptyDirs where the process writes. No pod mounts a
ServiceAccount token: nothing in the chart calls the Kubernetes API. Workload
identity and the Teams app's federated credential mount tokens of their own.

The optional decision service's model server is the exception. It has
privilege escalation off and every capability dropped, but its root
filesystem stays writable, and llama.cpp's upstream image runs as root.

Postgres needs no step on upgrade. A volume an earlier release started as
root already belongs to the `postgres` user. If you point
`postgresql.image` at the Debian image, set `postgresql.podSecurityContext`'s
user, group and fsGroup to 999. Each component's `podSecurityContext` and
`securityContext` can be overridden. On a platform that assigns its own user
ids (OpenShift), remove `runAsUser`, `runAsGroup` and `fsGroup`.

---

## Ingress modes

`ingress.mode` controls the main web Ingress:

- **`existing`** (default) — the chart renders no Ingress. Wire the Services up
  with your own manifest; [`samples/ingress.example.yaml`](samples/ingress.example.yaml)
  is copy-pasteable.
- **`managed`** — the chart renders one path-routed Ingress on `ingress.host`:
  `agentApiPaths` to switch-core, everything else to the gateway SPA — or, with
  `gateway.enabled: false`, everything to switch-core, which serves the
  dashboard itself. That drops the separate gateway Deployment.

`switchCore.teamsBridge.ingress.mode` is independent of this — `dedicated` works
under either.

TLS is yours to arrange. `ingress.tls.enabled` renders a `spec.tls` stanza;
supply `secretName`, or add a cert-manager annotation and let it create the
Secret. If your controller configures TLS by annotation instead (AWS ALB, for
example), leave `tls.enabled` false and annotate.

---

## Upgrading from a release that deployed Mattermost

The chart no longer deploys Mattermost or its setup Job. Upgrading removes the
Mattermost Deployment and Service but leaves its data in place:

- The `mattermost` database stays in Postgres; nothing drops it.
- The `<release>-mattermost-data` volume is kept: `helm upgrade` finds it and
  re-renders it annotated `helm.sh/resource-policy: keep`, so no later upgrade
  or uninstall deletes it. Tools that render without cluster access
  (`helm template`, Argo CD, Flux) cannot find it: set
  `retainMattermostData: true` (and `retainedMattermostDataSize` to the old
  `mattermost.persistence.size`) so they keep it too.

Back both up before upgrading (see [`BACKUP.md`](BACKUP.md)). Once you no
longer want them:

```bash
kubectl delete pvc <release>-mattermost-data
kubectl exec <release>-postgresql-0 -- psql -U postgres -c 'DROP DATABASE mattermost;'   # managed mode; on an external DB, drop it there
```

On first boot switch-core retires the bridge the setup Job registered: it stops
being the default, and each of its rooms moves to Switch Console with its owner
or creator and the people whose Mattermost account there is linked to them. A
room created afterwards with no bridge named is a Switch Console chat unless
you set another default bridge. A Mattermost server you connected yourself is
left alone. Console chat is always on: `agent_chats` and `group_chats` no
longer need to be listed in `featureFlags.enabled`, and may stay listed.

`secrets.mattermostAdminPassword` and `mattermostUserPassword` are gone; remove
them from your values. A `secrets.existingSecret` may drop its `MATTERMOST_*`
keys.

## Constraints you cannot configure away

**switch-core can run more than one replica.** `switchCore.replicaCount` sets
how many. Shared state lives in the database: replicas signal each other through
Postgres notifications, and each bridge's listener and outbound relay and each
command reader is owned by one replica at a time through a lease. That includes the shared Discord gateway connection of the
distributed Discord app, whose Discord bridges run beside it on the same
replica, and each Teams bridge's Graph subscriptions, which only the replica
holding the bridge makes and renews. Any replica can hold any client's
connection, and a platform webhook can reach any replica.

One replica upgrades with `Recreate`, so an upgrade has a brief outage. More
than one rolls (`switchCore.rollingUpdate`, one extra pod at a time by
default) and gets a PodDisruptionBudget (`switchCore.podDisruptionBudget`) and
a soft spread across nodes (`switchCore.topologySpread`). On SIGTERM a pod
hands its owned work to the others before it stops, inside
`switchCore.terminationGracePeriodSeconds`.

**Bridges are created at runtime, not in values.** You register a collaboration
bridge in the gateway dashboard, with its credentials, after the chart is
installed. That is why `switchCore.teamsBridge.enabled` exists at all: the chart
cannot see your bridges, so it cannot infer that you need port 3978 published.

**A bridge that fails to start is dropped, not retried.** It is restarted when
switch-core restarts. If a bridge is missing after a configuration change,
restart the deployment.

## Upgrading a server with a long message history

An upgrade's migrations run before the new pods serve: in the pre-upgrade Job
(`switchCore.migrations.preUpgradeJob`), or in switch-core at boot. With more
than one replica the old pods keep serving while they run, so a migration that
locks a table pauses everything that writes to it.

One migration an upgrade can still run locks `messages` that way, so every
send waits until it finishes:

- **From before Switch 0.31.0:** revision `d8b4f2a6c1e9` adds a column to
  `messages` and a unique index on it, so the index can't be built ahead. The
  column starts empty, so the pause is one read of the whole table, not a full
  index build. Plan the upgrade for a quiet time.

---

## Secrets

Either let the chart manage them — set the values under `secrets:` and it
renders `<release>-secrets` — or set `secrets.existingSecret` to the name of a
Secret you produced yourself (External Secrets Operator, sealed-secrets, …). The
required keys are listed above the `secrets:` block in `values.yaml`.

Bridge credentials are **not** among them. Those are entered in the gateway and
stored in the database.

## Avatars from outside services

An agent with no icon of its own is drawn by api.dicebear.com with its name as
the seed, and a person relayed from another platform by ui-avatars.com with their
name in the URL, so the services see the name. Slack and Discord fetch the image
on their own servers and serve their copy, Teams draws it inside each card (some
Teams clients may load it from the service directly), the Mattermost bridge
fetches it from switch-core, and Switch Console loads it on each user's machine.
To send no such URL:

```yaml
switchCore:
  thirdPartyAvatars:
    enabled: false
```

Each platform then shows its own default icon (Slack the app's icon, Discord its
default avatar, Teams no image; a Mattermost bot keeps the image it already has),
icons already stored on those services are withheld too, and new agents get no
generated icon. Setting an icon on one of those services is refused with the
reason. Switch Console asks the server and stops drawing them for its agents. An
icon an owner set on any other host is unaffected.

## Follow the conversation

A person's message that names nobody can still reach an agent: a reply in a
thread the agent owns, their next channel message in an exchange with the agent
that nobody else interrupted, or any message in a room whose assigned agent it
is.
People turn the follow-ups off per room with `!follow-ups off`.

```yaml
switchCore:
  followTheConversation:
    windowSeconds: 300
```

The chart sets `FOLLOW_THE_CONVERSATION_WINDOW_SECONDS` from `windowSeconds`
(1 to 3600 seconds). A channel exchange counts only while every gap in it, from
a person's request to the agent's answer and from that answer to their next
message, is within the window; after a break, people mention the agent again.

## Service connections

Two settings change the catalog services that people connect on this server.
Both are empty by default, and the chart sets each variable only when you give
it a value.

```yaml
switchCore:
  # DISABLED_SERVICES: turn a service off, with the reason people see.
  disabledServices:
    datadog: "Not offered on this server."
  # SERVICE_ACCESS_PROFILES: ask a service for less access.
  serviceAccessProfiles:
    google-workspace: drive-file
```

- `disabledServices`: people cannot connect, grant or issue a turned-off
  service, but they can disconnect it.
- `serviceAccessProfiles`: only `google-workspace` has a profile now.
  `drive-file` asks for `drive.file` in place of Google's restricted `drive`
  and `drive.readonly` scopes, so an External Google app needs no yearly
  security assessment. Agents then cannot search Drive or read uploaded files.
  If you change it, people must reconnect Google Workspace.

An unknown service or profile stops switch-core at startup.

Two more settings change how people connect a connector. The chart sets
`SERVICE_SIGN_IN_REDIRECT` only when its map is not empty, and
`ALLOW_NON_EXPIRING_KEYS` only when it is `true`.

```yaml
switchCore:
  # SERVICE_SIGN_IN_REDIRECT: where a connector's sign-ins come back.
  serviceSignInRedirect:
    atlassian: core
  # ALLOW_NON_EXPIRING_KEYS: offer pasted keys that never expire.
  allowNonExpiringKeys: true
```

- `serviceSignInRedirect`: where sign-ins from Switch Console come back, for
  a connector that can come back either way. Unset, it comes back the first
  way the service's entry lists: `loopback` for Atlassian, Datadog, Notion,
  Sentry and the other connectors Console signed in alone before, `core` for
  Linear where `GATEWAY_PUBLIC_URL` is set. `loopback` is Switch Console on
  the person's computer. `core` is
  `<GATEWAY_PUBLIC_URL>/gateway/service-connections/<service>/flows/callback`,
  which an Atlassian, Pendo or Datadog admin must allow first. Sign-ins
  started in the dashboard always come back to `core`. A service or way the
  catalog does not list stops switch-core at startup.
- Restart all replicas together to change `serviceSignInRedirect`. With more
  than one replica, a chart upgrade is a rolling update. Upgrade with
  `switchCore.replicaCount: 0`, then upgrade again with your count. Otherwise
  people may have to reconnect more than once.
- `allowNonExpiringKeys`: off by default. On, a connector that takes a pasted
  credential also offers one that never expires, such as an API key, and hands
  it to agents. Such a key can only be revoked at the vendor: disconnecting it
  or removing a grant forgets it in Switch but leaves it working.

The OAuth apps that the operator registers at a vendor can also come from an
existing Secret with `client.json` (`{"client_id", "client_secret"}`), in
place of the dashboard's Connectors page:

```yaml
switchCore:
  airtableClientSecret: switch-airtable-client         # AIRTABLE_CLIENT_CONFIG_PATH
  gitlabClientSecret: switch-gitlab-client             # GITLAB_CLIENT_CONFIG_PATH
  asanaClientSecret: switch-asana-client               # ASANA_CLIENT_CONFIG_PATH
  googleWorkspaceClientSecret: switch-google-client    # GOOGLE_WORKSPACE_CLIENT_CONFIG_PATH
  salesforceClientSecret: switch-salesforce-client     # SALESFORCE_CLIENT_CONFIG_PATH
```

A value set here wins over an app saved in the dashboard. A Secret that is
named but missing stops switch-core from starting.

## Auto-route and the decision service

A room with auto-route on asks a decision service who should answer a message
that names nobody and that no follow-up rule delivered. The chart can run that service itself:

```yaml
decision:
  enabled: true
  nodeSelector:
    nvidia.com/gpu.present: "true"   # whatever labels your GPU nodes carry
```

With `decision.enabled` the chart renders one Deployment (the `decision`
container, plus the `model-server` sidecar serving the model), a ClusterIP
Service on port 8230, a PVC the weights are downloaded into at first start, a
ServiceAccount, a NetworkPolicy that admits only this release's switch-core
pods to port 8230, and a Secret holding the service's bearer token. It sets
`DECISION_ENDPOINT_URL` on switch-core to the Service, so every workspace's
Decision routing settings in Switch Console show it as the server default with
no further setup.

- **The service token.** The decision service requires a bearer token on
  everything but `/health` (`DECISION_SERVICE_TOKEN`), and switch-core sends it
  (`DECISION_API_KEY`). The model server beside it, which listens on the pod's
  IP for its probes, requires the same token (`LLAMA_API_KEY` for llama.cpp,
  `STRANDS_API_KEY` for Strands), and the decision container sends it
  (`MODEL_SERVER_TOKEN`). So another pod in the cluster gets 401 from either
  port even where the NetworkPolicy isn't enforced; only `/health` answers
  without it. The chart generates it into the Secret
  `<release>-decision-token` on the first install, and reads it back with
  `lookup` on every upgrade, so it stays the same. `helm template` can't read
  the cluster, so it renders a new value each time; that is expected, and only
  matters if you apply its output directly (do it with
  `decision.token.existingSecret` then). To manage the token yourself, put it
  in a Secret of your own and name it in `decision.token.existingSecret` (the
  entry `decision.token.existingSecretKey`, `token` by default); the chart then
  renders no Secret. Rotating it: change the Secret's value and restart both
  the decision and switch-core pods.

- **The model.** `decision.modelServer.kind` picks the model server:
  - `strands` (default): **Strands Decider 4B** (the E4B checkpoint) on its own
    server image, `switch-decision-strands`, which the release builds and pins
    like the chart's other first-party images. On one NVIDIA L4 it scored
    92/100 on our routing scenarios with 2 wrong picks, at 0.27 s median.
  - `llamacpp`: **Qwen3.5-4B** (4-bit) on llama.cpp's CUDA server: 88/100 with
    9 wrong picks, at 0.16 s median, in a smaller footprint (8 GiB of RAM).

  The decision service's backend and model name follow the kind
  (`systemone` and `strands-decider-E4B`, or `llamacpp` and
  `qwen3.5-4b-q4_k_m`); `decision.backend` and `decision.model` override them.
  Each kind's image, arguments, probes and resources are under
  `decision.modelServer.strands` or `decision.modelServer.llamacpp`.
- **GPU and memory.** Either model server requests `nvidia.com/gpu: 1`, so the
  cluster needs the NVIDIA device plugin and a GPU node. The pod tolerates the
  usual `nvidia.com/gpu` taint; set `decision.nodeSelector` (and
  `decision.tolerations`) for your nodes. Strands Decider 4B also requests
  24Gi of memory to load its 16 GB of bf16 weights, so give it a node with
  32 GiB (an AWS g6.2xlarge, one L4). The image needs an NVIDIA driver for
  CUDA 13.0 (580 or later).
- **Weights and the first start.** Nothing is baked into an image. Strands
  Decider downloads its checkpoint and base model (about 17 GB) from Hugging
  Face into the PVC (`decision.persistence.size`, 40Gi) on its first start,
  then loads them; the port opens only once the model is loaded. Its startup
  probe allows 30 minutes (`decision.modelServer.strands.startupProbe`), and
  the decision service reports not ready until then. Later starts only load
  the weights, a few minutes. For Qwen, an init container downloads the GGUF
  file (`decision.modelServer.llamacpp.model`: URL, file name, SHA-256) first.
  `decision.modelServer.hfTokenSecret` names a Secret with a Hugging Face
  token, for a gated checkpoint or higher Hub rate limits.
- **Pinned weights.** Every model is downloaded at a fixed Hugging Face
  commit, so a new push upstream changes nothing that runs:
  - Qwen's URL names a commit (`…/resolve/<commit>/…`), and the init container
    checks the file's SHA-256 (`model.sha256`). A file already on the volume
    that fails the check is deleted and downloaded again; a fresh download
    that fails it is deleted before the init container exits non-zero, so the
    next start downloads it again rather than failing on every restart.
  - Strands Decider's checkpoint is downloaded at
    `decision.modelServer.strands.revision` and its base model at
    `baseRevision` (`STRANDS_REVISION`, `STRANDS_BASE_REVISION`). The base
    revision must be the one the checkpoint records in its `provenance.json`,
    the one it was trained on; the server refuses to start otherwise.

  To move to a newer model, set the URL, file and SHA-256 together (or both
  Strands revisions), from the model's Hugging Face page.
- **Licence.** Strands Decider is Apache-2.0, but its 4B checkpoint is built on
  Google's Gemma 4 (`google/gemma-4-E4B-it`), whose terms apply to anyone
  deploying it. The chart downloads the weights at deploy time from Hugging
  Face; Switch does not redistribute them. Choose `llamacpp` if those terms
  don't suit you.
- **Haiku on Bedrock.** `decision.bedrock.enabled` lets workspaces choose Claude
  Haiku on Amazon Bedrock (`DECISION_BEDROCK_ENABLED` on the service and on
  switch-core). The service calls Bedrock with the pod's credentials: give it
  a role through `decision.serviceAccount.annotations` (on EKS,
  `eks.amazonaws.com/role-arn` for an IAM role allowing `bedrock:InvokeModel`
  on Haiku). Without a GPU, set `decision.modelServer.enabled: false` and
  `decision.backend` to `anthropic` or `bedrock`.
- **Logs.** The decision service logs the way switch-core does, with no
  settings of its own: `switchCore.logging` sets its format (`json` for a log
  pipeline), root level and environment, its service name is
  `switch-decision`, and every line carries the pod's name. With
  `switchCore.observability.otlpEndpoint` set it also gets the endpoint,
  `deploymentId`, `logs`, `timeoutSeconds` and the OTLP headers from the
  chart's Secret, so with `logs: true` it ships its log records to the same
  collector. It sends no metrics: switch-core measures every decision itself.
  With no endpoint, no `OTLP_*` variable is set and nothing leaves the pod.
- **Other settings.** `decision.env` passes anything else in the service's
  environment (`DECISION_TIMEOUT_S`, `DECISION_HISTORY_LIMIT`, …). It comes
  last, so an entry there also replaces any of the variables above.
- **The NetworkPolicy** needs a CNI that enforces it; where none does, the
  token still keeps other pods from asking for decisions or using the model
  (they can read `/health`). It stays on by
  default as a second layer; turn it off with
  `decision.networkPolicy.enabled: false`.

To use a decision service run elsewhere instead, leave `decision.enabled` off
and set `switchCore.decision.endpointUrl`. Every workspace uses the model
that service is configured with. If that service requires a token, put it in a Secret and
name it in `switchCore.decision.apiKey.existingSecret` (key
`existingSecretKey`, default `token`); switch-core sends it as
`DECISION_API_KEY`. Setting both `decision.enabled` and an endpoint is refused
at render time. With neither,
auto-route is unavailable until a workspace admin sets up a backend in Switch
Console. `switchCore.decision.timeoutSeconds` sets `DECISION_TIMEOUT_SECONDS`
(empty keeps switch-core's default of 7 s, which sits above the decision
service's 6 s deadline; keep it there). `switchCore.decision.breakerFailures`
and `breakerCooloffSeconds` set `DECISION_BREAKER_FAILURES` and
`DECISION_BREAKER_COOLOFF_S`, the breaker each switch-core pod opens after
that many decisions in a row fail (defaults 5 and 300 s). To turn auto-route
off for the whole server during an incident, run `switch-auto-route off` in a
switch-core pod; see `docs/old/decision-routing.md`.

## Signal and its daemon

Signal has no bot API. Switch reaches it through signal-cli, a program that
acts as a linked device of a Signal account, the way Signal Desktop does. The
official Signal app is one signal-cli daemon per server, holding every
workspace's linked account. The chart can run it:

```yaml
signal:
  enabled: true
switchCore:
  featureFlags:
    enabled: ["signal_messaging"]   # plus any flags you already list
```

With `signal.enabled` the chart renders one Deployment of the
`switch-signal-cli` image, a ClusterIP Service on port 8080, a PVC for its
data, a NetworkPolicy that admits only this release's switch-core pods, and a
Secret holding its token. It sets `SIGNAL_DAEMON_URL` and
`SIGNAL_DAEMON_SECRET` on switch-core, which points the official Signal app
at the daemon.

Signal is offered only with the `signal_messaging` feature flag in
`switchCore.featureFlags.enabled` as well. The chart doesn't add it: without
it the daemon runs, and no workspace sees Signal at all, neither the official
app nor a daemon of its own. That lets you start the daemon before you offer
Signal; switch-core logs a warning at startup until you do.

- **The image.** signal-cli's JVM build, unmodified, runs on a Java 25
  runtime (Eclipse Temurin) on 127.0.0.1 inside the pod, and Caddy in front
  of it on 8080 is the only way in. The release builds the image and pins it
  by digest like the chart's other first-party images. It ships signal-cli's
  GPL-3.0 and libsignal's AGPL-3.0 texts under `/usr/share/licenses`, with a
  `SOURCES` file naming the exact source of each, and the Java runtime's
  under `/opt/java/openjdk/legal`.
- **The token.** The proxy refuses every request without
  `Authorization: Bearer <token>` (`SIGNAL_CLI_TOKEN`), except `/healthz`,
  for the probes, which asks signal-cli only whether it is up; switch-core
  sends it (`SIGNAL_DAEMON_SECRET`). It is the daemon's whole access control: whoever
  holds it can read and send as every linked account. The chart generates it
  into the Secret `<release>-signal-token` on the first install, and reads it
  back with `lookup` on every upgrade, so it stays the same. `helm template`
  renders a new value each time; apply its output directly only with
  `signal.token.existingSecret`. To manage the token yourself, put 32 or more
  letters, digits and `. _ ~ + / -` in a Secret of your own and name it in
  `signal.token.existingSecret` (entry `signal.token.existingSecretKey`,
  `token` by default); the chart then renders no Secret. Rotating it: change
  the Secret and restart both the signal and switch-core pods.
- **One replica, always.** The volume holds each linked account's keys, and
  a second pod would be a second copy of the same linked device, so the
  Deployment runs one pod and upgrades with `Recreate`: Signal is unavailable
  for the minute the pod restarts, and messages wait on Signal's servers
  meanwhile.
- **The probes** ask `/healthz`, which signal-cli answers once it has loaded
  every account and is listening. Loading takes longer the more accounts it
  holds, so the startup probe allows five minutes before the liveness probe
  counts; after that, a daemon that stops answering for a minute is
  restarted. A daemon with many accounts may need longer: raise
  `signal.startupProbe.failureThreshold` (60 tries, 5 seconds apart).
- **The volume** (`signal.persistence`, 5Gi) holds every linked account's
  keys, sessions and contacts, and downloaded attachments, which are deleted an
  hour after download. It carries `helm.sh/resource-policy: keep`, so
  uninstalling the release leaves it; deleting it unlinks every workspace,
  and each has to link its phone again. signal-cli keeps the keys in plain
  files, so give it a storage class that encrypts at rest. Don't back it up:
  a backup is a second copy of every key, and a restored one is stale. The
  claim is labelled `velero.io/exclude-from-backup` and the pod annotated
  `backup.velero.io/backup-volumes-excludes: data`, so a Velero backup of
  the namespace leaves it out; see [BACKUP.md](BACKUP.md).
- **amd64 only.** libsignal, which signal-cli bundles, ships no Linux arm64
  library. `signal.nodeSelector` is `kubernetes.io/arch: amd64` by default.
  Any x86_64 CPU will do.
- **Pods run unprivileged.** The pod runs as the image's user, 10001, with a
  read-only root filesystem, emptyDir `/tmp`, every capability dropped and no
  ServiceAccount token, like the rest of the chart. `fsGroup` gives it the
  volume. libsignal and SQLite unpack their native libraries (about 220 MB)
  into `/tmp` at start, so it needs to allow executables; an emptyDir does.
- **The NetworkPolicy** needs a CNI that enforces it; where none does, the
  token still keeps other pods out. Egress stays open: signal-cli connects to
  Signal's servers. Turn the policy off with
  `signal.networkPolicy.enabled: false`.

To use a daemon run elsewhere instead (the same image, run by you), leave
`signal.enabled` off and set `switchCore.signal.daemonUrl` to its address and
`switchCore.signal.daemonSecret.existingSecret` to a Secret holding its token
(key `existingSecretKey`, default `token`). Set both or neither. Setting
`signal.enabled` and either of them is refused at render time. With neither,
the official Signal app is not offered, and a workspace can still connect a
daemon of its own. Either way, Signal needs `signal_messaging` in
`switchCore.featureFlags.enabled`.

The pre-upgrade migration Job gets neither setting: it runs before the
release's objects exist, so on the upgrade that turns `signal.enabled` on the
token Secret is not there yet, and migrating needs no daemon.

## Plug-ins run elsewhere

A plug-in whose services run outside this chart, say another release in the
namespace, is declared with `plugins.declared`: each entry is its whole
manifest (slug, name and the parts it has, agents' instructions written in)
and, for one with items, `secret` naming the existing Secret and key holding
the secret its store shares with Switch. switch-core installs each in every
workspace (`SWITCH_PLUGINS`, the secret in `SWITCH_PLUGIN_SECRET_<SLUG>`),
and nobody can change or remove it from the dashboard. `plugins.ingressFrom`
lists the NetworkPolicy peers, such as that release's pods, admitted to
switch-core's API port for its stores' change notices and its web apps'
`/gateway` calls.

## Creation quotas

switch-core limits how much one person and one workspace may create. Each
limit has a default, and `switchCore.quotas` raises or lowers it for this
server:

```yaml
switchCore:
  quotas:
    agentsPerUser: 200            # default 100
    agentsPerWorkspace: 1000      # default 500
    subagentsPerAgent: 200        # default 100
    roomsPerWorkspace: 10000      # default 5000
    roomsPerUserPerHour: 200      # default 100
    apiKeysPerUser: 100           # default 50
    controllersPerUser: 40        # default 20
    enrollmentCodesPerUser: 20    # default 10
```

Set only the ones to change; an empty or missing one keeps the default. Each
is a whole number of at least 1, and switch-core refuses to start on anything
else. A request past a quota is refused with a sentence naming the setting
(`QUOTA_AGENTS_PER_WORKSPACE`, and so on); lowering one below what already
exists removes nothing. Operators are exempt. The chart refuses a key under
`quotas` that is not one of these.

## Agent management

Managed agents, and the agent controllers that run them on users' machines, are
always on. The chart requires the secret that signs controllers' access tokens:

```yaml
secrets:
  controllerTokenSecret: "<openssl rand -hex 32>"
```

With `secrets.existingSecret`, put the token secret in that Secret as
`CONTROLLER_TOKEN_SECRET` instead. The chart sets `CONTROLLER_TOKEN_SECRET` and
`CONTROLLER_STATUS_INTERVAL_SECONDS` on switch-core and its migration Job.
Controllers enroll and connect under `/v1`, which `ingress.agentApiPaths` routes
to switch-core by default.

The `agent_management` feature flag is no longer needed; switch-core still
accepts it. The chart ignores `switchCore.agentManagement.enabled`. switch-core
refuses to start with `AGENT_MANAGEMENT_ENABLED=true`: remove it.

A deployment that set these variables with `kubectl set env` should remove them
before the first upgrade that renders them (`kubectl set env deployment/<release>-switch-core
AGENT_MANAGEMENT_ENABLED- CONTROLLER_TOKEN_SECRET-`). Otherwise Helm merges its
`valueFrom` into the live `value` and the API server rejects the Deployment.

### Controller updates

`switchCore.controllerRelease` names the agent controller release switch-core
tells every controller to run (cloud machines, and `switch-agent-controller`
on SSH hosts and laptops; Switch Console's own controller updates with Console):

```yaml
switchCore:
  controllerRelease:
    version: "0.31.0"
    url: "https://github.com/sandbox-quantum/switch/releases/download/switch-agent-controller-v0.31.0/switch-agent-controller-0.31.0.tgz"
    sha256: "<sha256 of that file>"
```

A controller running another version downloads the package, refuses it unless
its SHA-256 matches, and installs it and restarts once none of its agents has a
session running. The chart published with a Switch release has these filled in
with that release's controller package, so upgrading Switch upgrades the
controllers too. Set all three or none (the chart refuses to render otherwise);
with none, controllers are told nothing and keep their version. Controllers
refuse an older version than the one they run (old releases stay validly
signed), so pointing the values back at an earlier package doesn't roll them
back: that is done on each machine, by installing the older release there.

**Name a release on the line your devices are on.** A version is on the stable
line (`0.33.4`) or the development line (`0.33.4-dev.1002.ga99bd0c`, with a
`-` after `x.y.z`). switch-core names the release only to devices on its line:
a device on the other line is told nothing, keeps its version and shows
"Different release line" on its device page. A device's version is on the
Devices page. Moving a device to the other line means reinstalling it there.

**Rolling out the line rule.** Pods from before it still name a release across
the line, and controllers from before it don't check the line themselves. A
development build installed across the line can be older code that doesn't
start, leaving the device offline. So in the upgrade that brings the rule in,
and until its old pods have drained:

- keep `controllerRelease` empty, or on the line your self-updating devices
  are already on; don't move it to the other line in that upgrade;
- with devices on both lines, keep it empty for the rollout (no device updates
  meanwhile), and set it again afterwards.

Once every pod has the rule, a release on either line is safe: each pod
withholds it from devices on the other line. Before upgrading, look on the
Devices page for devices on the other line from the release you name (a stable
version on a server that names development builds, or the reverse): from this
upgrade on they stop updating until reinstalled, so tell their owners or
reinstall them first.

**Switch Console's standard install.** With a release named in
`switchCore.controllerRelease`, Switch Console installs that release on the SSH
hosts it sets up, as a controller that updates itself from here on, instead of
carrying its own controller there. A published chart already names its own
release, built from the same commit and so with the start guard: the standard
install is on as soon as you upgrade, with nothing to name. The only way to
turn it off is to clear `controllerRelease`, which also stops updates for every
self-updating device. With no release named, Console installs as before. A host
with no route to the release URL, without systemd or npm, or not on Linux falls
back to Console's controller, and Console says why. If you set your own
release, name one that has the start guard, so these hosts get back on their
own from a later release that doesn't start.

## Hosted agents

Hosted agents give each person a box on a shared cluster. switch-core runs
them only when the hosted controller config (`hostedControllerSecret`) carries
the box operator's `provisioner_token`: that is what says a box cluster is set
up. Without it, hosted agents are off, whatever else is set, and switch-core
starts as usual. `hostedBoxProvisioning` is no longer read; it is kept so
values that set it still render.

```yaml
switchCore:
  hostedControllerSecret: switch-hosted-controller   # with provisioner_token
  hostedLaunchCapacity: 20
  hostedProvisionsPerMinute: 5       # optional; switch-core's default is 5
  hostedBoxCeiling: 50               # optional; switch-core's default is 50
  hostedPoolSize: 10                 # optional; the warm pool, default 0 (none)
  hostedLaunchCapacityPerWorkspace: 0  # optional; 0 (the default) is no limit
  hostedBoxesPerPerson: 3            # optional; switch-core's default is 3
  visibilityKeyedIdKeySecret: switch-visibility-key          # key: keyed-id.key
  visibilityOperatorsSecret: switch-visibility-operators     # key: operators.json
  featureFlags:
    enabled: ["agent_management", "hosted_agents"]
```

- **A server with a box cluster also needs** `hostedLaunchCapacity` above 0,
  `visibilityKeyedIdKeySecret`, and the `hosted_agents` and `agent_management`
  feature flags (with `secrets.controllerTokenSecret`, as above): without the
  others no box is ever made, and without the keyed-id key the Hosted area and
  the box operator's restart and drain actions can't work.
- **The warm pool** (`hostedPoolSize`, 0 by default) keeps that many boxes
  made ahead, so a new person's first start takes one rather than waiting for
  a box to be made. It's passed only with `hostedControllerSecret` set, and
  switch-core makes pool boxes only with a box cluster. Spare boxes count towards `hostedLaunchCapacity` and
  `hostedBoxCeiling` (50 when empty), and the chart refuses to render unless
  each is at least the pool plus 2, which switch-core also checks at start-up.
  Each spare is a running box, so the pool is a standing cost: set it to how
  many new people you expect at once (0 for none, at most 50). Spares count
  against no workspace's `hostedLaunchCapacityPerWorkspace` until one is bound
  to a person, which is checked before the bind.
- **A person has a box in each workspace** they use hosted agents in, up to
  `hostedBoxesPerPerson` (3 when empty): a new box past it is refused at
  once. Each box counts towards `hostedLaunchCapacity`, `hostedBoxCeiling`
  and its own workspace's `hostedLaunchCapacityPerWorkspace`.
- **The Hosted area** (for Switch operators) needs the keyed-id key and the
  operator list. Each Secret is mounted as a single file with mode 0400
  (`subPath`), because switch-core refuses either one if it's a link or anyone
  else can read it. A `subPath` mount doesn't follow changes to the Secret, so
  restart switch-core after changing either. Without the key, the Hosted area's
  pages say they're unavailable; without the operator list, nobody is an
  operator.
- **The box side** runs in the cluster, outside this chart: gVisor nodes, the
  box provisioner and controller, and their permissions and network rules
  (in the deployment repository). It needs cluster-admin to set up once, and boxes must
  reach switch-core over HTTPS.
- **`hosted_awake_budgets`** is an optional feature flag for awake-time budgets.
  Leave it off until every box runs the split layout.

**Rolling back** to a release from before hosted agents v2: an older
switch-core won't start on the upgraded database, so restore the database
backup taken before the upgrade, then roll the release back.

---

## Skill file storage (optional S3)

Skill files (`skill_blobs`) are stored inline in Postgres by default
(`switchCore.skills.storage.mode: database`). Operators can move them to an
S3-compatible bucket without downtime; the database stays the default.

Use **one bucket and prefix per environment** (never share a bucket and prefix
between staging and production, or `switch-skill-storage sweep` in one
environment can delete another environment's objects).

### Settings

```yaml
switchCore:
  skills:
    storage:
      mode: s3                          # "database" (default) or "s3"
      s3:
        bucket: "<your-skills-bucket>"  # required when mode is "s3"
        prefix: "<env>/skills"          # optional, strongly recommended
        region: "<aws-region>"          # optional; falls back to AWS_REGION / AWS_DEFAULT_REGION
        endpointUrl: ""                 # optional; for S3-compatible stores (MinIO, R2, Ceph)
        addressingStyle: ""             # optional: "auto", "path", or "virtual"
        allowInsecureEndpoint: false    # dev only; allows http:// on non-loopback endpoints
        kmsKeyId: ""                    # optional; AWS KMS key ID/ARN for SSE-KMS
        cacheMaxBytes: ""               # optional; in-process verified blob LRU cache bytes (0 disables)
        credentialsSecret: ""           # optional Secret with AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY
```

Authentication uses the standard AWS SDK credential chain (for example IRSA via
`switchCore.serviceAccount.annotations`). Setting `credentialsSecret` mounts
static `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, and optional
`AWS_SESSION_TOKEN` via `secretKeyRef`; static keys override IRSA, and the chart
refuses to render if both `credentialsSecret` and
`eks.amazonaws.com/role-arn` are set.

> **IRSA note (untested):** switch-core pods set `automountServiceAccountToken: false`
> by default. While EKS Pod Identity / IRSA webhooks inject their own projected
> token volume, **IRSA with `automountServiceAccountToken: false` is untested**
> on this chart. Verify credential delivery on your cluster with
> `switch-skill-storage check` before switching `mode` to `s3`.

Keep `postgresql.idleInTransactionSessionTimeout`
(`DB_IDLE_IN_TRANSACTION_SESSION_TIMEOUT`) **above 10 s** (the per-transaction
S3 deadline) so regular skill saves are not aborted while an S3 write is in
flight. (`switch-skill-storage verify` closes its DB session before calling S3,
and `migrate`, `sweep`, and the background delete worker run
`SET LOCAL idle_in_transaction_session_timeout = 0` inside their own
transactions so an operator timeout cannot kill a delete, migration, or sweep
mid-flight.) Organization export holds a `REPEATABLE READ` transaction across
its S3 gets, so a short idle-in-transaction timeout can make an export fail; it
fails safe (the export fails and the partial archive is removed).

**Restricted DB role required:** `switch-skill-storage` requires the restricted
database role (`postgresql.requireRestrictedRole: true` /
`DB_REQUIRE_RESTRICTED_ROLE=true`). With `requireRestrictedRole: false`, the
command cannot run, and `switch-skill-storage check` refuses plainly.

**Availability note:** With S3 unreachable and a cold in-process blob cache,
the whole assignment request fails (HTTP 503) for any controller that has an
S3-backed skill attached.

**Standalone Docker Compose:** `standalone-docker-compose.yml` forwards
`SKILL_STORAGE` and `SKILL_S3_*` but intentionally omits `AWS_*`. When enabling
S3 with static credentials on standalone Compose, layer the override file:
`docker compose -f deploy/local/standalone-docker-compose.yml -f deploy/local/standalone-docker-compose.s3.yml up -d`.

### IAM role policy

Grant object read/write/delete under the configured prefix, plus `ListBucket`
scoped to that prefix (needed by organization/workspace purge and
`switch-skill-storage sweep`):

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "s3:PutObject",
        "s3:GetObject",
        "s3:DeleteObject"
      ],
      "Resource": "arn:aws:s3:::<your-skills-bucket>/<env>/skills/*"
    },
    {
      "Effect": "Allow",
      "Action": "s3:ListBucket",
      "Resource": "arn:aws:s3:::<your-skills-bucket>",
      "Condition": {
        "StringLike": {
          "s3:prefix": [
            "<env>/skills/*"
          ]
        }
      }
    }
  ]
}
```

If `kmsKeyId` (`SKILL_S3_KMS_KEY_ID`) is set for SSE-KMS, also grant the role
KMS permissions on that key:

```json
{
  "Effect": "Allow",
  "Action": [
    "kms:GenerateDataKey",
    "kms:Decrypt",
    "kms:DescribeKey"
  ],
  "Resource": "arn:aws:kms:<aws-region>:<account-id>:key/<kms-key-id>"
}
```

Run `switch-skill-storage check` after setting up the role to verify Put, Get,
List, and Delete permissions before migrating any data:

```bash
kubectl exec deploy/<release>-switch-core -- switch-skill-storage check
```

### Turning S3 storage on

1. Upgrade to a release with the `a4d8e2f19c3b` schema migration (expand-only;
   existing rows remain `storage='db'`) and **wait until every pod is running
   the new release** before continuing — older pods cannot read `storage='s3'`
   rows.
2. Attach the bucket and credentials with `mode: database` (so pods can read
   migrated S3 objects while new saves still go to Postgres), roll out, and run
   `switch-skill-storage check`.
3. **Take a database backup** before migrating: `migrate --to s3 --execute`
   clears the inline Postgres `data` column as soon as each object is written
   and verified in S3.
4. Copy existing blobs to S3 (dry-run first, then `--execute`):
   ```bash
   kubectl exec deploy/<release>-switch-core -- switch-skill-storage migrate --to s3
   kubectl exec deploy/<release>-switch-core -- switch-skill-storage migrate --to s3 --execute
   ```
5. Verify every S3 blob against its SHA-256 digest:
   ```bash
   kubectl exec deploy/<release>-switch-core -- switch-skill-storage verify --deep
   ```
6. Switch `switchCore.skills.storage.mode` to `s3` and roll out.
7. Run `switch-skill-storage migrate --to s3 --execute` once more to move any
   blobs written while pods were rolling.

### Rolling back to database storage

1. Switch `switchCore.skills.storage.mode` back to `database` (keeping
   `s3.bucket` and credentials attached so pods can still read S3 rows) and roll
   out.
2. Copy all S3 blobs back into Postgres (this **leaves the objects in S3**):
   ```bash
   kubectl exec deploy/<release>-switch-core -- switch-skill-storage migrate --to database --execute
   ```
   If any object is missing or corrupt in S3, `migrate` skips it, finishes
   migrating all remaining blobs and workspaces, prints the affected workspace,
   digest, and skills, and exits non-zero. To clear a row left at `s3`, either
   restore the object version from bucket versioning and re-run
   `migrate --to database --execute`, or delete the skills that `migrate` /
   `verify` named.
3. Confirm `switch-skill-storage status` reports `0` S3 files across all
   workspaces.
4. Clean up the leftover S3 objects: either run
   `switch-skill-storage sweep --execute` **before** removing the bucket
   settings, or remove the bucket settings and empty the bucket/prefix directly
   afterwards.
5. Remove `s3.bucket` and credentials and roll out.

### Routine cleanup (`switch-skill-storage sweep`)

Run `switch-skill-storage sweep` (dry-run by default; add `--execute` to delete)
periodically (for example weekly or monthly) and after S3 outages, pod crashes,
or rollbacks. It removes:
- orphaned objects left by crashed uploads or failed/dropped single-skill
  deletes (synchronized against in-flight saves via a rolled-back placeholder
  row),
- leftover S3 objects for rows now stored in Postgres (`storage='db'`),
- objects belonging to deleted workspaces (confirmed via foreign-key check), and
- stale `.probe/` objects older than 1 hour.

`sweep` refuses an empty `SKILL_S3_PREFIX` unless `--whole-bucket` is passed.

**Schema downgrade rule:** Alembic `downgrade` of revision `a4d8e2f19c3b`
refuses to run while any `skill_blobs` row has `storage='s3'`. Always complete
the rollback steps above before downgrading the schema.

For bucket versioning, noncurrent expiry, and post-restore verification, see
[`BACKUP.md`](BACKUP.md).
