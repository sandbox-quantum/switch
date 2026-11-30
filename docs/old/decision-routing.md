# Decision routing (auto-route): setting it up and what rooms do

Auto-route lets Switch pick the agent that answers a message that tags nobody.
In a room with `!auto-route on`, a person's untagged message that no follow-up
or assigned agent took is sent, with the room's recent context, to a decision
service, which names one of the room's agents or nobody. The service itself
(`decision/`, image `switch-decision`) is documented in `decision/README.md`;
this page covers how a server and its workspaces choose one, and what a room
does when there is none or it fails.

## Turning it on for a server

Auto-route needs two feature flags, `follow_the_conversation` and
`decision_routing`, in `FEATURE_FLAGS_ENABLED`. With the flag off the server
offers nothing of auto-route, so a deployment can run a release that has it
without anyone seeing it:

- nothing is ever sent to a decision service;
- the decision settings routes (`/gateway/decision-settings`, its `/test`) and
  `PUT /gateway/rooms/{id}/auto-route` are not mounted, so they answer 404;
- a room's detail carries no `auto_route`, so Console and the dashboard show
  no auto-route section;
- Console offers no **Settings → Message routing**;
- `!auto-route` is not a command: it gets "Unknown command", and it is missing
  from `!help`, Console chat's command list, the Slack manifest Switch offers
  for a team's own app, and the Discord and Telegram command menus.

Turning the flag off deletes nothing. A workspace's choice of backend and each
room's auto-route and triage agent are kept, and apply again once the flag is
back on.

## The server default

The server's own decision service is the default for every workspace that
has not chosen one:

| Setting | Meaning |
| --- | --- |
| `DECISION_ENDPOINT_URL` | The decision service. Its base URL (`http://host:8230`) or its `/decide` URL both work. The bundled Helm chart (`decision.enabled`) and the compose `decision` profile set it. |
| `DECISION_API_KEY` | Sent as the bearer token, when the service requires one. |
| `DECISION_TIMEOUT_SECONDS` | How long one decision may take (default 7), for every workspace's backend. The default is the server's decision service's own deadline (`DECISION_DEADLINE_S`, 6 s) plus about a second for switch-core's queue and the network, so switch-core never gives up on an answer the service is still allowed to give; keep it above that deadline. |
| `DECISION_BREAKER_FAILURES`, `DECISION_BREAKER_COOLOFF_S` | The breaker in front of the decision service: after this many decisions in a row get no usable answer (default 5), each process stops asking for this many seconds (default 300). See "Turning auto-route off". |
| `DECISION_BEDROCK_ENABLED` | Whether a workspace may choose Haiku on Amazon Bedrock (default off), read only when the decision service doesn't list its backends in `/health` (one older than the release that reads them). A service that lists them decides alone; see "What a workspace is offered". |
| `DECISION_PENDING_MAX_AGE_SECONDS` | How long a message may wait for a decision, across a restart or an outage, before it is dropped rather than answered late (default 120). |
| `DECISION_SWEEP_CONCURRENCY` | How many workspaces' waiting decisions each process's sweep settles at once (default 4, 1 to 64). |

With no `DECISION_ENDPOINT_URL`, there is no server default: auto-route is
unavailable in every workspace until its admins choose a backend, and none of
the models the server's decision service runs is offered.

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

## Each workspace's choice

A workspace's admins (its owners and admins, and the server operator) choose
in Switch Console → Settings → Message routing. Switch stores one row per
workspace (`decision_settings`); no row means the server default.

- **Server default**: whatever the server is configured with, named by the
  model its decision service runs ("Server default: Qwen3 235B (Bedrock)").
  "Use server default" deletes the workspace's row.
- **The server's self-hosted model** (`self_hosted`): the model the server's
  decision service runs on its own model server (`X-Decision-Backend:
  systemone`). Room context stays with the server.
- **Gemini** (`gemini`): Gemini in the server's decision service
  (`gemini_decision`), which falls back to another model when Gemini is slow
  if its operator configured one; Console names the fallback and after how
  long.
- **Claude Haiku (Bedrock)** (`haiku_bedrock`): Haiku on Amazon Bedrock, on the
  server's AWS credentials; no key is stored.
- **Claude Haiku with your Anthropic key** (`haiku_anthropic`): the
  workspace's Anthropic key, sent per request to the server's decision
  service, which calls Anthropic with it.
- **Your own endpoint** (`endpoint`): the workspace's own decision service, a
  URL and an optional key sent as its bearer token. That workspace's room
  context goes there, by its admin's choice; no other workspace is affected.
- **None**: auto-route is off in the workspace's rooms, even with a server
  default. Rooms behave as they do without it.
- **Confidence threshold**: between 0 and 1, sent to the service as the
  confidence it needs to name an agent. Empty leaves it to the service, which
  applies the threshold of the backend that answered; Console shows that
  default beside the field. Where the service picks by lead instead
  (`DECISION_MIN_LEAD`, see the decision service's README), a workspace
  threshold puts that workspace's decisions back on the threshold.

### What a workspace is offered

The choices that run in the server's decision service are offered as that
service says. switch-core reads the service's `/health` when an admin opens,
saves or tests the page (kept for 15 seconds):

1. **It lists `backends`**: a choice is offered iff its backend is listed
   (`systemone`, `gemini_decision`, `bedrock`, `anthropic`), and the labels,
   models, default thresholds and fallbacks Console shows come from there.
   `DECISION_BEDROCK_ENABLED` is not read.
2. **It answers without `backends`** (a decision service older than this):
   Haiku with a workspace's key is offered, Haiku on Bedrock only with
   `DECISION_BEDROCK_ENABLED`, and neither the self-hosted model nor Gemini.
3. **It can't be read** (unreachable, an error status such as the 503 a
   service answers while its model server is down, or a body that isn't its
   health): nothing new is offered, a saved choice can be kept and re-saved,
   and the page says why. Test still runs, since it shows for itself whether
   the backend answers.

