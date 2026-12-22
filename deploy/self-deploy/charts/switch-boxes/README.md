# switch-boxes

The boxes cluster's half of a self-deployed Switch: everything `deploy/hosted/system-lane` makes today, as a chart.

| Workload | Account (namespace) | Command |
| --- | --- | --- |
| box operator / provisioner | `switch-hosted-provisioner` (`switch-hosted`) | `switch-box-operator` |
| workers: scaler, evictions, cluster watch, restart | `switch-hosted-controller` (`switch-hosted`) | `switch-hosted-workers` |
| reaper | `switch-hosted-reaper` (`switch-hosted`) | `switch-hosted-reaper` |
| remover | `switch-hosted-remover` (`switch-hosted`) | `switch-hosted-remover` |
| drain worker | `switch-drain` (`switch-hosted`) | `switch-drain-worker` |
| egress lists | `egress-lists` (`egress-lists`) | `switch-egress-lists` |
| squid | `squid` (`egress-proxy`) | squid, reconfigured when the lists change |
| node gate (+ its responder) | `switch-node-gate` (`switch-node-gate`) | `switch-node-gate` |

Also: the namespaces, the gVisor RuntimeClass (carrying the box machines' selector and toleration), the two priority
classes, the seeded lists (`box-map`, `pool-map`, `box-owners`, `box-removals`, `egress-held`, `squid-boxes`,
`squid-passwd`, `egress-settings`), squid's NetworkPolicies, the RBAC and the admission policies.

## Installing

Values come from three places, and none of them is a secret:

- `release.json`, whole: `--set-json "release=$(cat release.json)"`. Images by digest only; the schema and the
  templates refuse a tag.
- The Terraform outputs, each under its own name: `region`, `boxes_cluster_name`, `server_url`, `pod_identity_roles`,
  `box_node_selector`, `box_node_taint`, `image_registry`.
- The deployment's own: `operator.server_host`, `operator.server_cidrs`, `operator.zones`, `squid.cluster_ip` (a
  free address in the cluster's service range: boxes have no DNS, so they reach the proxy by address).

Secrets never pass through values or the installing agent. Each service's token is read by External Secrets from
`switch/<deployment>/shared/*` (the only prefix the boxes cluster's role may read; Terraform's `secret_names` output),
into a Secret of its own (`switch-boxes-operator`, `-workers`, `-reaper`, `-remover`, `-drain`), so each pod holds only
its own token. External Secrets and the `ClusterSecretStore` (`externalSecrets.store`) must be installed first.
`coreCA.bundle` is public: the PEM bundle that signs Core's box-facing certificate (Amazon's roots for an ACM one).

**Off by default:** the drain worker and the workers' restart worker need Core's operator API bearer
(`externalSecrets.keys.operatorToken`), which Terraform doesn't generate yet; the node gate needs the l3 label and gate
taint on the box machines, an alpine image and its Pod Identity role. Boxes start, sleep and wake without them.

The namespaces and the seeded lists are pre-install hooks, made once and never by Helm again (an upgrade can't revert an
entry a service wrote, and an uninstall leaves them: the add-only lists are the record of every box ever made).

`values.schema.json` refuses any key it doesn't know. The namespace names, the box machines' label and taint, and the
gVisor class name are fixed to today's values in this cut: the controller's code and the contract name them.

### Values from Terraform, not by hand

`tools/values_from_terraform.py` writes the values from `terraform output -json`, `release.json`, where each image was
copied (`images.json`, each digest checked equal to the release's) and the public CA bundle. It refuses a missing
output, a box machine label or taint other than the controller's, and secret names outside one `switch/<d>/shared/`.
Terraform outputs it reads: `region`, `boxes_cluster_name`, `box_node_selector`, `box_node_toleration`,
`boxes_api_host` (Core's box-facing host, also the operator's `server_host`), `private_subnet_cidrs` (what that host
resolves to), `availability_zones`, `squid_cluster_ip`, `secret_names`, and optionally `image_registry`,
`pod_identity_roles`, `box_node_gate_taint`.

## RBAC: from the contract, checked in CI

`templates/rbac.yaml` is generated from `deploy/hosted/contract/rbac.json` by `tools/gen_rbac.py`, never edited by
hand. Each account gets exactly the calls the contract records: a Role in each fixed namespace; a ClusterRole for calls
in box namespaces or on cluster objects, narrowed by name wherever the contract names the object; and each
cross-namespace `list` in a ClusterRole of its own (`switch-boxes-<account>-list-<resource>`). No cluster-admin, no
wildcard. The node gate's RBAC is hand-written in `templates/node-gate.yaml` (the contract lists it as unrecorded).
The v1 migration runners' group is behind `rbac.migrationRunners`, off.

CI (`self-deploy-boxes` in `pr-ci.yml`):

1. `tools/gen_rbac.py --check`: the template is the contract's, freshly generated.
2. `helm lint` and `helm template` with `tests/values-contract.yaml` (the contract's placeholder values).
3. `tests/check_chart.py` on the render, with and without the migration runners:
   - **RBAC equals the contract**, both ways: nothing missing, nothing broader;
   - **every admission sample**: each good request is granted by the RBAC and admitted by every shipped policy; each
     bad one is refused, by RBAC where the sample says so, or by the shipped policy it names with that rule's message
     (the policies run on cel-python, on the request rebuilt as the API server sees it);
   - **the services read their rendered configuration**: the operator's `config.json` and the node gate's config go
     through the code that reads them in the cluster.

## Admission: what this cut enforces

Shipped as ValidatingAdmissionPolicies (Deny), each checked against the contract's samples:

- `switch-operator-cordon-only`, `switch-operator-evict-boxes-only` (the drain worker);
- `switch-scaler-nudge-only` (the scaler's nudge, so `SWITCH_SCALER_NUDGE` is on only with admission);
- `switch-operator-box-image-only` (the box update; the listed digests are `release.box` plus
  `extra_images.allowed_box_images`);
- `switch-operator-placeholder-shape` (the drain worker's placeholder: `drain.placeholder` is its size);
- `switch-gvisor-class-scope`, `switch-box-namespace-identity`, `switch-pool-lists-add-only`;
- `switch-node-gate-scope` (hand-written, as its RBAC: check namespaces only, the check role only, its own taint only).

**Not in this cut, needed before any box list passes its seal** (the check lists each with its sample count):

- the cross-object list rules: `switch-v0-p5-box-map` (a re-map only from a namespace in `box-removals`),
  `switch-reaper-deletes-unclaimed-pool-boxes`, `switch-remover-deletes-listed-boxes`;
- the box template's shape: `switch-v0-p1` to `p8`;
- the migration runner's: `switch-migration-m1` to `m8` (off with the runners);
- `pod-security` samples: the box namespaces' own `restricted` label covers them in a real cluster.

## What the boxes cluster needs from Terraform

- Box machines labelled `switch.dev/pool=agents` and tainted `switch.dev/pool=agents:NoSchedule`, with gVisor
  (`runsc`) installed. For the node gate, also labelled `switch.dev/level=l3` and registered with the taint
  `switch.dev/gate1=pending:NoSchedule` (the gate takes it off when its checks pass). Their subnets tagged
  `switch:level=l3`, or listed in `nodeGate.extra_l3_subnets`.
- NetworkPolicy enforced (the VPC CNI's network policy agent on): the boxes' walls are NetworkPolicies.
- One Pod Identity association: `switch-node-gate` in `switch-node-gate`, to a role allowed only
  `ec2:DescribeInstances` and `ec2:DescribeSubnets`. No other service here calls AWS.
- metrics-server and the EBS CSI driver with a `gp3` class.
