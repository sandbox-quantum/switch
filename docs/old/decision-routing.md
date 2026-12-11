# Decision routing (auto-route): setting it up and what rooms do

Auto-route lets Switch pick the agent that answers a message that tags nobody.
It is one of a room's four routing modes (below). In an Auto-route room, a
person's untagged message that no channel follow-up took is sent, with the
room's recent context, to a decision service, which names one of the room's
agents or nobody. The service itself
(`decision/`, image `switch-decision`) is documented in `decision/README.md`;
this page covers how a server sets one up, what a workspace may set, and what
a room does when there is none or it fails.

## Turning it on for a server

Auto-route needs two feature flags, `follow_the_conversation` and
`decision_routing`, in `FEATURE_FLAGS_ENABLED`. With the flag off the server
offers nothing of auto-route, so a deployment can run a release that has it
without anyone seeing it:

- nothing is ever sent to a decision service;
- the decision settings routes (`/gateway/decision-settings`, its `/test`) and
  `PUT /gateway/rooms/{id}/auto-route` are not mounted, so they answer 404;
- a room's detail carries no `auto_route`, and its `routing` offers no
  Auto-route (`available` false): setting it is refused;
- `!auto-route` is not a command: it gets "Unknown command", and it is missing
  from `!help`, Console chat's command list, the Slack manifest Switch offers
  for a team's own app, and the Discord and Telegram command menus;
  `!routing auto` says auto-route isn't switched on;
- the server's default routing mode is Follow-ups where it would be
  Auto-route.

Turning the flag off deletes nothing. A workspace's settings and default
routing mode, and each room's mode and triage agent, are kept, and apply again
once the flag is back on; meanwhile an Auto-route room works as Follow-ups.

## The server default

The model behind auto-route is the operator's choice: switch-core asks the
server's own decision service, and which model that service runs (and which
it falls back to when that one is slow or fails) is that service's
configuration (`decision/README.md`). Every workspace uses it, except a
workspace on a self-hosted server that set its own endpoint (below).

| Setting | Meaning |
| --- | --- |
| `DECISION_ENDPOINT_URL` | The decision service. Its base URL (`http://host:8230`) or its `/decide` URL both work. The bundled Helm chart (`decision.enabled`) and the compose `decision` profile set it. |
| `DECISION_API_KEY` | Sent as the bearer token, when the service requires one. |
| `DECISION_TIMEOUT_SECONDS` | How long one decision may take (default 7), for every workspace's backend. The default is the server's decision service's own deadline (`DECISION_DEADLINE_S`, 6 s) plus about a second for switch-core's queue and the network, so switch-core never gives up on an answer the service is still allowed to give; keep it above that deadline. |
| `DECISION_BREAKER_FAILURES`, `DECISION_BREAKER_COOLOFF_S` | The breaker in front of the decision service: after this many decisions in a row get no usable answer (default 5), each process stops asking for this many seconds (default 300). See "Turning auto-route off". |
| `DECISION_PENDING_MAX_AGE_SECONDS` | How long a message may wait for a decision, across a restart or an outage, before it is dropped rather than answered late (default 120). |
| `DECISION_SWEEP_CONCURRENCY` | How many workspaces' waiting decisions each process's sweep settles at once (default 4, 1 to 64). |
| `DECISION_DEFAULT_ROUTING` | The routing mode of a room that has not chosen one, in a workspace without a default of its own: `auto_route` (the default), `follow_ups` or `mentions_only`. Helm: `switchCore.decision.defaultRouting`. |
| `DECISION_AUTO_ROUTE_DEFAULT_ON` | Deprecated, replaced by `DECISION_DEFAULT_ROUTING`, and logged as such at startup. `false`, with `DECISION_DEFAULT_ROUTING` unset, reads as `follow_ups`; ignored when `DECISION_DEFAULT_ROUTING` is set. |

With no `DECISION_ENDPOINT_URL`, there is no server default: auto-route is
unavailable in every workspace, except one whose admins set their own
endpoint on a self-hosted server.

