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

## What must be on this machine

`aws` (CLI v2.13 or newer), `terraform` 1.11+, `helm` 3.14+, `kubectl` 1.30+, `cosign` 2.2+ and `python3` 3.9+. Step 4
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
- edit any file in this package except `terraform/switch.tfvars`, `values-customer.yaml` and
  `values-from-terraform.yaml`;
- ask for, print, write down or paste a secret: a password, a key, a token, a client secret. The person puts the
  ones they hold into AWS themselves (step 8). If one appears in any output, stop and tell them to rotate it;
- create an IAM user or an access key, or ask the person for long-lived keys;
- switch off, skip or work around a failing check.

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
| 8 | Sign-in: the issuer URL and client ID of the company's sign-in app (Okta, Microsoft Entra or Google). **Not the client secret.** | `values-customer.yaml`: `sso.issuer`, `sso.clientId` |
| 9 | AI models: an Anthropic API key, or Amazon Bedrock? **Not the key itself.** | `values-customer.yaml`: `models.provider` (`anthropic` or `bedrock`) |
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
aws eks update-kubeconfig --region <region> --name <name>-server --alias switch-server --kubeconfig ./kubeconfig
aws eks update-kubeconfig --region <region> --name <name>-boxes  --alias switch-boxes  --kubeconfig ./kubeconfig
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

Each is pinned to the version in `release.json` (`addons`). Install them in this order:

```sh
# External Secrets, on both clusters: it copies the generated secrets from AWS into each cluster.
helm upgrade --install external-secrets external-secrets --repo <addons.external-secrets.repo> --version <addons.external-secrets.version> \
  -n external-secrets --create-namespace --kubeconfig ./kubeconfig --kube-context switch-server --wait
helm upgrade --install external-secrets external-secrets --repo <addons.external-secrets.repo> --version <addons.external-secrets.version> \
  -n external-secrets --create-namespace --kubeconfig ./kubeconfig --kube-context switch-boxes --wait

# The AWS Load Balancer Controller, on the server cluster: it makes Switch's load balancers.
helm upgrade --install aws-load-balancer-controller aws-load-balancer-controller --repo <addons.aws-load-balancer-controller.repo> \
  --version <addons.aws-load-balancer-controller.version> -n kube-system --set clusterName=<name>-server \
  --kubeconfig ./kubeconfig --kube-context switch-server --wait

# The node autoscaler, on the boxes cluster: it adds device machines as people start devices.
helm upgrade --install cluster-autoscaler cluster-autoscaler --repo <addons.cluster-autoscaler.repo> \
  --version <addons.cluster-autoscaler.version> -n kube-system --set autoDiscovery.clusterName=<name>-boxes \
  --set awsRegion=<region> --kubeconfig ./kubeconfig --kube-context switch-boxes --wait
```

Their AWS rights come from Pod Identity roles Terraform already bound to their service accounts: set no keys.

## Step 11. Install Switch (the server chart)

First write `values-from-terraform.yaml` from `terraform -chdir=terraform output -json`. Each output says which value
it fills; copy the values, never anything from Secrets Manager:

| Output | Value |
|---|---|
| `region` | `global.region` |
| `server_url` | `ingress.host` (the host part) |
| `certificate_arn` | `ingress.certificateArn` |
| `secret_names` | `secrets.*` (the names, not values) |
| `db_password_secret_arn` | `secrets.dbPasswordArn` |

```sh
helm upgrade --install switch-server ./charts/switch-server -n switch --create-namespace \
  -f values-customer.yaml -f values-from-terraform.yaml \
  --kubeconfig ./kubeconfig --kube-context switch-server --wait --timeout 15m
```

It checks every image against our signature before it runs. **DNS outside Route 53:** once it's installed, show
the person the public load balancer's address and ask them to point their web address at it (a CNAME):

```sh
kubectl --kubeconfig ./kubeconfig --context switch-server -n switch get ingress \
  -o jsonpath='{range .items[*]}{.metadata.name}{"  "}{.status.loadBalancer.ingress[0].hostname}{"\n"}{end}'
```

## Step 12. Install the cloud devices part (the boxes chart)

The boxes cluster reaches Switch through its **internal** load balancer (the hosted paths are never public). Read
its address from the server chart's internal Ingress, the one whose name ends in `-internal`, in the command above.
Write it, and the boxes outputs, into `values-from-terraform.yaml`:

| From | Value |
|---|---|
| the internal Ingress's address | `core.url` (`https://<address>`) |
| `box_node_selector` | `boxes.nodeSelector` |
| `box_node_toleration` | `boxes.tolerations` (one entry) |

```sh
helm upgrade --install switch-boxes ./charts/switch-boxes -n switch-hosted --create-namespace \
  -f values-customer.yaml -f values-from-terraform.yaml \
  --kubeconfig ./kubeconfig --kube-context switch-boxes --wait --timeout 15m
```

A few spare devices start within minutes, so the first person doesn't wait.

## Step 13. The self-check

```sh
./selfcheck.sh all
```

Every line must PASS. It covers Switch and its database, the web address, that the four hosted paths aren't public,
each device part, the autoscaler, device machines, the sandbox runtime, that the network rules are really enforced,
the safety policies, the lists, spare devices, that every image is pinned and signed, and the version.

A FAIL line says what to do. Do what it says if it's a step in this file (run that step again), then run the check
again. If it still fails, stop and tell the person. **Never put people on an install with a red line.**

## Step 14. First sign-in and first agent (the person, then you)

Ask the person to open `https://<their web address>`, sign in with their work login, then **New agent → Switch
Cloud device**, pick a model, create it, and say "hello". When it answers:

```sh
./selfcheck.sh smoke
```

It runs inside their device and proves it can't reach the cloud metadata endpoint, the cluster, another device or the
internet except through the web proxy, and that the proxy allows and refuses the right hosts.

Then sleep and wake, timed. Ask the person to press **Stop** on the device (Settings → Devices) and run:

```sh
./selfcheck.sh smoke --wait sleep
```

Then ask them to send the agent a message, and run:

```sh
./selfcheck.sh smoke --wait wake
```

**Approval 4:** everything passed. Tell the person the install is done, and that the setup login no longer needs its
wide rights: day-two work (updates, health checks) needs much less, and their security team can narrow it.

## Step 15. Day two

**Update (pinned):** when the person asks for a new version, unpack the new package next to this one, copy in
`terraform/switch.tfvars`, `terraform/backend.hcl`, `values-customer.yaml`, `values-from-terraform.yaml` and
`./kubeconfig`, and read its release notes to them. If the release says it can't be reached from this version, stop
and say so. **Approval:** "Update to <version>?" Then: step 6's plan (on an update, usually no AWS change; show any),
then step 11, then step 12 (always the server first), then step 13.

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
| Teardown: "load balancers or disks … still there" | The clusters' own cloud parts haven't gone | Wait, and run `./teardown.sh` again |
| Teardown: "left behind" lists something | Something with the install's tag survived | The person deletes each in the AWS console after checking its tag, or asks us |
