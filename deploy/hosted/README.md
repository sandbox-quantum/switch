# Switch Cloud machines

Every new Switch Cloud machine is a box. Hosted agents v1, where a machine is
an EC2 VM the v1 hosted controller runs (`chart/`, `machine/`, `terraform/`),
is frozen: a person who already has a v1 machine keeps it, running, waking and
managed as before, and no new v1 machine is made. v1 is being removed: its
code goes once its last machine has moved to a box (`switch-hosted-migration`).
The rest of this section describes boxes.

A box is a Kubernetes StatefulSet named `box` in a
namespace of its own (`agents-user-<keyed id>`) on the box cluster, one per
user per workspace they use it in. It runs the standard
`switch-agent-controller`, the program a laptop or an SSH host runs agents
with, in box mode (`--box` and the image's `/etc/switch/box` marker). The
user's managed agents placed on it run there, each in a process of its own but
all as the same OS user, on one shared agents disk, so the agents on one box
share one trust domain. Each box keeps its agents' disk on a volume (a PVC)
that sleeping never touches.

Because of that shared OS user, a box serves one workspace: another workspace
gets a box of its own, and a cleaned-up box is brought back only for the one
workspace it served. This keeps workspaces apart; it does not separate agents
within one workspace, which still share one trust domain on their box. A v1
machine still serves up to eight workspaces, and an operator doesn't move a v1
machine serving more than one workspace its owner is still a member of to a
box: the move refuses with `several_workspaces`, at its start or, if the owner
came back to another of its workspaces meanwhile, before or at the flip, where
it stops with the v1 machine frozen for the operator to roll back.

### Boxes from before a box served one workspace

A box joined to more than one workspace before this rule is reached only from
the workspace it serves (`cloud_machines.tenant_id`); another workspace's row
left on it is not used, and nothing is deleted or stopped automatically. Each
claim on it logs a warning naming the box and how many workspaces it has rows
in. Operators should list the live boxes with more than one
`machine_workspaces` row and clean up the leftover rows with each owner.

This directory holds what runs the boxes:

- `controller/`: the hosted controller package. Its box operator makes a
  user's box from one fixed template when Core asks; its box scaler scales the
  box to match the state Core wants and reports back; its egress lists, node
  gate, placer and remover keep each box to its own network allowances,
  machines and lifetime.
- `box/image/`: the box image and the controller update image.
- `contract/`: what the deployment repository checks its cluster manifests
  against.

The box cluster's own manifests and policies live in the deployment
repository. Boxes reach Switch over its public, authenticated HTTPS API, as any
agent controller does.

## How a user gets a machine

Picking "Switch Cloud" in Switch Console claims the user's machine
(`POST /gateway/hosted-machines/ensure`) and creates a managed agent on the
machine's controller for this workspace once it has reported. Someone who
already has a live v1 machine is served by it, as before, and never gets a box.
Anyone else gets a box; on a server with no box cluster (no `provisioner_token`
in the hosted controller config, or no keyed-id key) the claim says "Hosted
agents aren't available here yet." With a warm pool (`HOSTED_POOL_SIZE`), the claim takes a box made
ahead of time; otherwise Core writes a provision action and the box operator
makes the box (`HOSTED_BOX_PROVISIONING`, capped by
`HOSTED_PROVISIONS_PER_MINUTE` and `HOSTED_BOX_CEILING`). A box is given only to
someone who presses start: neither sign-up nor sign-in claims one when a warm
pool is configured. The box scaler gives the box a one-time enrollment code from Core and starts
it; the controller enrolls with it, and its status reports are the machine's
heartbeat from then on. The machine sleeps only once every controller on it
reports no session, and its disk is retained only once no workspace has an
agent on it.

Provider logins are given to the machine on demand from Switch Console, sealed
to its controller's own key: Core relays only ciphertext.

## Enable cloud machines

Switch Console offers cloud machines on a server whose `hosted_agents` feature
flag is on. The server runs them only once it is set up as below. A server with the
flag on and nothing set up answers a claim with "This server does not support
cloud agents."

Mount a private JSON file through `HOSTED_CONTROLLER_CONFIG_PATH` with
`allowed_tenant_ids`, a dedicated `token` of at least 32 characters and the
HTTPS `agent_api_endpoint` the machines enroll against. `allowed_tenant_ids`
lists the workspaces whose members may use cloud machines, and the optional
`allowed_user_ids` the accounts within them. **With hosted agents v2 off,**
as before: `null` (or leaving `allowed_user_ids` out) means every one, and a
list means whom it names. **With hosted agents v2 on**
(`HOSTED_BOX_PROVISIONING`), `null` or a missing list admits **nobody**, and
`"*"` (alone, as `"*"` or `["*"]`) means every one: a server turning v2 on
must name its workspaces and accounts, or set `"*"`, on both lists. Core
warns at start when a list is unset, and refuses `"*"` beside other entries.
An empty list admits nobody either way. Core refuses unknown keys, the old
`tenant_id` among them.

The optional `management_tenant_ids` is separate: when set, only the listed
workspaces may use agent management at all (`/v1/management`,
`/v1/controllers` and the gateway's `/management` routes). Every other
workspace is refused with 403 `workspace_not_enabled`, its own computers
included. Left out or `null`, agent management is open to every workspace, as
before. Set it only when turning agent management on for the first time:
setting it later cuts off every unlisted workspace's existing machines. One
limit, for now: the setting lives in this hosted controller file, which also
needs `token`, `agent_api_endpoint` and `allowed_tenant_ids`. So a server that
runs agent management without cloud machines has to write a full hosted config
to set it (with `HOSTED_LAUNCH_CAPACITY` left at 0, nothing else changes).
`HOSTED_LAUNCH_CAPACITY` is how many machines may exist at once across the
server, one per user, 0–100; 0
means the server cannot run them. **With hosted agents v2 on,**
`HOSTED_LAUNCH_CAPACITY_PER_WORKSPACE` (0 or more) caps the live machines serving
any one workspace under that, so one workspace can't take them all; each box
counts in the one workspace it serves. 0 means no per-workspace limit, and
Core warns at start. A person has one box in each workspace they use hosted
agents in, and `HOSTED_BOXES_PER_PERSON` (0–100, default 3, 0 for no limit)
caps how many they may have across workspaces, so making more workspaces can't
get them more boxes; a new box past it is refused at once. Choose it, with the allow-lists, before v2 serves more
than one workspace. With v2 off it's ignored. Keep it no higher than the hosted controller's
`max_machines`. The backend chart exposes
`switchCore.hostedControllerSecret` (file `controller.json`),
`switchCore.hostedLaunchCapacity`, `switchCore.hostedIdleStopMinutes` and
`switchCore.hostedDiskRetentionDays`.

Mount a secret with `gateway.json` for the hosted controller, holding `origin`,
the matching `token` and `instance_type`, and set the chart's
`gatewaySecretName` to it. `instance_type` is the type of every machine, not
only of the machines created after it is set: changing it resizes existing
machines too, each the next time it gets a new instance (a recovery, new user
data, a start after being retained, or `upgrade`), so it changes the cost and
vCPU quota of the whole fleet. A machine that only stops and starts keeps its
instance and its type. See "Operator commands" for moving a machine on purpose.
It must be one of `allowed_instance_types` in both Terraform and the controller
configuration; `c7i.2xlarge` is recommended. The token authorizes only the
hosted controller routes, for every machine on the server: their lifecycle
and the controllers they run, never a workspace's agents, rooms or logins. It
is not a user or agent API key.

Keep every value and key out of this public repository.

## Prepare an environment

1. Select a dedicated account and inventory its EKS version, OIDC issuer,
   StorageClass, IAM boundaries, quotas and regional capacity.
2. Bake the machine image as [machine/README.md](machine/README.md) describes.
   It must have the configured root device name and exactly one EBS root
   mapping. Disks are created with `alias/aws/ebs`.
3. Configure Terraform in the private deployment overlay: the image, AZ,
   CIDRs, allowed instance types, and the controller's namespace and service
   account. Review the plan before applying.
4. Build the hosted controller image and record its digest. Put Terraform's
   subnet, security group, AZ and `machine_instance_profile_arn` outputs into
   the controller configuration, and deploy the chart with its IRSA role and a
   CSI-backed StorageClass.

The network has its own NAT gateway and public IPv4 address, which cost money
while machines are stopped too. Machines need the Switch API, the model
providers' APIs and the package registries. There is no peering, no SSH
ingress and no Docker socket. VPC NACLs block RFC1918 egress but not IMDS or the
AWS resolver: agents cannot reach instance metadata (their units deny it), but
grant the instance role no authority anyway. The boot reads the machine's
bundle from instance metadata as root. Anyone in the AWS account who can read
an instance's user data can read its enrollment codes, each spent at the boot
that enrolls its controller and expiring after 30 minutes.

## Controller configuration

The chart takes a non-secret `controllerConfig` map:

- `installation_id`, `region`, `availability_zone`, `subnet_id`, `security_group_ids`
- `image_id`, `root_device_name`, `allowed_instance_types`
- `max_machines`: 1–100. It caps both the machines not deleted and the
  running instances.
- `root_volume_gib`, `data_volume_gib`, `poll_interval_seconds`
- `instance_profile_arn`: the machines' instance profile, the Terraform
  `machine_instance_profile_arn` output. An instance that runs with another
  profile needs attention, so do not change it while machines exist.

The chart fixes `state_db_path` and `lock_path` on its retained volume; a
standalone installation must give absolute paths for both. Back up the database.
Never run two installations with the same installation ID, scale the
Deployment, or bypass the lock. The probes check a local progress timestamp, not
cloud or provider readiness.

The hosted controller may change only the data retention of the instances it
tagged as its own, never their user data or security groups.

## Box eviction alerts (Kubernetes boxes)

The box scaler (`box_scaler.py`) also notices when a user's box is pushed off
its machine: a node-pressure eviction, a preemption, a taint-based eviction, a
drain or scale-down, or the machine going away (`evictions.py`). Each eviction
is alerted once, with ids and a fixed reason code only:

- one WARN line in the scaler's log;
- a Warning event `BoxPushedOff` on the user's `box` StatefulSet;
- a per-machine count in the scaler's owner-only status file;
- when `SWITCH_SCALER_REPORT_EVICTIONS=1`, the number of evictions since Core's
  last accepted observation, in the next observation (`evictions`). Core logs
  one WARN for it and stores nothing.

**Rollout order:** deploy a Core that accepts the `evictions` field **first**,
and only then set `SWITCH_SCALER_REPORT_EVICTIONS=1` on the scaler. An older
Core refuses unknown observation fields, so turning it on early would make
every observation from that box fail. The other three alerts need no setting.

The scaler's Role in each box namespace needs `events: list, create` on top of
its `pods: list`, and nothing cluster-wide.

## The add-only lists and their shards

`box-map`, `pool-map`, `box-owners` and `box-removals` in `switch-hosted` never
lose an entry, and a Secret holds at most 1 MiB, so each list is its base Secret
and up to fifteen more, `<list>-1` to `<list>-15` (`list_shards.py`). A new
shard is made once the newest is past its seal (896 KiB for the base, 512 KiB
after it). Readers read every shard up to the first that doesn't exist.

**Rollout order.** These steps can go out in any order, and nothing changes until
a base passes 896 KiB. First give every reader (operator, reaper, remover,
egress generator, workers) `get` on all fifteen names of each list it reads,
and on `<list>-16`, one past the last: readers check it isn't there, since only
a newer release with more shards makes it, and a list read without it isn't
whole. A 403 on it reads as not there, so leaving it out only loses that
check. In
the same change, let the provisioner `update` them, and let the provisioner's
catch-all admission policy create them. Until then, on today's rules:

- each read looks for `<list>-1`, is refused (403), and the list is its base
  alone, as before;
- the operator keeps adding to the base past its seal, up to 960 KiB.

One exception: once `box-map` or `box-owners` is past its seal, the reaper reaps
nothing until it may read their shards. An owner or a box could be in a shard
it can't see.

The drain reads the mounted `box-map`. Mount each of its fifteen shards beside
it as an optional Secret (`<folder>-1` to `<folder>-15`) before `box-map`
passes its seal (about 13,900 boxes). A drain with the base alone mounted reads
it until then; after, it takes no step (no claim, cordon or move) and alerts
(`Drain ALERT`), as it does whenever it can't read the map whole, a failed
first read after a restart included. It has no readiness probe.

**Alerts** (`List shards ALERT`, every service that reads a list):

- *holds N id(s) in two shards with different values*: the line names each id
  and its shards, never the values. That id is served by nobody, never reaped
  or written, and counts as retired or owned wherever that stops a delete.
  Every other id carries on. Find which shard is wrong by Core's records for
  that machine or namespace, and fix it by hand. The lists are add-only, so the
  admission policy must be bypassed to correct it: do it with platform, one id
  at a time.
- *`<list>-N` exists but `<list>-(N-1)` doesn't*: a gap. The list isn't read
  until it's put right, so the reaper and remover delete nothing. Shards are only
  made in order, so this was made by hand: remove the stray shard, or recreate
  the missing one from a backup.
- *isn't an Opaque list shard*: a Secret with a shard's name that the cluster
  would fill with a service account token, or that carries a service account
  annotation. It's never read, and the list isn't either. Treat it as an
  incident: delete it and check who made it.
- *the cluster refused `<list>-N`*: the cluster's rules don't name the shards
  yet (see the rollout order above).
- *is full*: the last shard is sealed. Nothing more can be added.
- *is past its seal and its shards aren't mounted* (the drain): mount them.

## The egress login shards

There's no setting for how the egress generator lays out squid's files. It
writes the `shared` layout: every box's login reaches exactly what it would
with rules of its own, through one set of rules per kind of box, so
`squid-boxes` stays small. That needs nothing new in the cluster.

Once squid says it reads the 32 login shards, the generator moves to
`sharded` by itself. Each box's proxy login hash and the group rules its
logins join then go in 32 Secrets in `egress-proxy`, `squid-passwd-0` to
`squid-passwd-31` (`egress_lists.py`). A new box's hash goes only there, so
squid must read them first:

- the cluster makes all 32 Secrets and mounts them into squid's
  `/etc/squid/passwd` folder, beside `squid-passwd`;
- once squid has loaded them (their hash lines with `squid-passwd`'s, their
  `rules-<n>.conf` after the boxes' files), squid's wrapper writes the
  ConfigMap `squid-reads` in `egress-proxy` with `login-shards: "32"`;
- the generator's account needs `get` on `squid-reads`, `get` and `patch` on
  each shard, and `get` on `squid-passwd-32`, which it asks for to check that
  no newer generator with more shards left logins there (the contract's
  `rbac.json` lists every name). Without that grant the check is refused and
  sees nothing, so grant it.

If the shards hold logins and `squid-reads` stops saying 32 (or goes), the
generator writes nothing and logs `Egress ALERT: the login shards hold logins
… but squid doesn't say it reads them`. A new box would reach nothing in
`sharded`, and in `shared` a removed box's line in a shard would stay live.
Put `squid-reads` back to fix it. While it holds, a removed box still loses
its login: its hash lines are taken out of `squid-passwd` and every shard the
generator can read, and nothing else is written. A pass that fails for any
other reason (a shard refused, say) does the same.

**Never remove the egress generator's `get` on the login shards** once the
sharded layout has run. Where it has run (another shard exists, or
`squid-reads` does), a shard it may not read (403) is treated as possibly
holding logins: nothing is written, with the same alert. On a cluster that
never had the shards, a 403 still means empty, as before. But a fresh process
that can read none of the shards and finds no `squid-reads` can't tell the
two cases apart.

**AI provider hosts in a box's extras.** In the operator's egress settings,
a box's `extras` may name any host, an AI provider's included. On a split
box limited to its lists (not the open web), both of its logins may reach its
extras, the agents' as well as the controller's. So an AI host put in extras
is reachable by the agents directly, not only through the controller's
gateway. On the open web, the agents' login is still refused the AI hosts. That's exactly what the
per-box layout on main does, and the shared and sharded layouts keep it that
way on purpose, so that changing layout never changes what any login
reaches. To keep a box's agents off a provider's host, leave it out of the
box's extras.

**The way back from `sharded`**, without a setting:

1. Keep the shards mounted, and have squid's wrapper set `squid-reads` to
   `login-shards: "0"`.
2. The generator moves every login back into `squid-passwd`, changing none,
   and empties the shards. It logs `the unsharding layout`, then `the shared
   layout (squid is leaving the login shards, and they're empty)`.
3. Only then unmount the shards and delete `squid-reads`.

## Operator commands

Run them in the controller pod, with the same configuration and database. They
queue desired state for the running reconciler.

```sh
switch-hosted-controller --config /etc/switch-hosted/controller.json list
switch-hosted-controller --config /etc/switch-hosted/controller.json status <machine-id>
switch-hosted-controller --config /etc/switch-hosted/controller.json stop <machine-id>
switch-hosted-controller --config /etc/switch-hosted/controller.json start <machine-id>
switch-hosted-controller --config /etc/switch-hosted/controller.json delete <machine-id> --confirm-machine-id <machine-id> --retain-volume
switch-hosted-controller --config /etc/switch-hosted/controller.json --gateway-config /etc/switch-hosted-gateway/gateway.json upgrade <machine-id> --confirm-instance-id i-0123456789abcdef0
```

Every new instance of a machine launches from the configured image, as
`gateway.json`'s `instance_type`: a relaunch for new user data, a recovery, or
a retained machine starting again moves it onto a new `image_id` and instance
type, keeping its disk. So does a stopped machine starting again: if its
instance was launched from another image or as another type, the controller
terminates it and launches a new one on the same data volume instead of
starting it. A running machine is not stopped for this; it moves at its next
start (machines stop after `HOSTED_IDLE_STOP_MINUTES` without a session). An
instance whose data volume is not yet marked to survive termination is started
as it is and moves at a later start.

To move a machine onto the configured image and type now, without waiting for
it to stop:

1. `stop` it, and wait for `status` to report `observed_state` `stopped`.
2. Terminate its instance (`instance_id` in `status`) with the EC2 API or
   console, and wait until it is terminated and the data volume is detached.
3. `upgrade` it with `--gateway-config` and the terminated `instance_id`.
   Without `--gateway-config`, `upgrade` keeps the machine's instance type.
4. `start` it. Its next instance launches on the same data volume.

On a server whose Core runs the machine, Core may ask for it to run again
while it is stopped; move it when no agent needs it.

`allowed_instance_types` may change while machines exist: add the new type,
set it in `gateway.json`, move every machine as above, and drop the old type
once `list` reports `instance_type_allowed` true for each. IAM refuses to
launch a dropped type but not to start an existing instance of one, so a
machine left unmoved keeps running it. The other placement settings
(installation, region, zone, subnet, security groups, root device and volume
sizes) are bound to the state database and cannot change. A queued command is not confirmation that
AWS has done it. Deletion needs `--confirm-machine-id` and exactly one of
`--retain-volume` or `--delete-volume`. Deleting a machine does not remove
snapshots, roles, the NAT gateway or the controller's database.

## Stop and isolate a machine

Use this to cut one machine off at once, for instance one you suspect is
compromised or misused, while keeping its data disk to look at. Its owner
cannot start it again, and neither can a message to one of its agents.

The hosted controller's own `stop` does not hold: the controller takes the
machine's desired state from Core on every poll, so the owner's Start or Retry
undoes it. What holds is moving the instance onto the isolation security group,
the Terraform `isolation_security_group_id` output, which allows no traffic
either way. The controller treats an instance with any security groups other
than the configured ones as needing attention and makes no further call on it:
it does not start, stop, terminate or replace it, whatever Core asks, and its
IAM role cannot change an instance's groups back. Core then shows the machine
as needing repair and refuses to claim it.

You need AWS credentials in the machines' account that can modify instance
attributes, stop instances and create snapshots, and `kubectl exec` into the
hosted controller and Switch Core pods. Below, `ctl` stands for
`switch-hosted-controller --config /etc/switch-hosted/controller.json` in the
controller pod and `core-admin` for `switch-cloud-machine` in a Core pod.

Use `core-admin stop` only once every Core pod runs a version that has it. A
pod still on an older version, during a rollout for instance, sees the machine
as stopped by its owner, and its Start or a new claim starts it again.

1. Find the machine. `core-admin find --owner-email <email>` lists the
   person's machine and its `machine_id`. `ctl status <machine-id>` gives its
   `instance_id` and `data_volume_id`.
2. Isolate it:

   ```sh
   aws ec2 modify-instance-attribute --instance-id <instance-id> --groups <isolation-security-group-id>
   ```

   Within one poll `ctl status` reports `observed_state` `needs_attention`
   with "instance security groups differ from immutable spec", and Core shows
   the machine in error. Its controllers stop reporting.
3. Stop it in Core, so that nobody can start it again even once its
   security group is put back: `core-admin stop <machine-id> --reason "<why>"`.
   The reason goes to the server audit log.
4. Stop the instance with EC2. A security group change does not always end
   connections already open, and a stop does:

   ```sh
   aws ec2 stop-instances --instance-ids <instance-id>
   aws ec2 wait instance-stopped --instance-ids <instance-id>
   ```

   **Never terminate it.** A terminated instance is not checked for its
   security groups, so the controller would launch a new instance on the
   same data disk, with the regular security group.
5. Snapshot the data disk. It stays attached to the stopped instance.

   ```sh
   aws ec2 create-snapshot --volume-id <data-volume-id> --description "isolated machine <machine-id>"
   ```

While the machine is isolated, leave the controller's `stop`, `start`,
`delete` and `upgrade` alone and do not detach the disk. The owner sees
"Stopped by an administrator" in Switch Console, with nothing to click, and
the machine's agents answer that an administrator stopped their device.

An installation applied before the isolation group existed gets it from the
next Terraform apply. To isolate a machine before then, create a security
group in the machines' VPC and delete the allow-all egress rule AWS adds to
every new group; check that `describe-security-group-rules` lists no rule for
it.

### Release or retire it

To give the machine back:

1. Move the instance back onto the worker security group, the Terraform
   `worker_security_group_id` output, first. The instance stays stopped.
   Released while still isolated, the machine goes back to needing repair,
   which its owner cannot clear.
2. `core-admin release <machine-id>`. It clears the error, and within one
   poll the machine is stopped as though its owner had stopped it.
3. The owner presses Start in Switch Console, which starts the same instance
   on the same disk. A message to one of its agents does not start it.

Not releasing it is safe to leave: while it is stopped by an administrator,
Core keeps its disk past any retention and starts nothing, and the snapshot
stays until you delete it.

## Machine lifecycle

When the last managed agent leaves a user's machine, its box is scaled to
zero, or a v1 machine's instance terminated, and its disk kept for
`HOSTED_DISK_RETENTION_DAYS`. A new agent in that time starts the machine again
on the kept disk; after it, the disk is deleted and the machine with it.

An idle machine is put to sleep after `HOSTED_IDLE_STOP_MINUTES`: its
controller reports no running session and nothing kept it active. A message
addressed to one of its agents wakes it, and the room is told so. A machine its
owner stopped stays stopped.

A box is never rebooted by the agent; a new box image is rolled out by the
platform. The box operator moves a box onto it only while it's asleep, so
Core puts each box still on an older image to sleep itself, at its first
quiet spell: no turn running on its agents and none for 5 minutes, sessions
open or not, and awake for 5 minutes. Once the operator has moved it, Core
wakes it again on the new image; a box that slept on its own isn't woken. A
box that never goes quiet is made to take the update by its deadline, set
per update by its urgency in `HOSTED_BOX_UPDATE`: `critical` at once,
`high` within 4 hours, `low` (the default, for a target the operator reports
with no setting) within 2 days.

- `high` and `low`: the owner is emailed an hour before, once per box and
  update, and the deadline counts from when the operator first named the box
  movable (its turn), if that is after publication. The stop never comes
  sooner than an hour after the notice.
- `critical`: nobody is emailed. A box with no reply running stops straight
  away; a running reply is cut 15 minutes after Core first finds the box due.

A box behind on a critical update never starts on its old image. A message
to one that's asleep and not yet moved holds its wake: Core asks the operator
to move it first (the operator asks Core every 5 seconds while it knows of
boxes behind on critical or a held wake, and at least every 25 seconds
otherwise), and wakes it as soon as it runs the new image. If it isn't moved within
2 minutes (the operator down, say), Core wakes it on the old image anyway and
raises an alert, so nobody is left without their agents. Only a box known to
be behind (it runs an update Core kept, older than a critical one up to the
current target) is held; one whose image Core doesn't know wakes as usual.

When an update is published on top of another, every box goes to the newest
image, at the highest urgency among the updates it hasn't received yet: a box
still behind a critical update is handled exactly as for a critical update
(no move cap, no email, a running reply cut 15 minutes after it's due,
the same limits), while a box already
past it takes the newest update at its own urgency. A box's deadline is never
later than any of those updates' own. Core keeps the last 20 targets it has
seen, with their urgency (`HOSTED_BOX_UPDATE`'s, else the operator's
`rollout.urgency`), and a box on an image it doesn't know counts as behind on
all of them.

Each time the rollout is stopped or paused and then goes on, every box's
clock starts again (its turn and its notice time), whether or not Core saw
the hold, and a notice time over about two hours old no longer counts: the
notice above runs again before any deadline stop. No second email is sent. Nothing is stopped while the operator holds its
rollout, nor while an operator that has named its movable boxes before is
quiet or reports without them (for up to 2 hours of the latter). One sweep
stops at most `HOSTED_BOX_UPDATE_STOPS_PER_SWEEP` quiet boxes and
`HOSTED_BOX_UPDATE_DEADLINE_STOPS_PER_SWEEP` at a deadline; the rest wait for
the next sweep. A box stopped for an update a newer one replaced is woken
once it runs either image.

The operator checks every wake of a box on the new image: it must come ready
within `rollout.ready_within_s` (15 minutes) and stay ready for
`rollout.soak_s` (5 minutes) without a break, with Core reporting its
controllers connected and no container restart. Failed wakes count towards
`rollout.stop_after_failures` (3) or `rollout.stop_failure_share` (2%) of the
wakes checked, whichever is more, at most one per owner; reaching it stops the
rollout and Update is no longer offered. A box moved back because it didn't
start after its owner pressed Update counts as a failed wake too. To carry on after a stop, set `rollout.resume` to a new word.
There are no canary boxes: a low or high update moves every asleep
box from its first pass on the new target, and each owner can press Update in
Settings › Devices as soon as the target is published (not while the rollout
is paused or stopped). An older configuration's `rollout.canary` and
`rollout.canary_needs_core` are accepted and ignored, with one warning.
A box that never comes ready on the new target is stuck, and goes back by
itself: once it's asleep (Core puts it to sleep if it isn't), the operator
moves it back to the image it ran before its move (saved before the move),
at most 50 a pass, never to an image `allowed_images` doesn't name. Its wakes
are held meanwhile, and the room is told it's being updated. Core then clears
the error its failed start left and wakes it only if a message or its owner
was waiting; other boxes stay asleep on the old image. A box moved back is
never moved to that target again, a resume included, until a new target. A
box that came ready on the target before failing (a crash loop, or unhealthy)
isn't moved back, since the new image may have changed its disk: it gets a
warning for a person, as does one with no allowed image to go back to. One
moved back that doesn't come ready on the old image either is never moved
again, and is listed in its target's paging alert. Boxes moved back from a
critical update stay listed on the Alerts tab until each runs that target or
a newer one.

Deploy Core before the operator: with an older Core, the operator still
moves stuck boxes back, but Core neither holds their wakes nor clears their
errors, and boxes with no room count as failures and are moved back.

No room isn't a bad image: while a box the rollout moved is waiting for room,
the rollout moves nothing more (the capacity pause, which pages), that box's
failure doesn't count towards the stop, and Core retries its start on the new
image after 10, 30 and 60 minutes, then hourly for a day. Then its owner is
told in plain words, with Retry, and the box gets a warning. The pause ends
once the box comes up, is deleted, or stops waiting: Core has given up its
retries, or the box is asleep with nothing starting it. Moves then go on.

Only boxes that ran well before their move count towards the stop. One pass
moves at most `rollout.max_moves_per_pass` boxes (150) for a low or high
update. The operator's progress is saved in the `box-rollout` ConfigMap:
`state` (the moves, in the shape older operators read) and `progress` beside
it (the counts and the wakes being checked).

A v1 machine installs security updates every day and reboots itself
within 7 days of one that needs a reboot, a new kernel say, even while sessions
run ([machine/README.md](machine/README.md), "Security updates and reboots");
its controllers stop reporting for the minute or two the reboot takes.

| Setting | Default | Meaning |
|---|---|---|
| `HOSTED_LAUNCH_CAPACITY` | 0 | Boxes at once. 0 disables. v1 machines are not counted. |
| `HOSTED_IDLE_STOP_MINUTES` | 120 | Idle minutes before a machine sleeps. 0 disables. At most 1440. |
| `HOSTED_DISK_RETENTION_DAYS` | 7 | Days a disk is kept after its last agent leaves. 1–90. |
| `HOSTED_BOX_UPDATE` | unset | JSON `{image, urgency, published_at}` for one box image update (`critical`, `high` or `low`), ignored once the operator's target is another image. Unset: the operator's target, as `low`. |
| `HOSTED_BOX_UPDATE_STOPS_PER_SWEEP` | 20 | Boxes one sweep (every 15 seconds) puts to sleep for an update at a quiet spell. 1–10000. |
| `HOSTED_BOX_UPDATE_DEADLINE_STOPS_PER_SWEEP` | 50 | Boxes one sweep puts to sleep at an update's deadline, a budget of its own. 1–10000. |
| `HOSTED_BOX_UPDATE_CRITICAL_STOPS_PER_SWEEP` | unset | Boxes behind on a critical update one sweep puts to sleep. Unset: no limit, because a critical update puts speed first. The trade-off is that every node may pull the new image at once. Set it only as a safety valve. |

A machine that does not start, or whose controller does not report, within 10
minutes goes to error. Use Retry in Switch Console. A box in error whose
controller never enrolled holds nothing worth keeping: 30 minutes after it
failed, whatever `HOSTED_IDLE_STOP_MINUTES` is, it is released and deleted,
unless its person is still setting it up (no agent yet, claimed less than
`HOSTED_ONBOARDING_GRACE_HOURS` ago, a day by default) or
`HOSTED_IDLE_STOP_MINUTES` is 0.

## Moving to one machine per user

A machine used to belong to one workspace. It now belongs to its owner and
runs a controller per workspace. To upgrade:

1. Bake an image from this `machine/`, which reads bundle version 5, set it as
   `image_id`, and deploy it before or with the new hosted controller: a
   running machine on an older image is relaunched from the new one at its
   next revision.
2. Replace `tenant_id` in `controller.json` with `allowed_tenant_ids`: the
   old workspace's id in a list to keep cloud machines to it, or `null`.
3. Upgrade Core. Each machine keeps its id, its controller and its agents.
   The migration refuses to run while one user has machines that are not
   deleted in two workspaces.

## Moving off machine slots

Machines used to borrow one of a fixed pool of slots, each an IAM role and an
assignment secret the machine read its bundle from at boot. A machine placed on
a slot cannot move off it: its image reads the slot's secret, which is gone.
Before upgrading an installation that has cloud machines:

1. Remove every cloud agent in Switch Console and wait until Core shows no
   cloud machine, or remove the machines in Core directly.
2. Terminate their instances and delete their data disks.
3. Delete the hosted controller's state database, or let it start: it forgets
   a slot-era database whose machines are all deleted, and refuses one that
   still has a live machine.
4. Apply Terraform, which removes the slots' roles, and delete the slots'
   assignment secrets and their KMS key yourself.
5. Bake an image from this `machine/` and set it as `image_id`.

## GitHub connections

GitHub connections are not part of cloud machines. To let users link their
GitHub account and grant agents repositories, set up the GitHub App with
`switch-connector-apps` (see "Accounts, organizations and connector apps"),
or in the chart with
`switchCore.githubConnectionsSecret` and `switchCore.githubAppPrivateKeyPath`
([GitHub App setup](../../docs/old/github-app-setup.md)). Register
`<GATEWAY_PUBLIC_URL>/gateway/provider-connections/github/callback` as the
App's callback, with expiring user tokens. Sign-in flows live in the Switch
API process, so run it with one replica. Keep query strings out of every
access log in front of the callback: its URL carries a single-use OAuth code.

## The cluster report and box facts

Two switches on the box scaler, both off by default, for the operator's
Machines tab and its alerts. Turn each on only once Core accepts it.

- **`SWITCH_SCALER_REPORT_BOX_FACTS=1`**: each observation also carries the
  box's container restarts since Core last accepted one, and the node it runs
  on. It needs the eviction watch, and reuses the pods the watch lists. The run
  script passes `restart_counter_from_env(env)` to `box_scaler.run(box_facts=...)`.
- **`SWITCH_CLUSTER_REPORT=on`**: every 30 s the scaler posts
  `/hosted-controller/cluster`. That's each agents machine's zone, memory used
  (metrics-server) and booked (box pods' requests) as shares of allocatable,
  and its safety-check state. It also covers the listed shared services' ready
  and wanted copies. It needs `SWITCH_CLUSTER_PROXY_NAMESPACE` and
  `SWITCH_CLUSTER_OPERATOR_NAMESPACE`, and optionally
  `SWITCH_CLUSTER_OPERATOR_DEPLOYMENT` (the operator's Deployment name, by
  default `hosted-controller`) and `SWITCH_CLUSTER_DATADOG_NAMESPACE` (lists
  kube-state-metrics). The run script passes
  `cluster_watch_from_env(kube._call, core, env, box_pods=...)` to
  `box_scaler.run(cluster=...)`, where `box_pods` returns the pods the eviction
  watch listed this pass (`watch.last_pods`). Booked memory then needs no
  cluster-wide pod read.

A listed service is read from its Deployment's own `spec.replicas` and
`readyReplicas`. The autoscaler and kube-state-metrics exist only in some
clusters, so a 404 on either leaves it out of the report. A 404 on any other
service is reported as short.

The extra reads are in `placer/cluster-report-rbac.PROPOSED.yaml` in the deployment repository, for review
before they're applied. They're for the hosted controller's account
(`switch-hosted-controller` in `switch-hosted`):
- `list` on nodes, and `get` on node totals in `metrics.k8s.io`;
- `get` on each listed Deployment by name, one Role per namespace.

Nothing is written, there's no cluster-wide pod read, and there's no `list`
on Deployments.

**Alerts** (`Cluster report ALERT`, the workers; both page, and the report is
tried again every round):

- *too large for Core or a proxy in front of it (413)*: a proxy's body limit
  below Core's own (4 MiB). Raise the proxy's limit on
  `/hosted-controller/cluster`.
- *Core refused it (422)*: Core read the report and refused it whole. Usually
  more nodes than that Core takes (5,000; 200 before the raised limits), or a
  field it doesn't know: the workers are newer than Core. Deploy the current
  Core, or roll the workers back to Core's release. The Machines tab shows the
  last report Core accepted until then.

## Accounts, organizations and connector apps

The dashboard has no pages for the platform operator. What spans the whole
deployment, rather than one organization, is done with commands in a Switch
Core pod, as `switch-cloud-machine` is, with the same configuration. Each
change goes in the server's audit log as made by a platform operator
command, with no account named. Below, `core` stands for
`kubectl exec -it <core-pod> --`; use `-i` without `-t` to pipe something
in.

- `switch-orgs list` prints every organization: its id, slug and name, its
  organization admins' e-mails, and its workspaces with their ids and how
  many people each has. It changes nothing.

  ```sh
  core switch-orgs list
  ```

- `switch-accounts` lists, creates and deletes accounts, signs one out
  everywhere, and makes one a platform operator or a regular account again.
  `create` puts the account in no workspace: it signs in to an empty start
  page until an invitation or a domain join places it. The password is read
  from standard input, or from `--password-file`, never from the command
  line; on a terminal it is asked for twice.

  ```sh
  core switch-accounts list --operators
  printf '%s' "$PASSWORD" | kubectl exec -i <core-pod> -- switch-accounts create <email> --name "<name>"
  core switch-accounts sign-out <email>
  core switch-accounts grant-operator <email>
  core switch-accounts revoke-operator <email>
  ```

  `delete` is a dry run unless given `--execute`: it shows the workspaces
  the account leaves, the organizations it stops being an admin of, and in
  each workspace its agents, devices, open chats, API keys and service
  connections, and what passes to another admin. It refuses while the
  account owns agents, devices or open chats, which only a running server
  can remove: an admin of the workspace, or the person, removes them
  first. With `--execute` you type the account's e-mail to confirm, on a
  terminal; `--yes` skips that. Either way it looks again just before
  deleting, and deletes nothing if the account has changed since it was
  shown.

  ```sh
  core switch-accounts delete <email>
  core switch-accounts delete <email> --execute
  ```

- `switch-connector-apps` sets up the apps connectors sign in through, for
  every workspace. On a deployment with one organization its admins can do
  this in the dashboard too; with several, this is the way. `set` checks the
  app with the vendor and saves it only if the vendor accepts it. Its JSON
  file, `app.json` below, holds `client_id`, the secrets the app has
  (`client_secret`, and for GitHub `private_key`) and `replace`, true to
  switch to a different app. Pipe it in rather than copying it into the
  pod. Nothing the command prints is a secret.

  ```sh
  core switch-connector-apps list
  kubectl exec -i <core-pod> -- switch-connector-apps set github --file /dev/stdin < app.json
  core switch-connector-apps remove <service>
  ```

  `set` and `remove` take effect in every Core pod at once; there is no dry
  run.

- `switch-promote-org-admin` is break-glass: it makes someone an admin of an
  organization whose admins can't, for example when none is left who can
  sign in. They must already be in one of its workspaces. It is a dry run
  unless given `--execute`, and needs `--reason`, which the organization's
  admins read in its audit log, where the change is recorded as platform
  access. They, and the person promoted, are e-mailed. An organization whose
  admins are kept in WorkOS is refused: make them an admin there.

  ```sh
  core switch-promote-org-admin <organization-id-or-slug> <email> --reason "<why>"
  core switch-promote-org-admin <organization-id-or-slug> <email> --reason "<why>" --execute
  ```