switch-core no longer reads `DECISION_BEDROCK_ENABLED`; the decision service
still does, for its own backends.

### The model behind the server default

The bundled Helm chart runs **Strands Decider 4B** (AWS's Strands Decider,
the checkpoint built on Google's Gemma 4 E4B) on one NVIDIA GPU, beside the
decision service. It was chosen on a benchmark of 100 routing scenarios in
four rooms with overlapping agents, a third of them messages nobody should
answer, run on one NVIDIA L4:

| Model | Correct | Wrong picks | Stayed quiet when it shouldn't have | Median |
| --- | --- | --- | --- | --- |
| Strands Decider 4B | 92 | 2 | 6 | 0.27 s |
| Qwen3.5-4B, 4-bit (llama.cpp) | 88 | 9 | 3 | 0.16 s |
| Claude Haiku 5.5 (40-scenario subset, for scale) | 38/40 | 0 | 2 | 1.5 s |

The four-point gap is within noise at 100 scenarios; the wrong picks decide
it. A wrong pick is the failure people notice, an agent jumping into a
conversation that was not for it, and most of Qwen's were exactly that
(answering a message meant for a named person, or people talking among
themselves). Strands Decider's misses are the quiet kind: it stays out, its
confidence usually just under the 0.6 threshold.

- **Switching to Qwen** is one chart value, `decision.modelServer.kind:
  llamacpp`, which runs Qwen3.5-4B on llama.cpp's CUDA server instead (smaller:
  8 GiB of RAM rather than 24). Local compose uses Qwen by default, because it
  runs on a CPU; see `docs/old/LOCAL_DEVELOPMENT.md`.
- **Licence.** Strands Decider is Apache-2.0, but its 4B checkpoint is built on
  Google's Gemma 4 (`google/gemma-4-E4B-it`), whose terms apply to whoever
  deploys it. The weights download from Hugging Face at deploy time, into the
  deployment's own volume; Switch does not redistribute them.
- **Hardware.** One NVIDIA GPU with 24 GB (an L4) and a node with 32 GiB of
  RAM (an AWS g6.2xlarge): the 16 GB of bf16 weights pass through memory while
  they load. With 16 GiB the model took about 10 minutes to start.

## What a workspace may set

A workspace's admins (its owners and admins, and the server operator) set it
in Switch Console → Settings → Message routing. Switch stores one row per
workspace (`decision_settings`); no row means the server default. A workspace
cannot pick a model: the page names the one the server's decision service
runs by default, from its `/health` (kept for 15 seconds), as "Qwen3 235B
(Bedrock)" or the model's name, and nothing when the service can't be read.

- **Server default** (`server_default`): the server's decision service.
  "Use server default" clears the workspace's endpoint, key and threshold.
- **Your own endpoint** (`endpoint`), on a self-hosted server only: the
  workspace's own decision service, a URL and an optional key sent as its
  bearer token. That workspace's room context goes there, by its admin's
  choice; no other workspace is affected. On Switch Cloud (the `switch_cloud`
  feature flag) it is neither shown nor accepted, and an endpoint saved before
  the flag was turned on is not used: the workspace uses the server default,
  with a warning in the log.