Deciding a message never reads `/health`. A saved choice the service has
stopped running is a failed decision (counted, and told to the room as
below), not a quiet switch to another model.

A saved choice this release doesn't know (a newer release wrote it, during a
rolling deploy or before a rollback) turns auto-route off in that workspace,
with a warning in the log and on the page, rather than sending its rooms
anywhere it didn't choose.

A saved key is encrypted under the server's keys (`SECRET_KEYS`, re-encrypted
on rotation like every other stored secret) and only its last four characters
are ever shown. A key the server can no longer decrypt still loads, shown as
set but unreadable, so an admin can save a replacement; until then that
workspace's decisions fail (see below).

A save applies to the workspace's next decision with no restart: the process
that saved it at once, the others within a few seconds.

**Test** runs one fixed sample decision (three made-up agents and a deploy
question, nothing from any room) against the values entered, saved or not, and
shows the pick, the confidence and the time it took, or why it failed: not
reachable, timed out, key refused, an answer that is not a decision, a backend
the service cannot run (or doesn't list), or nothing to test. It works for
every choice, the server default included.

The same settings are served by the gateway API, for that workspace's admins
only: `GET`, `PUT` and `DELETE /gateway/decision-settings`, and
`POST /gateway/decision-settings/test`.

## In a room

`!auto-route on` and the auto-route toggle on the room page (Console and the
gateway, `PUT /gateway/rooms/{id}/auto-route`) set the same switch. Turning it
on is refused, with the reason and who can fix it, where it cannot act: the
workspace resolves to no backend. A room's detail reports
`auto_route: {on, available, reason, fallback_agent, fallback_agent_name}`,
or null on a server with the flag off.

### Who can change it

- **Turning auto-route on or off** takes write access to the room, the same as
  `!follow-ups` and `!assign-agent`: its owner, a workspace admin, or anyone
  on a room everyone may write to. In chat, anyone who can post in the room
  may send `!auto-route on|off`. In Console and on the gateway's room page the
  toggle follows the room's `can_write`, and is shown disabled, with the
  reason, to someone who can see the room but not write to it. The API
  answers 403 without write access.
- **Naming or clearing the triage agent** takes the room's owner or a
  workspace admin (the room's `can_manage`), because it chooses an agent that
  gets messages nobody addressed to it. `!auto-route fallback @agent|off` from
  anyone else is refused with a reply saying who can; the picker in Console
  and on the gateway is read-only for them ("Only the room's owner or a
  workspace admin can change this"); and a `PUT` carrying `fallback_agent`
  answers 403. Anyone may see which agent it is.
- **Choosing the workspace's decision backend** stays with workspace admins
  (above).

### When there is no backend

Nothing changes from a room without auto-route: tags, aliases, roles, direct
rooms, follow-ups (in threads too) and the assigned agent all work, and no
message content is sent anywhere.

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
  so it knows why it got it. It cannot be the room's assigned agent, which
  already gets every untagged message before auto-route is asked.
  `!auto-route fallback off` clears it.
- **Thread replies too.** In a room with auto-route on, a reply in a thread
  is decided like any other untagged message: the follow-up rule that sends
  it to the agent that spoke there last is skipped. So while the backend is
  failing, a reply in an agent's thread that doesn't tag it goes to the
  room's triage agent if one is named, and otherwise to nobody, with the
  notice above; in a room without auto-route it would have reached that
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
threads too), the assigned agent and one-to-one rooms work, tags work as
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
| `backend`, `candidates` | Which kind of backend was asked, and about how many agents. |
| `model`, `model_choice`, `confidence`, `threshold` | What the model picked and how sure it was, against the threshold. |
| `answered_by` | The decision service's own name for the backend that answered (`bedrock_openai`, `systemone`, `gemini_decision`, `bedrock`, ...), when it says: with `gemini`, `bedrock` means its fallback answered. |
| `latency_ms`, `model_ms`, `wait_ms` | The whole request as Switch timed it; the model's own time as the backend reported it; and the time from the person's message to this record. |
| `failure` | Why the backend gave no usable answer, when it did not. |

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
what happened to it (decided, a follow-up or one-to-one rule, the assigned
agent, or skipped and why, including `gate_closed` while the switch or the
breaker held auto-route back); `switch.decision.killswitch_off` and
`switch.decision.breaker_open` show the switch and the breaker; and
`switch.rooms.routing` counts rooms by routing mode and whether each chose it
or follows a default. None carries a room, agent, workspace or message.

**Health.** With a server default decision service, `/health/ready` reports a
`decision` check, and `switch.health.check{check:decision}` follows it. It
never takes switch-core out of service. A workspace's own endpoint is not
probed; its failures show in `switch.decision.failures{backend:endpoint}`.

**Dashboards and monitors** for all of this are in `deploy/observability/`.

**Product telemetry**, when it is on, counts decisions and failures without
any room, agent or message identifier: `decision_made` and `decision_failed`
in `docs/old/telemetry-events.md`.
