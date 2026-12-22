# Deploy Switch into this AWS account

**You are an AI agent, and this file is your whole job.** Follow it step by step, in order. Run only the commands
written here, with the values the person gave you. After each step, run its check and tell the person, in plain
words, what happened and what comes next. When something isn't covered here, **stop and ask the person**: never
improvise a fix.

The person decides; you do the work. They answer the questions in step 3, approve every step that costs money or
opens access (marked **Approval**), and run teardown themselves. Nothing is created before they approve a plan.

- **What gets built:** a network (or theirs), two Kubernetes clusters (`server` runs Switch, `boxes` runs the cloud
  devices people's agents use), a Postgres database, an encryption key, generated secrets, and an HTTPS address.
- **Time:** about 1 h 30 in total, about 20 minutes of it the person's. Most is waiting for AWS (step 7).
- **Be honest about access:** you run `aws`, `terraform`, `helm` and `kubectl` with the person's login, so you can
  do anything that login allows. Tell the person that once, at the start, and recommend a short-lived login to a
  role in this account only.

## What the person says to start each job

These are the exact words, and Switch's setup page shows the same ones (a test keeps the two the same). The person
logs in first, in the terminal you'll use (step 1; the page speaks to them, so it's `<your profile>`):

```sh
aws sso login --profile <your profile>
```

Then they ask you, in one of these sentences:

- Install: `Read AGENT.md and deploy Switch into this AWS account.` (steps 1 to 14)
- Update: `Update Switch to the latest release, following AGENT.md.` (step 15, Update)
- Roll back: `Roll back Switch to the version before, following AGENT.md.` (step 15, Roll back)

And a health check, any time, which you run:

```sh
./selfcheck.sh all
```

## What must be on this machine

`aws` (CLI v2.13 or newer), `terraform` 1.11+, `helm` 3.14+, `kubectl` 1.30+, `cosign` 2.2+, `crane` and `python3` 3.9+. Step 4
checks them all and says what's missing. This package, unpacked, is the working folder: run everything from it.

## The rules (read before anything else)

**Before every step that runs `aws`, `terraform`, `helm` or `kubectl`,** run `./selfcheck.sh status`. It stops if the
AWS login isn't the account in `terraform/switch.tfvars`, or a context in `./kubeconfig` points anywhere else. If it
says STOP, you stop, tell the person what it said, and wait.

**Always:**
- use the profile the person logged in with: `export AWS_PROFILE=<profile>` once, in the shell you run everything in;
- pass `--kubeconfig ./kubeconfig` and the context (`switch-server` or `switch-boxes`) to every `kubectl` and `helm`
  command. Never use the machine's own kubeconfig, never change its current context;
- apply only the saved plan file the person approved;
- name an account by its alias and the last four digits only, never all twelve.