- **Confidence threshold**: between 0 and 1, sent to the service as the
  confidence it needs to name an agent. Empty leaves it to the service, which
  applies the threshold of the backend that answered. Where the service picks
  by lead instead (`DECISION_MIN_LEAD`, see the decision service's README), a
  workspace threshold puts that workspace's decisions back on the threshold.

Whether auto-route acts in a room that hasn't chosen is the workspace's
default routing, set on the same page; see "In a room".

### Upgrading from a release with a model picker

Workspaces could once choose among models (the server's self-hosted model,
Gemini, Claude Haiku on Bedrock or with the workspace's Anthropic key) or
**None**. The migration that removes the choice (`5f2c8e1a9d47`) rewrites
each saved model to the server default, keeping its threshold and dropping a
stored Anthropic key, and turns **None** into the server default with the
workspace's default routing set to Follow-ups, so its rooms still don't
auto-route unless they choose to. A release reading such a row before the
migration has run treats a model as the server default and **None** as off.

A value this release doesn't know at all (a newer release wrote it, during a
rolling deploy or before a rollback) turns auto-route off in that workspace,
with a warning in the log and on the page, rather than sending its rooms
anywhere it didn't choose.

An endpoint's key is encrypted under the server's keys (`SECRET_KEYS`,
re-encrypted on rotation like every other stored secret) and never shown,
only whether one is stored. A key the server can no longer decrypt still
loads as stored, so an admin can save a replacement; until then that
workspace's decisions fail (see below).

A save applies to the workspace's next decision with no restart: the process
that saved it at once, the others within a few seconds.

**Test** runs one fixed sample decision (three made-up agents and a deploy
question, nothing from any room) against the values entered, saved or not, and
shows the pick, the confidence and the time it took, or why it failed: not
reachable, timed out, key refused, an answer that is not a decision, or
nothing to test. It works for the server default and, where allowed, the
workspace's own endpoint.

The same settings are served by the gateway API, for that workspace's admins
only: `GET`, `PUT` and `DELETE /gateway/decision-settings`, and
`POST /gateway/decision-settings/test`. `GET` answers `{backend, endpoint,
has_key, threshold, endpoint_allowed, server_default: {label, model},
available, reason}`. `PUT` takes `backend` `server_default` or `endpoint`
(with `endpoint`, `api_key`, `clear_api_key`, `threshold`); any other backend,
a model's name included, is refused with 422 `{"detail": {"code":
"backend_not_offered", "message": ...}}`, and `endpoint` on Switch Cloud with
422 code `endpoint_not_allowed`. `DELETE` returns the workspace to the server
default too.

## In a room: the routing mode

Each room has one routing mode, deciding what happens to a person's message
that tags nobody (`decision/routing.py`, `delivery/conversation.py`). A
message that tags an agent always reaches it, whatever the mode.

| Mode | An untagged message |
| --- | --- |
| **Auto-route** (`auto_route`) | First the channel follow-up (the sender's next message in an exchange an agent has just answered) and the one-to-one rule (the only agent, in a room whose only person sent it); then the decision service picks the agent, or nobody. Thread replies are decided too, rather than followed up. |
| **Follow-ups** (`follow_ups`) | The thread and channel follow-ups, and the one-to-one rule. The decision service is not asked. |
| **Mentions only** (`mentions_only`) | Reaches nobody. |
| **One agent** (`one_agent`) | Reaches the named agent, and no other rule applies. |

Where auto-route cannot act (the server's flag is off, the workspace resolves
to no backend, or whoever runs Switch has paused decisions with the kill
switch or the breaker has opened), an Auto-route room works exactly as
Follow-ups, and no decision is requested; its mode is still shown as
Auto-route, with `available: false` and the reason.

### Where the mode comes from

The room's own choice is its metadata key `routing`
(`{"mode": ..., "agent_id": ...}`). A room without one follows its
workspace's default (`decision_settings.default_routing`, set by a workspace
admin), and a workspace without one follows the server's
(`DECISION_DEFAULT_ROUTING`, default `auto_route`). It is resolved whenever
it is read, so changing a default moves every room that never chose, at
once. A default cannot be One agent. An agent leaving a One agent room
returns the room to the default.

### Setting it

- **In the room**: `!routing` shows the mode and whether it is the room's own
  choice, the workspace default or the server default.
  `!routing auto|follow-ups|mentions|one-agent @agent|default` sets it, and
  the reply names the new mode. The older commands are aliases:
  `!auto-route on` / `off` set Auto-route / Follow-ups, `!follow-ups on` /
  `off` set Follow-ups / Mentions only, `!assign-agent @agent` sets One agent
  and `!unassign-agent` returns a One agent room to the default.
- **Console and the dashboard**: the room's routing control, and the
  workspace default on Settings → Message routing.
- **API**: `GET/PUT /gateway/rooms/{id}/routing`, body
  `{"mode": "auto_route"|"follow_ups"|"mentions_only"|"one_agent"|"default",
  "agent": "<agent name>"|null}`, returning the room's `routing`
  (`{mode, agent: {id, name}|null, source: "own"|"workspace_default"|
  "server_default", fallback_agent, default_mode, default_source, available,
  reason}`, also in the room's detail). Refusals carry
  `{"detail": {"code", "message"}}`: 409 `auto_route_unavailable`, 422
  `agent_required`, `agent_not_for_mode` or `agent_not_in_room`. The
  workspace default is `GET/PUT /gateway/decision-settings/default-routing`,
  `{"mode": ...|null}` (null follows the server's), answered with
  `server_default` beside it. `PUT /gateway/rooms/{id}/auto-route` is kept
  for a release, mapped onto modes (`on` true is Auto-route, false
  Follow-ups); a body with only `fallback_agent` changes only the triage
  agent. The room detail's `auto_route` is kept for a release too, derived
  from the mode.

Auto-route is refused, with the reason and who can fix it, where it cannot
act.

### Who can change it

- **A room's mode**, and **its triage agent**, take the room's owner, a room
  admin or a workspace admin (`room_policy`'s "configure"). Anyone else who
  tries in chat is told who can, and the API answers 403. Anyone who can see
  the room may read them.
- **The workspace default**, and the workspace's decision settings, take a
  workspace admin.

### Posts with files

A person's untagged post of one or more files with a caption is decided like
a text message, its caption being the text, and the agent picked gets the
whole post: the caption and every file, as one message (`routed_reason:
"decided"`, or `"fallback"` for the triage agent). A post of several files is
decided once all of them have arrived, or once the wait for the rest is over.
The decision service is told the files' names and whether each is an image
(`attachments`), and so is it about earlier messages in the context that
carried files; one with no caption goes as its files alone.

A post with no caption follows the room's other rules (follow-ups, the
one-to-one rule, the room's one agent) and otherwise reaches nobody: the
decision service is not asked about a post with no words. It is counted as
skipped (`switch.decision.untagged`, outcome `skipped_file_without_text`) and
logged.

### Upgrading

Before routing modes a room had three switches in its metadata:
`auto_route_on` (on, off, or not chosen), `follow_ups_off` and
`main_agent_id`. Migration `3f7ef60b3c12` gives every room the mode that
behaves the same: an assigned agent is One agent (auto-route on beside it did
not act); auto-route on is Auto-route; off is Follow-ups, or Mentions only
where follow-ups were off too; a room that never chose follows the defaults.
The older keys are left in place, and every change of mode writes them to
match, so a release from before it reads each room the same way during a
rolling deploy or after a rollback; a room without `routing` is read from
them for one release. Before upgrading, print what the migration will do to
each room, changing nothing:

    uv run --project core python -m switch_core.routing_migration_dryrun

It lists each workspace's default and backend, each room's switches and the
mode it gets, and a note wherever the mode behaves differently (follow-ups
off dropped under Auto-route or the defaults, auto-route on beside an
assigned agent, an assigned agent that is gone).

### When there is no backend

An Auto-route room works as Follow-ups: tags, aliases, roles, direct rooms
and follow-ups (in threads too) all work, and no message content is sent
anywhere.

### When the backend fails

A timeout, a refused connection, an answer other than 200, or an answer that
is not a decision (including one naming an agent that was not a candidate) is
a failure. A decision of nobody is not.

- The message goes to nobody, and the server log names the failure.
- Switch posts "Auto-route is unavailable right now; tag an agent to reach
  it." in the room, at most once an hour per room. The time is kept in the
  room (`decision_notice_at`), so restarts and several processes don't repeat
  it.
- **Triage agent**: a room can name one of its agents with
  `!auto-route fallback @agent` (or from the toggle). While the backend fails,
  the message goes to that agent instead, through the same addressing-policy
  and budget checks as any routed message, marked `routed_reason: "fallback"`
  so it knows why it got it. It cannot be the room's One agent, which
  already gets every untagged message.
  `!auto-route fallback off` clears it.
- **Thread replies too.** In an Auto-route room, a reply in a thread
  is decided like any other untagged message: the follow-up rule that sends
  it to the agent that spoke there last is skipped. So while the backend is
  failing, a reply in an agent's thread that doesn't tag it goes to the
  room's triage agent if one is named, and otherwise to nobody, with the
  notice above; in a Follow-ups room it would have reached that
  agent. People reach it meanwhile by tagging it, which works as always.

### Across a restart

A message waiting for a decision is recorded with the message
(`pending_decisions`) and decided by whichever process gets to it first: the
one that wrote it at once, any other on its sweep every few seconds, or the
same one after a restart. Each is delivered at most once. One still waiting
after `DECISION_PENDING_MAX_AGE_SECONDS` is dropped and logged. The sweep
visits only the workspaces with a message waiting (one query across
workspaces), up to `DECISION_SWEEP_CONCURRENCY` of them at a time, so a
workspace whose backend is slow or failing holds up only its own messages.

## Turning auto-route off, and the breaker

Two things hold auto-route back without anyone changing a room. While either
does, an auto-route room behaves exactly as a Follow-ups room: follow-ups (in
threads too) and the one-to-one rule work, tags work as
always, no message is sent to any decision service, and no "Auto-route is
unavailable" notice is posted. Rooms' own settings are untouched, so when it
lets go, auto-route comes back wherever it was on.

### The operator's switch

```bash
switch-auto-route off --reason "model provider incident"
switch-auto-route status
switch-auto-route on --reason "provider recovered"
```

Run it where switch-core runs, with the same configuration (in Kubernetes,
`kubectl exec` into a switch-core pod). It writes one server-wide setting
(`server_settings`, key `auto_route_disabled`) and announces it on the signal
bus, so every replica follows at once; each also re-reads the setting every
10 seconds, so one that missed the announcement follows within 10 seconds. It
survives restarts: a replica starting while it is off starts off. Each change
is recorded in the server's audit log (`auto_route.turned_off`,
`auto_route.turned_on`, with the reason and no actor), and each replica logs
the change with the reason. A message already waiting for a decision when it
goes off is not sent; its decision record says the operator turned auto-route
off.

It is the server operator's alone: there is no room command or dashboard page
for it, so a workspace admin cannot reach it. Workspace admins and rooms
choose auto-route for themselves as before; the switch overrides them all.

**When to use it:** the decision service or its model provider is failing or
slow for everyone (the "decisions are failing" or "decisions are slow"
monitors, or the breaker staying open), a bad decision model or prompt has
been deployed and is routing messages to the wrong agents, or before a
deployment that should start with auto-route off until it is signed off. It
is the first step of a rollback: turn auto-route off, then fix or roll back
the decision service at leisure.

`switch.decision.killswitch_off` reads 1 while it is off, and the "auto-route
is turned off by the operator" monitor reminds whoever is on call until it is
turned back on.

### The breaker

Each switch-core process has its own breaker. After
`DECISION_BREAKER_FAILURES` (5) decisions in a row get no usable answer from
the server's decision service (a timeout, a refused connection, an error
answer), it opens for `DECISION_BREAKER_COOLOFF_S` (300 s): auto-route rooms
follow the follow-up rules at once instead of waiting out a timeout per
message, with no notices. The failure that opens it posts no notice either.
After the cool-off it lets one decision through as a trial: an answer closes
it, a failure opens it for another cool-off. Each change of state is logged
(`Decision breaker opened: 5 decisions in a row got no usable answer
(timeout, timeout, ...)`, `half-open`, `closed`), and
`switch.decision.breaker_open` reads 1 while it is open or half-open.

A workspace's own endpoint failing does not count: the breaker is about the
server's decision service. While it is open, though, it holds back every
room in that process, a workspace with its own endpoint included. Replicas
trip independently, each on its own failures; with several replicas, read the
gauge with `max` to see whether any is open.

The breaker needs no action: it recovers on its own once the decision service
answers again. If it keeps opening, the decision service is still failing;
turn auto-route off with the switch above while it is fixed.

## What is reported

Auto-route reports through the same channels as the rest of switch-core
(`docs/old/observability.md`). No channel ever carries the message's text, the
room's instructions or a key.

**One decision record per message.** However an undecided message ends,
switch-core writes exactly one log line for it, `Decision routing: …`, at INFO
(WARNING when it expired). With `LOG_FORMAT=json` its fields are an object
under `decision`, and over OTLP they are `decision.*` attributes:

| Field | What it says |
| --- | --- |
| `decision_id` | This decision attempt; also sent to the backend (below). Empty for a message that expired before anyone was asked. |
| `message_key` | The message, as the room knows it. |
| `outcome` | `delivered`, `nobody_chosen`, `nobody_failed`, `triage`, `dropped_not_member`, `dropped_not_allowed`, `expired`, `settled_elsewhere` or `unavailable`. |
| `choice` | The agent that received it, if any. |
| `reason` | Why it reached nobody, in words. |
| `backend`, `candidates` | Which kind of backend was asked (`server_default` or the workspace's `endpoint`), and about how many agents. |
| `attachments`, `attachments_in_context` | How many files the message carried, and how many of the context's messages carried any. |
| `model`, `model_choice`, `confidence`, `threshold` | What the model picked and how sure it was, against the threshold. |
| `answered_by` | The decision service's own name for the backend that answered (`bedrock_openai`, `systemone`, `gemini_decision`, `bedrock`, ...), when it says: `bedrock` behind a `bedrock_openai` default means its fallback answered. |
| `latency_ms`, `model_ms`, `wait_ms` | The whole request as Switch timed it; the model's own time as the backend reported it; and the time from the person's message to this record. |
| `failure` | Why the backend gave no usable answer, when it did not. |
| `error_kind` | What the decision service said went wrong behind it, with `failure` `error_status`: `model_server_timeout` is its own deadline (the record's `wait_ms` is then about 6 s, not switch-core's 7 s timeout), `throttled` the model provider limiting it, `unknown` an answer that names no kind. |

The room and tenant are log fields on the record (`room_id`, `tenant_id`), as
is `decision_id` on every line logged while that message was being decided, so
a search by room finds the record and a search by `decision_id` finds
everything about one decision.

**Following one decision across the hop.** switch-core sends the decision id
as `X-Request-Id` to a decision service. The service logs it as `request_id`
on its own line for the decision, with its model and model time. To follow a
complaint that "my question went to the wrong agent": filter switch-core's logs
by the room, find the record for the message, then search the decision
service's logs for its `decision_id`.

**Metrics.** `switch.decision.*` in the metric catalogue: decisions by backend
and outcome, failures by reason, what the backend said went wrong behind it
(`backend_errors`, from the service's `error_kind`), latency beside model time,
confidence, how each message ended and how long it waited, the size and age of
the waiting queue, and the "unavailable" notices posted. Decisions also carry
the decision service's fallback outcome and the backend that answered
(`fallback`, `answered_by` on `switch.decision.requests`).
`switch.decision.untagged` counts every person's untagged message once by
what happened to it (decided, a follow-up or one-to-one rule, the room's one
agent, nobody in a Mentions only room, or skipped and why, including
`gate_closed` while the switch or the breaker held auto-route back); `switch.decision.killswitch_off` and
`switch.decision.breaker_open` show the switch and the breaker; and
`switch.rooms.routing` counts rooms by routing mode and whether each chose it
or follows a default. None carries a room, agent, workspace or message.

**Health.** With a server default decision service, `/health/ready` reports a
`decision` check, and `switch.health.check{check:decision}` follows it. It
never takes switch-core out of service. A workspace's own endpoint is not
probed; its failures show in `switch.decision.failures{backend:endpoint}`.

**Dashboards and monitors** for all of this are maintained with the
deployment's infrastructure, outside this repository.

**Product telemetry**, when it is on, counts decisions and failures without
any room, agent or message identifier: `decision_made` and `decision_failed`
in `docs/old/telemetry-events.md`.
