# switch-server

Switch's server in your own cluster, for a self-deployed install: switch-core, the gateway and their migrations,
on your own Postgres (RDS), with every credential from Secrets you make first. It runs the `switch` chart
(`deploy/remote/helm/switch`) with the self-deploy defaults, and refuses to render anything that breaks them.

## What it refuses

Each rule fails the render with a message saying what to change (`templates/_guards.tpl`, `values.schema.json`):

- **A credential in values.** Every `switch.secrets.*` but `existingSecret` must be empty.
- **An image that isn't pinned by digest**, or isn't a full name. Use the digests in the release's `release.json`.
- **A database in the cluster**, or one reached without checking its certificate (`verify-full` or `verify-ca`,
  with the RDS bundle from a ConfigMap).
- **switch-core serving as the database owner**, or with the restricted-role check off. Row-level security is what
  keeps workspaces apart.
- **The box cluster's calls through the gateway.** `/gateway/hosted-controller`, `-provisioner`, `-network` and
  `-machines` must go straight to switch-core: the gateway's proxy cuts a request at 1 MiB, and the box cluster's
  claims and reports can be 4 MiB. A `proxy-body-size` annotation below `5m` is refused.
- **A host, URL or server name that don't agree**, plain HTTP, or the decision service.

## Before `helm install`

Make these in the release's namespace (AGENT.md has the commands, reading Secrets Manager):

| Name | Kind | Keys | From |
|---|---|---|---|
| `switch-db` | Secret | `DB_OWNER_PASSWORD`, `DB_RUNTIME_PASSWORD` | Terraform `db_secret_arn` (owner); a new random value (runtime) |
| `switch-core` | Secret | `AGENT_REGISTRATION_TOKEN`, `SECRET_KEYS`, `CONTROLLER_TOKEN_SECRET`, `GATEWAY_ADMIN_EMAIL`, `GATEWAY_ADMIN_PASSWORD` | Terraform `core_secret_arn` |
| `switch-hosted-controller` | Secret | `controller.json` | the box cluster's settings and its services' tokens |
| `switch-visibility-key` | Secret | `keyed-id.key` | a new random key, never changed afterwards |
| `switch-db-ca` | ConfigMap | `ca.pem` | https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem |

Then the values: `examples/values.example.yaml` shows each one, filled from `terraform output -json`
(`server_url`, `db_endpoint` and the owner's user name) and `release.json` (`release`, `core`, `gateway`).

## What it makes

switch-core (Deployment, Service, ServiceAccount `switch-core` for the Pod Identity association), the gateway
(Deployment, Service, nginx ConfigMap), one Ingress, and two hook Jobs before each install and upgrade:

1. `db-runtime-role` (weight -10): connects as the owner over verified TLS, creates the runtime role if it's
   missing (`LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS`) and sets its password from `switch-db`.
2. `migrate` (upgrade only; a fresh install migrates in switch-core's init container): migrations and the
   runtime role's grants, as the owner.

Neither hook mounts a service account token.

## Settings

Everything under `switch:` passes to the `switch` chart; its `values.yaml` documents each setting. The hosted
settings are `switch.switchCore.hosted*`, plus `switch.switchCore.hostedMore` for the rest (`waitLimitMinutes`,
`onboardingGraceHours` and the update sweep's stops).

## Checks

    helm dependency build deploy/self-deploy/charts/switch-server
    python3 deploy/self-deploy/charts/switch-server/tests/check_render.py

The second renders the example and each value that breaks a rule, and fails if any rule doesn't hold.
