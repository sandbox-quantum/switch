# switch-server

Switch's server in your own cluster, for a self-deployed install: switch-core, the gateway and their migrations,
on your own Postgres (RDS), with every credential built by External Secrets from Secrets Manager. It runs the `switch` chart
(`deploy/remote/helm/switch`) with the self-deploy defaults, and refuses to render anything that breaks them.

## What it refuses

Each rule fails the render with a message saying what to change (`templates/_guards.tpl`, `values.schema.json`):

- **A credential in values.** Every `switch.secrets.*` but `existingSecret` must be empty, and External Secrets
  can't be turned off.
- **An image that isn't pinned by digest**, or isn't a full name. Use the digests in the release's `release.json`.
- **A database in the cluster**, or one reached without checking its certificate (`verify-full` or `verify-ca`,
  with the RDS bundle from a ConfigMap).
- **switch-core serving as the database owner**, or with the restricted-role check off. Row-level security is what
  keeps workspaces apart.
- **The box cluster's routes on the public load balancer.** `/gateway/hosted-controller`, `-provisioner` and
  `-network` are only on the internal one, and refused on the public one; the internal one must stay `scheme: internal`, and the two can't
  share an ALB group. With nginx, the internal one needs a body limit of at least 5 MiB.
- **A server Secret under `shared/`** (which the box cluster can read), or a key outside `server/` and `shared/`.
- **A host, URL or server name that don't agree**, plain HTTP, or the decision service.
- **A feature-flag list without `private_cluster`**, which tells switch-core and the dashboard this is a
  self-deployed install (Organization settings › Cluster, and the self-check report).

## Credentials

External Secrets builds every Secret from Secrets Manager, under `switch/<deployment>/`, before anything that reads
them runs (they're hooks, at weight -20). Nobody copies a value; the installing agent only ever sees names. The
store is a namespaced SecretStore this chart makes (`externalSecrets.store`, a hook at weight -30), so it serves the
release's namespace and no other. It reads with the External Secrets controller's Pod Identity role on the server
cluster, which can read `server/*` and `shared/*`.

| Secret | Keys | From Secrets Manager |
|---|---|---|
| `switch-core` | `SECRET_KEYS`, `CONTROLLER_TOKEN_SECRET`, `AGENT_REGISTRATION_TOKEN`, `GATEWAY_ADMIN_PASSWORD` | `server/secret-keys`, `server/controller-token-secret`, `server/agent-registration-token`, `server/gateway-admin-password`; `GATEWAY_ADMIN_EMAIL` is `adminEmail` |
| `switch-db` | `DB_OWNER_PASSWORD`, `DB_RUNTIME_PASSWORD` | RDS's managed secret (`password`); `server/db-app-password` |
| `switch-visibility-key` | `keyed-id.key` | `server/visibility-key` |
| `switch-hosted-controller` | `controller.json` | the seven `shared/*-token`s (controller, provisioner, reaper, remover, network, egress-threat, operator), put together by the ExternalSecret's template |

`switch-db-ca` (the public RDS CA bundle, `ca.pem`) is a ConfigMap AGENT.md fetches from
https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem.

The formats Core reads: `SECRET_KEYS` is `<id>:<secret>` (an id of `[A-Za-z0-9_-]{1,32}`, a secret of 32 or more
characters); `CONTROLLER_TOKEN_SECRET` and every token are 32 or more characters, each token different; the
keyed-id key is 32 to 4096 bytes and never changes after install (it names every box).

## Load balancers

Two Ingresses, each its own ALB through the AWS Load Balancer Controller (or nginx, with `className`):

- `<release>-public`, internet-facing: everything people and agents use. Point the server's host name at it. The
  box cluster's routes (`/gateway/hosted-controller`, `-provisioner`, `-network`, `-selfcheck`) are refused on it twice: the ALB
  answers them a fixed 404 ahead of every other rule, and the gateway's nginx, behind the `/` catch-all, answers them
  404 too (`switch.gateway.refusedPaths`, which an nginx ingress relies on). `/gateway/hosted-machines` is people's
  own (the dashboard and Console start their cloud device through it) and stays public.
- `<release>-internal`, inside the VPC only: the box cluster's four routes on switch-core, on host
  `ingress.internal.host` (Terraform's `boxes_api_host`, `boxes-api.<domain>`), which the same certificate covers.
  Its address goes to Terraform's `internal_alb_dns_name` in a second apply, which points that name at it in a
  private zone; the boxes chart's `core.url` is `https://boxes-api.<domain>`. It takes the security group in
  `ingress.internal.securityGroupId`, admitting only the box cluster's system nodes, unless `openToVpc` is set.

The self-check's report (`/gateway/hosted-selfcheck`, for the cluster dashboard) needs its own bearer in
`controller.json`: `externalSecrets.keys.selfcheckToken` (`shared/selfcheck-token`, `values_from_terraform.py
--selfcheck`). It stays empty, and controller.json carries no `selfcheck_token`, until Core has the intake: a Core
without it refuses an unknown key.

An ALB has no request size limit, so the box cluster's 4 MiB claims and reports pass.

## What it makes

switch-core (Deployment, Service, ServiceAccount `switch-core` for the Pod Identity association), the gateway
(Deployment, Service, nginx ConfigMap), the two Ingresses, four ExternalSecrets, and two hook Jobs before each
install and upgrade:

1. `db-runtime-role` (weight -10): connects as the owner over verified TLS with the session's statement logging
   off, creates the runtime role if it's missing (`LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS`), sets its
   password as a SCRAM-SHA-256 verifier made in the job (the server never sees the password), and revokes CONNECT
   on the database from PUBLIC.
2. `migrate` (upgrade only; a fresh install migrates in switch-core's init container): migrations and the
   runtime role's grants, as the owner.

The runtime-role Job and its pod are kept until the next run, and its verdict (`ok: …`, `refused: …` or `failed: …`) is the pod's termination message: `kubectl get pods -n switch -l app.kubernetes.io/component=db-runtime-role -o jsonpath='{..terminated.message}'`.

Neither hook mounts a service account token. The owner is the RDS master user in this release; a separate
`switch_owner` role comes before customers.

## Values

`values_from_terraform.py` writes them from `terraform output -json` (`deployment_name`, `region`, `server_url`,
`certificate_arn`, `boxes_api_host`, `db_endpoint`, `db_owner_username`, `db_master_secret_arn`), `release.json`
(`release`, and the `core` and `gateway` digests, from the install's own ECR) and the person's answer
(`adminEmail`). It refuses a sensitive output. `examples/values.example.yaml` shows the result. Every schema property says when to change it
(`x-when-to-change`) and what changing it after install does (`x-after-install`: safe, restart or never).

## Settings

Everything under `switch:` passes to the `switch` chart; its `values.yaml` documents each setting. The hosted
settings are `switch.switchCore.hosted*`, plus `switch.switchCore.hostedMore` for the rest (`waitLimitMinutes`,
`onboardingGraceHours` and the update sweep's stops).

## Checks

    helm dependency build deploy/self-deploy/charts/switch-server
    python3 deploy/self-deploy/charts/switch-server/tests/check_render.py

The second renders the example and each value that breaks a rule, and fails if any rule doesn't hold.