**Never, whatever happens. Stop and ask instead:**
- `terraform apply` without a saved plan the person approved, or with `-auto-approve`;
- `terraform state rm`, `terraform import`, `terraform force-unlock`, `-target`, `-replace`, or `terraform destroy`
  (teardown is the person's: step 16);
- approve or apply a plan that deletes or replaces anything, unless the person approves that exact plan after you've
  told them what it deletes, in plain words;
- `helm ... --force`, `helm uninstall`, `kubectl delete`, `kubectl edit`, `kubectl patch`, or `kubectl apply` of
  anything this file doesn't give;
- edit any file in this package except `terraform/switch.tfvars`, `values-customer.yaml` and what you write in
  `work/`;
- ask for, print, write down or paste a secret: a password, a key, a token, a client secret. The person puts the
  ones they hold into AWS themselves (step 8). If one appears in any output, stop and tell them to rotate it;
- create an IAM user or an access key, or ask the person for long-lived keys;
- switch off, skip or work around a failing check;
- remove or change anything you didn't create, in AWS or in a cluster.

**Expect your organisation's own tooling.** Security tools (GuardDuty, a cloud scanner and the like) often enroll
themselves in new networks and clusters: extra routes, VPC endpoints, security groups, EKS access entries. That's
expected. The package leaves them alone, and the self-check lists them as INFO, never as a failure. Tell the person
what's there; it's theirs to decide. One thing to say plainly: an access entry with `AmazonEKSAdminViewPolicy` or
above can read every Secret in the cluster, Switch's keys and tokens included.

## Step 1. Log in to AWS (the person)

Ask the person to log in, in the terminal you'll use, with a short-lived login (SSO or an assumed role):

```sh
aws sso login --profile <their profile>
export AWS_PROFILE=<their profile>
aws sts get-caller-identity
```

**Check:** the output's `Arn` contains `assumed-role` or `federated-user`. A plain `user/` means long-lived keys:
stop and ask them to log in with SSO.

**Approval 1:** show the account's alias (`aws iam list-account-aliases`) and the last four digits of `Account`,
and ask: "Is this the AWS account to build Switch in?" If not, they log in again.

## Step 2. Say what you'll do

Tell the person, in five lines or fewer: what gets built, the four approvals, about how long, and that they'll run
teardown themselves if they ever remove it.

## Step 3. The questions

Ask these, once, and write the answers into two files. Ask nothing else. Offer the default where there is one.

| # | Ask | Write |
|---|---|---|
| 1 | The AWS account, 12 digits. Must match step 1. | `switch.tfvars`: `aws_account_id` |
| 2 | The region (default: the login's own). | `switch.tfvars`: `region` |
| 3 | A short name for this install, 3 to 20 lowercase letters, digits and hyphens, for example `acme-switch`. It can't change later. | `switch.tfvars`: `deployment_name` |
| 4 | The web address people will use, for example `switch.acme.com`. Is its DNS in Route 53 in this account? If yes, the hosted zone's ID. | `switch.tfvars`: `domain_name`, `route53_zone_id` |
| 5 | A new network (default) or an existing VPC? If existing: the VPC ID and at least two private subnets in different zones (and two public ones unless private only). | `switch.tfvars`: `existing_vpc_id`, `existing_private_subnet_ids`, `existing_public_subnet_ids` |
| 6 | Reachable from the internet on HTTPS (default), or private only? If not private: the office or VPN address range that may reach the cluster APIs (never `0.0.0.0/0`); none is fine. | `switch.tfvars`: `private_only`, `api_public_cidrs` |
| 7 | Size: small (about 50 people, default), medium (about 200) or large (about 500). See the presets below. | `switch.tfvars`: the preset's lines |
| 8 | Sign-in: the issuer URL and client ID of the company's sign-in app (Okta, Microsoft Entra or Google). **Not the client secret.** Set in Switch after the first sign-in (step 14) in this release. | `values-customer.yaml`: `sso.issuer`, `sso.clientId` (a record, for now) |
| 9 | AI models: an Anthropic API key, or Amazon Bedrock? **Not the key itself.** Chosen in Switch when agents are made. | `values-customer.yaml`: `models.provider` (a record, for now) |
| 10 | The first admin's email address: they get admin rights on first sign-in. | `values-customer.yaml`: `admin.email` |
| 11 | Which IAM role(s) may administer the clusters: the role they logged in with is usual. | `switch.tfvars`: `admin_principal_arns` |

Write `terraform/switch.tfvars` from `terraform/example.tfvars`, and `values-customer.yaml` from
`values-customer.example.yaml`. **Updates are pinned** at this package's version; tell the person, and that they can
change it later.

**Size presets** (`switch.tfvars`):

| Preset | Lines |
|---|---|
| small | the defaults: write nothing |
| medium | `box_node_count = { min = 2, desired = 4, max = 40 }`, `server_node_instance_type = "m7i.xlarge"`, `db_instance_class = "db.t4g.large"`, `db_multi_az = true`, `single_nat_gateway = false` |
| large | `box_node_count = { min = 4, desired = 8, max = 100 }`, `server_node_instance_type = "m7i.2xlarge"`, `db_instance_class = "db.r7g.large"`, `db_multi_az = true`, `single_nat_gateway = false`, `availability_zone_count = 3` |

Each preset's monthly cost is in `docs/self-deploy/costs.md`. Show it when they choose; if it says "to be filled", say the cost isn't known yet. Never guess a number.

**Check:** read both files back to the person, then go on.

## Step 4. Pre-flight check (changes nothing)

```sh
./selfcheck.sh preflight
```

It checks the tools and their versions, the login, that the region is enabled and offers the instance types in
enough zones, the quotas (vCPUs, Elastic IPs, VPCs, NAT gateways, EKS clusters), the login's rights where the account
lets it check, and the DNS zone.

- **Everything PASS (WARN is fine):** go on.
- **A tool FAILs:** tell the person what to install, wait, run it again.
- **A quota FAILs:** **Approval 1b:** show the line, and ask "Ask AWS to raise this to N?" Only after a yes, run the
  `aws service-quotas request-service-quota-increase ...` command the line prints. Then stop: AWS takes from minutes to
  days. Run `./selfcheck.sh preflight` again when the person says it's granted.
- **Anything else FAILs:** read its "what to do" line to the person, and stop.

## Step 5. The records bucket (Terraform's state)

Terraform keeps its records in an encrypted, locked bucket in this account, so a run that stops can carry on.

```sh
terraform -chdir=terraform/bootstrap init
terraform -chdir=terraform/bootstrap plan -var region=<region> -var deployment_name=<name> -out=bootstrap.plan
```

**Approval 2:** say what it makes (one S3 bucket, encrypted with its own KMS key, versioned, private, with locking;
about $2 a month) and ask "Create the records bucket?" Then:

```sh
terraform -chdir=terraform/bootstrap apply bootstrap.plan
terraform -chdir=terraform/bootstrap output -raw backend_config > terraform/backend.hcl
```

**Check:** `./selfcheck.sh status` shows "stage 1: records bucket: made".

## Step 6. The plan

```sh
terraform -chdir=terraform init -backend-config=backend.hcl
terraform -chdir=terraform plan -var-file=switch.tfvars -out=switch.plan
terraform -chdir=terraform show -json switch.plan > /tmp/switch-plan.json
```

Read the plan and tell the person, in plain words:
- how many resources it creates, by kind (network, clusters, machines, database, keys, roles, certificate);
- **anything it changes, replaces or deletes**: on a first install, nothing. If anything, say exactly what, stop, and
  ask before going on;
- each IAM role it makes and what it's for, and that every one carries a permission boundary;
- what's reachable from the internet: one HTTPS address (none if private only), and the cluster APIs only from the
  ranges in question 6;
- the monthly cost, from `docs/self-deploy/costs.md` for their preset.

**Approval 3:** "Approve this saved plan? It is exactly what gets applied." Only a yes goes on.

## Step 7. Build the AWS side (about 25 to 35 minutes)

```sh
terraform -chdir=terraform apply switch.plan
```

Report progress every few minutes. **If it stops part-way** (a timeout, or "ExpiredToken"): ask the person to log in
again (step 1's first two lines), run `./selfcheck.sh status` to see how far it got, then make a new plan (step 6)
and show it. It lists only what's still to build; the person approves it like the first. Never unlock or delete
anything by hand.

**DNS outside Route 53:** when `route53_zone_id` is empty, show the person the records from
`terraform -chdir=terraform output -json certificate_dns_records` and ask them to add them at their DNS provider
(**Approval 3b**). The certificate waits for them.

**Check:** `./selfcheck.sh status` shows stages 2 to 4 built.

## Step 8. The secrets only the person holds

The database password and Switch's own keys were generated inside AWS: nobody sees them. The person puts in the two
they hold themselves, in their own terminal, **never in this chat**. Print these lines for them, with the names from
`terraform -chdir=terraform output -json secret_names`:

```sh
read -rs SECRET && printf %s "$SECRET" | aws secretsmanager put-secret-value --secret-id <sso-client-secret name> --secret-string file:///dev/stdin; unset SECRET
read -rs SECRET && printf %s "$SECRET" | aws secretsmanager put-secret-value --secret-id <anthropic-api-key name> --secret-string file:///dev/stdin; unset SECRET   # only if they chose Anthropic
```

**Check:** ask them to say "done". Don't read the secrets back.

## Step 9. Connect to the clusters

Into a file of this install's own, so nothing else on the machine changes:

```sh
aws eks update-kubeconfig --region <region> --name switch-<name>-server --alias switch-server --kubeconfig ./kubeconfig
aws eks update-kubeconfig --region <region> --name switch-<name>-boxes  --alias switch-boxes  --kubeconfig ./kubeconfig
```

**Private-only installs** (or no `api_public_cidrs`): the APIs are reached through the bastion Terraform made. Ask
the person to keep this running in a second terminal, then point both contexts at it as the printed lines say:

```sh
aws ssm start-session --target <terraform output bastion_instance_id> \
  --document-name AWS-StartPortForwardingSessionToRemoteHost \
  --parameters host=<the cluster's API host>,portNumber=443,localPortNumber=8443
```

**Check:** `./selfcheck.sh status` shows "stage 5: connected", and no STOP.

## Step 10. The cluster add-ons

Each is pinned to the chart version in `release.json` (`addons`): use exactly that version, never "latest". For
this release they are External Secrets `2.15.0`, the AWS Load Balancer Controller `1.14.1` (its app, v2.14.1, matches
the IAM policy Terraform grants it) and the cluster autoscaler `9.53.0` (app 1.34, the clusters' Kubernetes version). Their
AWS rights come from Pod Identity roles Terraform already bound to these namespaces and service accounts
(`terraform output -json addon_role_arns`, `external_secrets_role_arns`), so set no keys and no role annotations, and
keep the service account names below.

```sh
# External Secrets, on both clusters: it copies the generated secrets from AWS into each cluster.
for ctx in switch-server switch-boxes; do
  helm upgrade --install external-secrets external-secrets --repo <addons.external-secrets.repo> \
    --version <addons.external-secrets.version> -n external-secrets --create-namespace \
    --set serviceAccount.name=external-secrets --set installCRDs=true \
    --kubeconfig ./kubeconfig --kube-context $ctx --wait --timeout 10m
done

# The AWS Load Balancer Controller, on the server cluster: it makes Switch's two load balancers. Nodes block the
# metadata endpoint for pods, so the region and the VPC's id are given (aws eks describe-cluster ... vpcId).
helm upgrade --install aws-load-balancer-controller aws-load-balancer-controller \
  --repo <addons.aws-load-balancer-controller.repo> --version <addons.aws-load-balancer-controller.version> \
  -n kube-system --set clusterName=switch-<name>-server --set region=<region> --set vpcId=<the VPC's id> \
  --set serviceAccount.name=aws-load-balancer-controller \
  --kubeconfig ./kubeconfig --kube-context switch-server --wait --timeout 10m

# The node autoscaler, on the boxes cluster: it adds device machines as people start devices. Its Deployment must be
# named cluster-autoscaler (fullnameOverride): the workers' cluster watch and the self-check look for that name.
helm upgrade --install cluster-autoscaler cluster-autoscaler --repo <addons.cluster-autoscaler.repo> \
  --version <addons.cluster-autoscaler.version> -n kube-system \
  --set fullnameOverride=cluster-autoscaler \
  --set autoDiscovery.clusterName=switch-<name>-boxes --set awsRegion=<region> \
  --set rbac.serviceAccount.name=cluster-autoscaler \
  --kubeconfig ./kubeconfig --kube-context switch-boxes --wait --timeout 10m
```

**Check:** each command ends `STATUS: deployed`. If one times out, run it again once; if it fails again, stop and ask.

## Step 10b. Copy the release's images into this account

Every image runs from this account's own registry (ECR), copied **by digest** from the release, so what runs is
exactly what was signed. Terraform made one repository per image under `switch-<name>/`. Using the digests in
`release.json`. **`pause` and `alpine`** aren't in this release's `release.json` yet: resolve each tag once with `crane
digest` (`registry.k8s.io/pause:3.10`, `docker.io/library/alpine:3.21`), show the person both digests, and copy them
by those digests too. (A later release lists them, pinned, so no tag is ever picked.)

For **each** image (core, gateway, controller, box, squid, pause, alpine), in this order:

1. **Copy the image by digest.**
2. **Copy its signature.** Our images are signed with a signature stored beside the image as an OCI *referrer*.
   `cosign copy` and a plain `crane copy` of the image don't carry it. List the image's referrers, and copy each one
   by its own digest into the same repository.
3. **Verify the copy**, always, pinned to our release workflow's identity. If it fails **for any reason**, stop:
   don't install. That includes a signature that couldn't be read (a login or network error): here, unlike in the
   self-check, an image you couldn't verify is never installed. Fix the login, then copy and verify again.

```sh
mkdir -p work
export DOCKER_CONFIG="$(mktemp -d)"   # a throwaway login, kept out of the person's own credential store
REGISTRY=<account>.dkr.ecr.<region>.amazonaws.com
DST="$REGISTRY/switch-<name>/core"
aws ecr get-login-password --region <region> | crane auth login "$REGISTRY" -u AWS --password-stdin

# 1. the image, by digest
crane copy <release.json core> "$DST@<its sha256 digest>"
crane digest "$DST@<its sha256 digest>"                    # must print release.json's digest for core

# 2. each referrer `cosign tree` lists for it (the signature, the attestations), by its own digest
cosign tree <release.json core>
crane copy "<source repo>@<referrer digest>" "$DST@<referrer digest>"

# 3. the signature, on the copy in this account
cosign verify --certificate-identity "<release.json signing.identity>" \
  --certificate-oidc-issuer "<release.json signing.issuer>" "$DST@<its sha256 digest>"
```

`pause` and `alpine` aren't signed by us; for them, step 1 only. When every image is done: `rm -rf "$DOCKER_CONFIG"; unset DOCKER_CONFIG`.

`release.json`'s `signing` says who signed our images: `{"identity": …, "issuer": …}` for every image, or one such
pair per image (`{"box": {"identity": …, "issuer": …}, "core": {…}}`). An identity starting `^` is a pattern
(`cosign verify --certificate-identity-regexp`); otherwise it's exact (`--certificate-identity`).

**If a copy fails** with a stream reset, "unknown blob" or a timeout, run the same command again: layers already
uploaded aren't sent again. Up to 3 retries, then stop and tell the person which image.

Write `work/images.json`: each image's copy, by digest (`{"controller": "<registry>/switch-<name>/controller@sha256:…",
…}`), and only after its digest matched and, for our images, `cosign verify` passed on the copy. A flat map is
canonical; the self-check also reads one nested under `"images"`. The registry the release is copied from, and how
this account signs in to it, come with the package.

## Step 11. Install Switch (the server chart)

The server chart's values come from Terraform's outputs (non-secret only) and the release, made by a script:
nothing is typed by hand, and nothing secret goes in. First, the database's CA bundle (public), which Switch checks
the database's certificate against:

```sh
curl -fsSL https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem -o work/rds-ca.pem
kubectl --kubeconfig ./kubeconfig --context switch-server create namespace switch
kubectl --kubeconfig ./kubeconfig --context switch-server -n switch create configmap switch-db-ca --from-file=ca.pem=work/rds-ca.pem
```

Then:

```sh
terraform -chdir=terraform output -json > work/tf.json
python3 -I charts/switch-server/values_from_terraform.py \
  --terraform work/tf.json --release release.json \
  --admin-email "<question 10>" --image-registry "<account>.dkr.ecr.<region>.amazonaws.com" \
  > work/server.values.json
helm dependency build charts/switch-server
helm upgrade --install switch-server charts/switch-server -n switch -f work/server.values.json \
  --kubeconfig ./kubeconfig --kube-context switch-server --wait --timeout 15m
```

**If the script stops,** it names the output that's missing or sensitive: stop and tell the person. **If the chart
refuses to render,** its message says which value breaks which rule: stop and tell the person. Never edit the values
by hand to get past either.

**Check:**
- `kubectl --kubeconfig ./kubeconfig --context switch-server -n switch get externalsecret,secretstore` shows four
  ExternalSecrets `SecretSynced` and the SecretStore `Valid`. A pod stuck in `CreateContainerConfigError` for more
  than about 2 minutes means one hasn't synced: show the person `kubectl ... describe externalsecret`.
- The two load balancers' names:
  ```sh
  kubectl --kubeconfig ./kubeconfig --context switch-server -n switch get ingress switch-server-public \
    -o jsonpath='{.status.loadBalancer.ingress[0].hostname}'
  kubectl --kubeconfig ./kubeconfig --context switch-server -n switch get ingress switch-server-internal \
    -o jsonpath='{.status.loadBalancer.ingress[0].hostname}'
  ```
  They can take two or three minutes to appear.

## Step 11b. Point the web addresses at the load balancers (a second, small apply)

Write both names into `terraform/switch.tfvars`:

```hcl
public_alb_dns_name   = "<the public load balancer's name>"
internal_alb_dns_name = "internal-<…>.elb.amazonaws.com"
```

Then step 6's plan again. It must **only add** the DNS records for your web address and for the boxes' internal
address (and change nothing else). Show it: **Approval 3c:** "Add these DNS records?" Then step 7's apply. **DNS
outside Route 53:** Terraform can't add the public record; show the person the public load balancer's name and ask
them to point their web address at it (a CNAME) at their DNS provider. The internal record is in Terraform's own
private zone either way.

**Check:** `./selfcheck.sh status` still passes, and `https://<their web address>` loads within 5 to 15 minutes.

## Step 12. Install the cloud devices part (the boxes chart)

The boxes cluster reaches Switch only through the **internal** load balancer, at Terraform's `boxes_api_host`; the
hosted paths are never public. Its values come from a script too, from Terraform's outputs, the release, the image
copies of step 10b, and the public root certificates that sign Switch's certificate (Amazon's, for ACM):

```sh
curl -fsSL https://www.amazontrust.com/repository/AmazonRootCA1.pem -o work/core-ca.pem
python3 -I charts/switch-boxes/tools/values_from_terraform.py \
  work/tf.json release.json work/images.json work/core-ca.pem > work/boxes.values.json
helm upgrade --install switch-boxes charts/switch-boxes -n switch-hosted --create-namespace \
  -f work/boxes.values.json --kubeconfig ./kubeconfig --kube-context switch-boxes --wait --timeout 15m
```

**If the script says "refused",** its message names what doesn't match (an image copy whose digest isn't the
release's, a missing output, the device machines' label or taint): stop and tell the person. Never edit the values by
hand to get past it.

**Check:** `kubectl --kubeconfig ./kubeconfig --context switch-boxes -n switch-hosted get deployments` shows the box
operator, workers, reaper and remover ready, and a few spare devices start within minutes, so the first person
doesn't wait.

## Step 13. The self-check

**First, a registry login** for this account's copies, so the signatures line can read them (it never pushes):

```sh
# Docker Desktop, OrbStack or Colima: keep talking to the same engine. Its address lives in the person's docker
# config, which the throwaway one below doesn't have.
export DOCKER_HOST="${DOCKER_HOST:-$(docker context inspect --format '{{.Endpoints.docker.Host}}')}"
export DOCKER_CONFIG="$(mktemp -d)"   # a throwaway login, kept out of the person's own credential store
aws ecr get-login-password --region <region> | docker login --username AWS --password-stdin <account>.dkr.ecr.<region>.amazonaws.com
```

(or `cosign login` with the same password if there's no docker). Then:

```sh
./selfcheck.sh all
rm -rf "$DOCKER_CONFIG"; unset DOCKER_CONFIG DOCKER_HOST
```

Every line must PASS. A signatures WARN that says "couldn't read the signature" means no registry login, or the
registry couldn't be reached: log in as above and run it again. That's never a reason to stop. A signatures FAIL
"not signed by the release workflow" is: stop and tell the person.

The check covers Switch and its database, the web address, that the four hosted paths aren't public,
each device part, the autoscaler, device machines, the sandbox runtime, that the network rules are really enforced,
the safety policies, the lists, spare devices (a healthy spare waits in its `starter` container, not Ready, until someone claims it), that claimed devices are Running and Ready within 2 minutes with nothing restarting, that the server address devices are given answers their enrolment (asked from inside the boxes cluster), that every image is pinned and signed, the version, that each of the
deployment's route tables still reaches the internet, and the access entries, routes and VPC endpoints others added
(INFO lines: tell the person, change nothing).

The boxes chart also runs the boxes checks every hour from inside the cluster (CronJob `switch-selfcheck`, read-only)
and sends the results to Switch, for the cluster dashboard. Its traffic stays inside the VPC. It's not a replacement
for this run: it can't see the server cluster, the web address or the signatures, and it doesn't check that devices
can enrol (that needs the public address, which only this run reaches).

Tell the person: the cluster dashboard is for the whole server. One install is meant for one customer, and every
organization's admins on it see the whole server's devices and cost, not only their own organization's.

A FAIL line says what to do. Do what it says if it's a step in this file (run that step again), then run the check
again. If it still fails, stop and tell the person. **Never put people on an install with a red line.**

## Step 14. First sign-in, and a test device (the person, then you)

**First sign-in, as the generated admin.** The admin's password was generated inside AWS. The person reads it in
**their own terminal**, never in this chat (you never read it):

```sh
aws secretsmanager get-secret-value --secret-id <secret_names["server/gateway-admin-password"]> --query SecretString --output text
```

Ask them to open `https://<their web address>` and sign in with the admin email (question 10) and that password.
Then, in Switch's settings, they connect their company sign-in (question 8) and the AI models (question 9), if they
want them now. Then, for the test, **a
device of its own**: ask them to make an agent named `selfcheck` on a **new Switch Cloud device**, pick a model, and
say "hello". When it answers:

**Ask first:** "The next check runs a short test inside that test device (and nowhere else). OK?" Then:

```sh
./selfcheck.sh smoke --new
```

`--new` picks the one device made in the last 30 minutes, and refuses if there are none or several: then ask the
person which, and pass `--box <its namespace>` instead. It runs in the device's **agents** container, with the
agents' own web-proxy login, and proves an agent can't reach the cloud metadata endpoint, the node's Pod Identity
agent, the cluster, another device or the internet except through the proxy, and that the proxy allows and refuses
the right hosts. It never looks inside anyone else's device.

Then sleep and wake, timed. Ask the person to press **Stop** on the test device (Settings → Devices) and run:

```sh
./selfcheck.sh smoke --new --wait sleep
```

Then ask them to send the `selfcheck` agent a message, and run:

```sh
./selfcheck.sh smoke --new --wait wake
```

Finally, ask the person to delete the `selfcheck` agent and its device in Switch.

**Approval 4:** everything passed. Tell the person the install is done, and that the setup login no longer needs its
wide rights: day-two work (updates, health checks) needs much less, and their security team can narrow it.

## Step 15. Day two

**Update (pinned):** when the person asks for a new version, unpack the new package next to this one, copy in
`terraform/switch.tfvars`, `terraform/backend.hcl`, `values-customer.yaml` and
`./kubeconfig`, and read its release notes to them. If the release says it can't be reached from this version, stop
and say so. **Approval:** "Update to <version>?" Then: step 6's plan (on an update, usually no AWS change; show any),
then step 10b (the new release's images), step 11, step 12 (always the server first), then step 13.

**Roll back:** **Approval:** say which version it goes back to, and whether the update changed the database (the
release notes say; follow their rollback note). Then, the boxes first:

```sh
helm rollback switch-boxes --kubeconfig ./kubeconfig --kube-context switch-boxes -n switch-hosted --wait
helm rollback switch-server --kubeconfig ./kubeconfig --kube-context switch-server -n switch --wait
./selfcheck.sh all
```

**Health:** `./selfcheck.sh all --json` is a report fit to send us: no secret, message or personal data.

## Step 16. Removing everything (the person runs it)

Teardown deletes the install and checks nothing billable is left. **The person runs it themselves**, in their own
terminal, with their admin login: it asks them to type the install's name, and to approve the destroy plan.

1. If `deletion_protection` isn't `false` in `terraform/switch.tfvars`, set it to `false`, then run steps 6 and 7
   once (the plan changes only that setting; show it).
2. Tell the person to run `./teardown.sh` and read its last lines back to you.

It uninstalls the charts first so the clusters remove their load balancers and disks, waits for them to go, applies
a destroy plan, then lists anything still carrying the install's tag. It never deletes anything else. Their own VPC
or domain, if they brought them, are left alone. The records bucket is kept on purpose; the last line says how to
remove it.

## If something goes wrong

| What you see | What it means | What to do |
|---|---|---|
| `STOP  Account doesn't match` | The login is for another AWS account | The person logs in to the right one (step 1), or corrects `aws_account_id`. Then run it again |
| `STOP  The context … points at …` | `./kubeconfig` points at another cluster | Run step 9 again |
| "ExpiredToken", or the build stops part-way | The short-lived login ran out | Step 1's first two lines, then `./selfcheck.sh status`, then step 6 again |
| "Error acquiring the state lock" | Another run holds the lock, or one died | Wait 5 minutes and run it again. If it persists, stop and ask the person. Never `force-unlock` |
| Pre-flight: a quota FAILs | The account's AWS limits are too low | Approval 1b, wait for AWS, then step 4 again |
| Pre-flight: "region isn't enabled", or an instance type isn't offered | The region or zone can't run it | The person enables the region, or picks another size or region (step 3) |
| The plan shows "replace" or "destroy" on the database or a cluster | A setting change would rebuild it and lose data | Stop. Don't approve. Ask us |
| The certificate is "pending validation" for long | The DNS records aren't in place | The person adds exactly the records shown (step 7) |
| The web address doesn't load after step 11 | DNS hasn't taken effect yet | Wait 5 to 15 minutes; check the records match |
| Self-check: "network rules enforced" FAILs | Box isolation isn't enforced | Don't put people on it. Step 7 again (the add-on setting is Terraform's), then step 13. If it persists, ask us |
| Self-check: "node autoscaler" or a device part FAILs | A part didn't install | Step 10 or 12 again, then step 13 |
| Self-check: "isolation" FAILs | A device can reach something it shouldn't | Don't put people on it. Step 12 again; if it persists, ask us |
| Self-check: INFO "access entries / routes / VPC endpoints added by others" | Your organisation's tooling enrolled itself | Nothing to fix. Tell the person, including any "can read Switch's secrets" note; it's their call |
| `smoke --new`: "0 devices" or "2 devices were made" | The test device is older than 30 minutes, or another was made meanwhile | Ask the person which is the `selfcheck` device, and use `--box <its namespace>` |
| Teardown: "load balancers or disks … still there" | The clusters' own cloud parts haven't gone | Wait, and run `./teardown.sh` again |
| Teardown: "left behind" lists something | Something with the install's tag survived | The person deletes each in the AWS console after checking its tag, or asks us |
