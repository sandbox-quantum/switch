# Product telemetry: the event catalogue

What the Switch core server reports about how it is used, where it goes, and
what may never be in it. Design note for `CHOO-2806`.

This is the **product/usage** half of telemetry. The operational half —
structured logging, the export path itself, server health, tracing and
alerting — is `CHOO-2807` and lands first. The two meet at one seam, described
under [What this needs from the export path](#what-this-needs-from-the-export-path).

This is the reference for what the server reports: the events, their exact
properties, and the rule that keeps identifiers out of them. It is enforced
rather than merely documented — `core/switch_core/telemetry/catalogue.py` is the
same catalogue in executable form, and an event that does not match it raises
where it is built. Read them together; the code is authoritative on the shape
and this is authoritative on why.

## What we are trying to learn

Two questions, and they want different shapes of data.

**How much is Switch used, and is it growing?** Counts of users, rooms, agents,
sessions and connectors, over time. These are reported as a daily snapshot.

**How quickly does a new deployment reach value, and where does it get stuck?**
How long from install to a working connector, from install to a room that is
actually being used, and whether one collaboration platform is markedly harder
to set up than another. These are reported as one-time milestone events carrying
elapsed time.

The second question is the one that changes what gets built, so it is worth
being explicit: it requires a per-deployment clock starting at install, and it
requires each milestone to be emitted exactly once, ever.

## Where it goes

The Switch Console already reports to the company OTLP relay, which fans out to
Amplitude (product analytics) and Datadog (operations). The relay holds the
vendor keys; senders carry no credential and are admitted on a client id alone.
The endpoint and the wire format are in
`console/apps/switch-console-desktop/src/main/core/telemetry/` — `config.ts` for
the endpoint, `relay-client.ts` for the payload.

The server reports to the same relay, in the same shape. There is deliberately
no second pipeline: a second one is a second thing to secure, a second consent
story, and a second place for a customer's data to leak from.

The Console's implementation is the reference for the wire format, and its
choices are load-bearing rather than incidental:

- **One OTLP log record per event**, not a metric and not a span. Amplitude
  consumes events; the relay's filter keys on the `event.name` attribute.
- **The event name is sent twice** — as the log record's own `eventName` field
  and as an `event.name` attribute. The relay filters on the attribute and the
  exporter reads the field. Sending only one is dropped silently, with a 200 at
  every hop.
- **A random id on every record**, the `flint.insert_id` attribute: a fresh
  UUID per event, meaning nothing and joining nothing. The relay derives
  Amplitude's dedup key from the record's attributes, so without it two
  identical events from one deployment in the same millisecond (a message
  addressed to two agents of the same runtime, a template attaching two
  documents) would arrive as one.
- **A name prefix per product**, because one Amplitude project holds several.
  The Console sends `switch_console.<event>`; the server sends
  `switch_core.<event>`.
- **Numbers go as `doubleValue`, booleans as `boolValue`.** The relay delivers
  both typed to Amplitude and Datadog — zero and `false` included — so a count
  can be summed and a flag filtered on at the far end. A number sent as text
  arrives as a category instead. The relay's own test suite pins this end to
  end; the tests beside each encoder pin the half Switch controls.
- **Non-finite numbers are refused before sending.** JSON has no NaN or
  infinity, so neither could arrive as a number whatever the relay did with it.
- **At most 100 attributes per record.** The relay drops any record over 128
  and still answers 200. The margin is held by a test over every event, on both
  the server and the Console.
- **At most 16 KiB per event.** The relay drops an event over 32 KiB before it
  reaches Amplitude, because Amplitude refuses a request over 1 MB. It answers
  200 and counts the drop. A test over every event, at its largest possible
  values, holds the margin on both clients; the largest today is about 3 KiB.

### Which Amplitude project

The relay keeps one Amplitude project per environment and files each event
under the one its `switch_trust.env` resource attribute names: `prod`, `staging`,
`dev` or `local`. An event naming none goes to production, and one naming
anything else is dropped and counted. So every event says where it belongs,
even `prod`:

- **The server** sends `TELEMETRY_ENVIRONMENT`. Unset, a released version
  sends `prod`, because every customer's deployment is production, and a
  version that is not a release (one containing `.dev`, as every build of main
  does) sends `dev`, so a development server nobody configured never reports
  as production. A value that is set always wins. Flint's own development
  deployment sets `dev`; `.env.example`, which `just init-env` copies for a
  developer's machine, sets `local`. Any other value stops the server at
  startup. It is set by the Helm chart's `switchCore.telemetry.environment`,
  and forwarded by the standalone compose file.
- **Switch Console** sends one per build: `prod` from a released stable build,
  `staging` from a released canary, `dev` from a packaged build that is not a
  release (a test build, or one packaged on a laptop), and `local` when run
  from source. The release workflow stamps tagged builds `VITE_RELEASE=1`, and
  a test holds every build step to it. A server Console runs for the user is
  given Console's.

`switch_trust.env` rides on the resource, beside the client id. It describes where
the reporting process runs, not anything inside the deployment, so it is not
an identifier in the sense of the rule above.

### Load tests

A load test on a live deployment makes thousands of agents and messages that
are nobody's usage, and the message events carry no identifier to take them
out by afterwards. `TELEMETRY_EXCLUDED_WORKSPACES` (Helm
`switchCore.telemetry.excludedWorkspaces`) names the workspaces whose events
are never sent: a JSON list of shell-style patterns matched against a
workspace's name, whatever its case, such as `["prod-loadtest-*"]`. It is empty
by default.

- An event is left out when the server is working in such a workspace as it
  reports it: what its people and agents do there, its messages, and what is
  reported once a change there commits.
- The daily snapshot, the period counts and `room_became_active` leave those
  workspaces out of their sums.
- An event that belongs to no workspace is always sent: the snapshot itself,
  a deployment's milestones, and what Switch Console and the dashboard report
  for themselves.
- A workspace's name is read on its first event and again every five minutes,
  so one renamed to or from a pattern is taken up within that long.

Anyone who can rename a workspace can name it to match, so use a pattern
customers would not pick.

### Internal usage

Staff use the product too, and their usage is real but is not adoption. Three
signals tell it apart, none of them an identifier:

- **`switch_trust.internal`** on the resource: `"true"` or `"false"` from the server,
  set by `TELEMETRY_INTERNAL` (Helm `switchCore.telemetry.internal`) on the
  company's own deployments and never on a customer's. Switch Console sends
  `"true"` when any account it is signed in to a Switch server with is on
  `sandboxaq.com` or `sandboxquantum.com`, `"false"` when only other accounts
  are, and `"unknown"` when none is; only that answer leaves the machine. A
  server Console runs for the user is given Console's answer.
- **`user_internal_count`** in the daily snapshot: accounts on those domains,
  so a deployment that serves both staff and customers can be split.
  `user_internal_active_1d` / `_7d` do the same for the active counts, so
  customer activity is `user_active_*` minus them.
- Each deployment's `switch_trust.client_id`, for the company's own deployments by
  name.

`tenant_id` is deliberately not one of them: no identifier for anything inside
a deployment is ever sent, and a tenant is inside one.

### What the relay's 200 means

The relay answers `200` once it has accepted a payload, before it forwards
anything: it batches, and at response time it does not yet know whether
Amplitude will take the events. So a `200` means *received*, never *delivered*,
and a sender cannot learn from the response that an event was lost. That is
deliberate. An error status would be either a `400` the sender can do nothing
about or a `500` that makes it retry the same payload forever.

Making loss visible is therefore the relay's job, not the sender's: counting
what it receives, what its own checks drop, and what Amplitude and Datadog
refuse, and alerting on those counts. The relay's own repository documents the
metrics, the alerts and how they are switched on, and the gaps that remain.

What that leaves to Switch is not sending anything the relay would drop: the
event name in both places, finite numbers, the attribute and size margins, and a
valid client id.

## The rule: abstracted counts, never specifics

**No identifier for anything inside a deployment is ever sent.** Not a room,
tenant, agent, message or channel — not the name, not the id, and not a hash
of either.

**The one exception is a person, and only as a pseudonym** (see
[People](#people)). An event a signed-in person caused carries an id derived
from their account with a key only their deployment holds. It cannot be turned
back into the account, it means nothing on any other deployment, and the
account id itself never leaves. This was decided in November 2026 because
counting people from events was otherwise impossible: Amplitude counts a
subject per id, and with only the deployment's id, every Switch Cloud user was
one "user". In December 2026 it was extended to the chat account a person uses
on a messaging app, the same way, because most people who use agents there
never make a Switch account and were otherwise counted as the deployment.

This is the same rule the Console holds itself to (`console/AGENTS.md`), and
the Console enforces it with a test that tries to smuggle a room name into
every event and asserts it never reaches the wire. The server needs the
equivalent.

It costs less than it sounds, because every metric asked for is a count or a
duration. The server counts locally, where it legitimately knows the ids, and
reports only the total. What is given up is per-room and per-tenant breakdowns:
we can say a deployment had 40 active rooms this week, never which.

Specifically never sent, in addition to any identifier:

- message bodies, prompts, code, or any room content
- room, agent, group, reference or document **names**
- file paths, working directories, repository names or URLs
- user emails, sign-in identities or platform handles
- hostnames, IP addresses, or the external channel a room is bridged to
- error messages and stack traces — an enumerated reason code instead

Free text never reaches the wire at all: every property is a number, a boolean,
or a value from a closed set fixed in code. Almost every set is written out in
the catalogue; `bridge_platform` is the platforms this build registers, which
are code too. A property carrying an unexpected value is a bug to be raised,
not a string to be passed through.

## Deployment identity and the install clock

The relay admits a sender on a client id and nothing else, so the server needs
one. It does not have one today.

**A per-deployment id**: a random UUID generated once on first use and stored in
the database, sent as the `switch_trust.client_id` resource attribute. It identifies
the installation, and nothing else — it is not derived from a hostname, a
licence, a tenant, an account or any customer value, and it survives restarts
and redeploys so that a deployment is one Amplitude subject over its whole life
rather than a new one each boot.

The row that holds it also holds **`installed_at`**, and that timestamp is the
clock every time-to-value metric is measured from. It is written once, when the
id is generated, and never updated.

In Amplitude, **a deployment is a device**. Every event no person caused
collapses onto it, which is what makes a funnel across the milestone events
below work natively: Amplitude computes time-to-convert between two events for
the same subject. An event a person caused is theirs instead (see
[People](#people)).

A deployment running several tenants reports as one subject, because the
alternative is a per-tenant identifier, which is exactly what the rule above
forbids. Tenant *count* is reported; tenant identity is not.

## People

Each person is reported under two ids, both derived from their account id
with an HMAC-SHA256 keyed by the deployment's own random key
(`deployment_identity.pseudonym_key`, 32 bytes the database made when the
column was added; `telemetry/pseudonyms.py`):

| Attribute, on the record | What it is |
|---|---|
| `user_id` | 32 hex characters, Amplitude's user id. The same for the person on every event their deployment sends, and on the events Switch Console sends for them (Console reads it from `GET /gateway/auth/me`, which carries it as `telemetry_user_id` while the server reports) |
| `switch_trust.client_id` | a UUID the relay sends as Amplitude's device id for that event in place of the deployment's. Without it Amplitude would see the deployment's id and a user id together and merge the deployment's whole history, every background event included, onto the first person to appear |

**Someone on a messaging app is counted by their chat account.** What a person
does from a chat account (a message, asking an agent, a reaction, a command
or Stop press, an answer to an agent's request)
carries that chat account's own `switch_trust.client_id`: the same HMAC, of the
connection's id and the platform's id for the account, under a purpose of its
own, so it matches no account's ids and the platform's id never leaves. With no
Switch account linked to it there is no `user_id`, and Amplitude counts the
chat account as an anonymous person. Once exactly one person has confirmed a
link, what they do from it carries their `user_id` beside the chat account's
device id, and so does `chat_account_linked` itself, so Amplitude merges what
the chat account did before the link into their account: one person, counted
once, with their history. A post the platform marks as an app's (a workflow,
an integration, another server's agent) is no one's, and so is anything from
an account several people post as and no one can link (a Telegram group's
anonymous admins or a post made as a channel, a Slack app, a Mattermost
webhook). No platform says whether a reaction came from an app, so a reaction
otherwise counts its chat account. The same person on two platforms who links
neither is two people. Amplitude never undoes a merge, so a chat account
unlinked or linked to someone else later stays with the first person it was
merged into.

- **Which events carry them.** Those a signed-in person's request caused (the
  gateway binds the person when it authenticates the session; signing up and
  signing in bind the new session's person); the web dashboard's own events
  once someone is signed in; what a person says from a chat account linked to
  their Switch account, once exactly one person has confirmed the link (a
  message, and the buddy events it leads to); what someone does from a chat
  account no one has linked, by that chat account alone; and events about something of a
  person's that their own request did not cause, which are theirs: their
  agent coming online or starting a session (`agent_connected`,
  `session_started`), their cloud machine (`cloud_machine_*`), the messaging
  app they connected (`connector_added`, `bridge_connected`), a workspace an
  admin added them to, and their switch-buddy. Nothing else: an agent's own
  actions, the snapshot, the period counts and an app's posts are the
  deployment's. So "active people" means people whose own `source` is
  `console`, `web` or `messaging_app`, account holders and chat-only people
  together (chat-only people are the ones with no `user_id`); an agent working
  for someone makes them a person with active agents, not an active person.
- **What it is, honestly.** Pseudonymous, not anonymous. Amplitude alone cannot
  say who anyone is, and the same person on two deployments is two unrelated
  ids. Whoever holds a deployment's key and its database can work out which
  account an id belongs to; for Switch Cloud, that is the company.
- **The key is the deployment's alone.** It is not derived from `SECRET_KEYS`,
  so rotating the server's secrets leaves every id as it was. Replacing the
  column's value gives everyone a new id and orphans the old ones.

## Where an event came from

Every event carries a `source`, added by the service as `deployment_kind` is
(`telemetry/attribution.py`):

| Value | Meaning |
|---|---|
| `console` | a request from Switch Console |
| `web` | a request from the web dashboard |
| `agent` | an agent acting, over MCP or the agent HTTP API, or an agent controller |
| `messaging_app` | something a messaging platform delivered: a message, a join |
| `api` | any other HTTP caller: a script, a CLI tool, a registration key |
| `system` | Switch's own background work, which no request caused |

Console and the dashboard name themselves with an `X-Switch-Client` header on
every request (`console` / `web`). A request without it is read by its shape,
for the Console releases that predate the header: their id header to a
managed server, an Electron user agent, or Node's. Anything else a browser sent
is the dashboard. The header is attribution, not authentication, and nothing
is authorised on it.

A request's source applies to what its own task reports, and not to work it
hands to a task of its own: a bridge started from the dashboard reports what
Slack delivers as `messaging_app`, not as the web's. Work reported away from
the request that caused it (a message, by the queue's worker; a change, once a
caller further up commits) takes the source and the person with it when it is
handed over.

**Time to value is measured for new deployments only.** When the id is
generated, the server checks whether the database already holds rooms, agents or
messages. On an empty database this is a genuinely new installation:
`installed_at` is set to now and the milestone events below are armed. On a
database that already has content, the deployment predates this telemetry,
`installed_at` stays null, and **no milestone event is ever emitted for it**.

No approximation, and no backfill. An install date guessed from the oldest row
would be wrong by an unknown margin in an unknown direction, and a funnel built
on it would read as confident when it is not. A deployment that cannot answer
"how long did activation take" should say nothing rather than guess, so the
time-to-value figures describe only installations actually watched from their
first boot.

The counts in the daily snapshot are unaffected — every deployment reports
those, old or new.

## Resource attributes

On every event:

| Attribute | Value |
|---|---|
| `service.name` | `switch-core`, always |
| `service.version` | the running version, as `/version` reports it; omitted when unknown |
| `switch_trust.client_id` | the per-deployment id |
| `switch_trust.env` | `prod` \| `staging` \| `dev` \| `local`, from `TELEMETRY_ENVIRONMENT`; unset, `dev` for a `.dev` version and `prod` for a release |
| `switch_trust.internal` | `true` \| `false`, from `TELEMETRY_INTERNAL` |

And two event properties on every event, added by the service rather than
declared by any event (no event may declare either):

| Property | Value |
|---|---|
| `deployment_kind` | `switch_cloud` when the `switch_cloud` feature flag is on; else `managed_by_console` when Switch Console runs the server (`MANAGED_BY_CONSOLE`); else `self_hosted`. The same answer `get_my_context` gives an agent, and `GET /gateway/auth/config` gives Switch Console |
| `source` | where the work that caused it came from: `console` / `web` / `agent` / `messaging_app` / `api` / `system` (see [Where an event came from](#where-an-event-came-from)) |

An event a signed-in person caused also carries their pseudonym, as the
record attributes `user_id` and `switch_trust.client_id`, and one a person
caused from a chat account carries that chat account's
`switch_trust.client_id` (see [People](#people)).

A property rather than a resource attribute because the relay passes event
properties to Amplitude and promotes only a fixed few resource attributes, so
this is what lets a chart take Switch Cloud's traffic out, or look at it alone.

The rule against free text holds here too. `service.name` is a constant rather
than the `SERVICE_NAME` setting, and the `ENVIRONMENT` setting is not sent as
`deployment.environment`: both are free text an operator sets for their own log
pipeline, and either could name their company. The operational OTLP export
(`OTLP_ENDPOINT`) still carries both, because it goes to the operator's own
collector. A test sets both to a company name and checks the whole request body
the relay receives for it.

## Kinds of event

**A daily snapshot**, one per deployment, carrying the counts that describe the
installation. This answers "how much".

**Period counts**, one per deployment per finished day, week and month
(`usage_day_counted`, `usage_week_counted`, `usage_month_counted`), each
counting distinct rooms, people and agents over exactly that period. This
answers "how many this week" in a way that adds up across deployments.

**Milestone events**, emitted at most once per deployment, each carrying the
seconds elapsed since install. This answers "how fast to value".

**Lifecycle events**, one per occurrence, low volume. These carry mix and
failure: which platforms are in use, how often a bridge drops, whether one
connector fails repeatedly before it works.

**Message events**, one per message, the only high-volume kind. These carry how
much is said and between whom — people to agents, agents back, people among
themselves — and the size of the room it was said in.

The snapshot exists because of the identifier rule. Without room ids,
per-occurrence events can tell you *how much* happened but never *across how
many rooms* — counting distinct anything in Amplitude requires an identifier for
the thing being counted. Counting locally and reporting the total sidesteps it.

### Message events, and what they cannot tell you

An earlier version of this note argued against an event per message, for three
reasons. Each is now answered rather than ignored:

1. **Volume.** The relay path used to post one request per event. The relay
   sink now batches: events wait up to five seconds, or until two hundred are
   queued, and go as one request. Its buffer is bounded, so a relay that is down
   costs events, never memory.
2. **The sender must not pay for it.** The transport and the router hand a
   small record to a queue and return. One worker looks up the room and
   the sender — cached, so a busy room is read once every fifteen minutes
   rather than once per message — and emits. That queue is bounded too, and drops with
   a warning when it falls behind.
3. **Content risk.** The events carry the same kind of property as every
   other: closed sets, booleans and counts. There is no property a message body,
   a name or an id could reach, and the catalogue test enforces it.

**They count messages, and the people who send them.** A message carries its
sender's pseudonym when a signed-in person said it through Switch Console or
the dashboard, or said it from a chat account exactly one person has linked to
their Switch account, and a person's message from any other chat account
carries that chat account's id (see [People](#people)); an app's post belongs
to the deployment. So Amplitude's "active users" on these events counts
Console, web and chat people, linked or not, plus deployments for apps and
agents. How many *people* are active across
every platform comes from the counts the server makes locally and reports as
totals: the
period events' `person_identity_active` (people who said something in a room
with an agent, on a platform or in Switch Console, per day, week and month),
and the snapshot's `chat_identity_in_room_count` (seen in a room at all),
`chat_identity_posted_*` (said anything) and `chat_identity_active_*` (said
something in a room with an agent), with `user_active_*` counting the same
last tier as Switch accounts. The message events say how much those people
said, and to whom.

## Definitions

These are the definitions the counts below are computed against. They are
written down because most of them have a plausible alternative reading, and a
metric whose definition drifts is worse than no metric.

**Interaction** — a human sent a message in a room that has at least one agent
in it, or an agent replied to one. A post the platform marked as an
integration's (an alerting or CI app, another Switch server's agent) is not a
human's. This is the unit "active" is built on
throughout: mere membership is not activity, and two agents talking to each
other is not a human using the product. Who counts as a human differs in one
place: the snapshot's figures count people on messaging platforms only, as they
always have, while the period counts, `room_became_active`, `first_room_active`
and `was_ever_active` count a person in Switch Console chat too.

**Active user** — a human user with at least one interaction in the window.
Counted distinctly per window, so one person in six rooms is one active user.

**Active room** — a room with at least one interaction in the window. Reported
over both one day and seven, because a weekly figure flatters a product used
intensely on Mondays and a daily one punishes it. Counted over rooms of every
origin, unlike the headline `room_count` — a bridge-adopted channel people
actually use is real usage even though it is not a room anybody created in
Switch.

**Room created by a user** — a room a human made, through the gateway or the
Console. This is the headline "Rooms" figure. Rooms an agent provisioned for
itself are counted separately and never stand in for it: an orchestration that
spins up ten scratch rooms is not ten rooms of customer value, and letting the
two share a number would make adoption look like whatever the agents happened to
be doing that week.

**Session** — a coding-agent session: one run of an agent's runtime (Claude
Code, Codex, OpenCode) doing work, started by Switch Console, its sidecar or
an agent controller and reported once, when it is new, by the host that runs
it (`session_started`). Not a connection: an agent coming online and going
offline is `agent_connected` and `agent_disconnected`, several sessions share
one connection, and the snapshot's `session_live_count` counts connections.

**Connector** — a collaboration platform bridge (Slack, Mattermost, Discord,
Teams, Telegram). A connector is *added* when a bridge for that platform first
reaches a connected state; configuring one that never connects is not an add,
which is deliberate — the metric is about reaching value, not about saving a
form.

Agent runtimes (Claude Code, Codex, OpenCode) are counted too, under
`agent_*_count`, but they are not what "connector" means in the time-to-value
metrics below.

**Room created by the system** — a channel Switch adopted because it was invited
to it on a platform, rather than one anybody asked for. Counted separately from
both of the above, because folding these into the headline would make "rooms a
person created" read as "channels this workspace happens to have".

## The catalogue

Event names are `snake_case`, past tense, prefixed `switch_core.` on the wire.
Every event of a given name always carries exactly the same property keys —
where a property does not apply, it carries an explicit `none` rather than being
omitted, so a missing key always means a bug rather than a case. The one
exception is a number that cannot be known, such as an age whose timestamp
could not be read: the catalogue declares those properties optional, and they
are left off the event (see the end of [Closed value sets](#closed-value-sets)).

Every event that can fail carries `outcome`, so that the failure population is
never invisible.

### `usage_snapshot` — once a day per deployment

| Property | Type | Notes |
|---|---|---|
| `tenant_count` | number | tenants this pass actually counted — see `tenant_failed_count` |
| `tenant_failed_count` | number | tenants whose queries raised and were stepped over. One tenant's failure no longer takes the whole pass down, so the pair is what makes a partial pass self-describing: without it, every count dropping at once is indistinguishable from a deployment losing its users |
| `duration_ms` | number | wall time to collect the pass, on a monotonic clock. Roughly twenty queries per tenant against the database that is also serving rooms, and a background task is invisible to `switch.http.request.duration` — so this is the only place "what does the snapshot cost at scale" can be answered from |
| `user_count` | number | user accounts that exist |
| `user_internal_count` | number | of those, accounts on the company's own email domains — see "Internal usage" |
| `user_active_1d` | number | distinct Switch **accounts** that used a room with an agent in 24h: an account counts when a chat account it has claimed spoke. One person on two platforms is one account. The period events' `account_active` counts the same per period, plus accounts that used Switch Console chat |
| `user_active_7d` | number | same over 7 days |
| `user_internal_active_1d` | number | of `user_active_1d`, accounts on the company's own email domains |
| `user_internal_active_7d` | number | same over 7 days |
| `chat_identity_count` | number | chat identities — Slack, Mattermost and other platform accounts — that exist, claimed by an account or not |
| `chat_identity_active_1d` | number | distinct chat identities that used a room with an agent in 24h. Most belong to no Switch account and one person may have several, which is why this runs above `user_active_1d`. Servers released before 0.30 reported this figure as `user_active_1d`. Counts integrations as well as people; the period events split the two (see "People, bots and accounts") |
| `chat_identity_active_7d` | number | same over 7 days |
| `chat_identity_posted_1d` | number | distinct chat identities that said anything in any room in 24h, agent or no agent |
| `chat_identity_posted_7d` | number | same over 7 days |
| `chat_identity_in_room_count` | number | distinct chat identities Switch has seen in a room: a member of at least one unarchived room of any origin, or anyone who said anything in the last 7 days. Not a channel's whole audience — see "Tiers of activity" |
| `room_count` | number | **the headline figure** — unarchived rooms a *person* created |
| `room_agent_created_count` | number | unarchived rooms an agent created for itself |
| `room_system_created_count` | number | unarchived channels Switch adopted after being invited to them on a platform |
| `room_active_1d` | number | rooms of any origin with an interaction in 24h. A post the bridge marked as an integration's is not one |
| `room_active_7d` | number | same over 7 days |
| `room_archived_count` | number | archived rooms, both kinds |
| `room_internal_only_count` | number | rooms with no external channel |
| `room_console_chat_direct_count` | number | unarchived Switch Console chats with one person in them (`direct`), of any origin. Already counted in `room_count` and its siblings |
| `room_console_chat_group_count` | number | unarchived Switch Console chats that are groups: a direct chat becomes one when a second person joins it |
| `room_console_chat_active_7d` | number | of those Console chats, the ones a person (on a platform or in Console) used with an agent in 7 days, so never more than direct plus group |
| `room_membership_total` | number | user–room memberships summed over rooms |
| `room_users_mean` | number | mean human members per room |
| `room_users_max` | number | largest human membership of any one room |
| `agent_count` | number | registered agents |
| `agent_active_7d` | number | agents that interacted in 7 days |
| `agent_claude_code_count` | number | agents by runtime |
| `agent_codex_count` | number | |
| `agent_opencode_count` | number | |
| `agent_other_count` | number | every other runtime, `known_agent_type` `other` and `none` included: the snapshot keeps the three runtimes it has counted since it began, and `agent_registered` breaks the rest down |
| `session_live_count` | number | connections open at snapshot time |
| `connector_<platform>_count` | number | **configured** bridges by platform: one property per platform this build registers (`connector_slack_count`, `connector_teams_count`, …), so a new platform adds its own |
| `connector_configured_count` | number | configured, whether or not connected |
| `message_count_1d` | number | messages in 24h |
| `message_from_human_1d` | number | of those, sent by humans |
| `message_from_agent_1d` | number | of those, sent by agents |
| `turn_human_to_agent_1d` | number | agent messages answering a person |
| `turn_agent_to_human_1d` | number | person messages answering an agent |
| `turn_agent_to_agent_1d` | number | agent messages answering another agent |
| `attachment_count_1d` | number | attachments in 24h |
| `reference_count` | number | references the tenant owns |
| `reference_attached_count` | number | of those, attached to at least one room |
| `document_count` | number | documents |
| `document_attached_count` | number | of those, attached to at least one room |
| `package_count` | number | packages |
| `room_group_count` | number | room groups |
| `api_key_count` | number | API keys |

Per-platform counts are separate properties rather than one map because the
platform set is closed and small, and because Amplitude charts a property far
more easily than it charts a nested object. They count **configured** bridges,
whether or not each is currently connected — which is up is process state, and
`bridge_connected` / `bridge_disconnected` are how that is reported.

**People, bots and accounts.** A messaging platform relays posts from more
than people: an alerting or CI integration, a workflow, and another Switch
server's agents sharing the channel all post there. Switch relays them into
the room like any post, through the same kind of chat identity a person gets,
so `chat_identity_active_*` counts them as people. Where the platform says a
post came from an app (a Slack app, a Discord bot or a webhook that is not
Switch's own, a Mattermost bot account or incoming webhook), the bridge marks
it. On the period events that identity counts in `bot_identity_active` rather
than `person_identity_active` for the whole period, and in every count a
marked post does not make a room active: `room_active_*`, `room_active`,
`room_became_active`, `first_room_active` and `was_ever_active` leave it out.
Telegram never delivers another bot's posts and Teams does not mark them, so
nothing there is counted as a bot. A post relayed before its bridge marked app
posts carries no mark, so for the first week after upgrading, an integration
that has not posted since can still count as a person. `user_active_*` is the
floor: integrations never link a Switch account, and most people on a platform
never link one either. `account_active` adds the accounts that used Switch
Console chat, where a person speaks as their account and has nothing to link.

**What counts as a message.** Every durable event is a row in the message log:
arrivals, tool- and LLM-call reports and task transitions sit beside the
conversation. The message counts, the turn counts and every "interacted" figure
above (`user_active_*`, `room_active_*`, `agent_active_7d`) read only what a
participant *said*: chat messages, and commands a person typed on a platform.
What Switch writes itself is excluded, whoever it is posted as:

- under an agent's name: the automatic notice when it cannot take a request,
  its join greeting (a Switch Console chat's opening line included), notices
  of something done on its behalf (a role taken, a room document changed),
  and its answer to a room command. The agent did not say any of them, so an
  agent added to a room and never run is not active, and its greeting is no
  turn;
- Switch's admin notices, and the platform's own messages: a template's
  kickoff, a scheduled message, a run notice.

`message_sent` counts none of these either, so `message_count` stays the check
on it.

**Tiers of activity.** `chat_identity_in_room_count`,
`chat_identity_posted_7d` and `chat_identity_active_7d` nest: everyone Switch
has seen in a room, those who said anything, and those who said something in a
room with an agent. The nesting holds by construction — anyone who posted in
the last 7 days counts as seen, even if they have since left the room or it
was archived. `chat_identity_posted_7d - chat_identity_active_7d` is people
talking only to each other. All three count chat identities, so someone on both
Slack and Teams counts twice; only the top tier is also counted as accounts
(`user_active_*`). "In a room with an agent" stands in for "talked to an
agent": whether a message addressed one is decided per agent as it is
delivered, and is not stored where a count can read it.
`agent_message_received` is the per-message measure of that.

**What "seen in a room" cannot see.** Switch records a person in a room only
when they post, are added by name, or join the channel after Switch adopted
it. Nothing lists the members a channel already had, so someone who has only
ever read an adopted channel is in no count here, and
`chat_identity_in_room_count - chat_identity_posted_7d` is **not** the passive
audience: it is the people Switch happens to know about who stayed quiet,
usually a small fraction of the real one. Counting readers would take a
member sync on each platform, which no bridge does today.

**Turns rather than senders.** A turn is one message classified by who sent the
message *before* it in the same room. That is the only way to tell an agent
answering a person from two agents talking among themselves: a sender-only count
reports both as "from an agent" and hides the difference that matters. The
pairing reads off `seq`, which is a total order within a room with no ties;
human-to-human is not counted, and neither is a turn whose predecessor was a
bridge relay or the admin client.

**No count of sessions started.** Nothing durable records a session opening, so
the snapshot could only report an in-process tally that a restart silently
resets — a number that looks like a count and is not one.
`session_started` is emitted per occurrence instead.

The three `message_*_1d` figures come from the message table, which is
deliberately a *parallel* record of the bus rather than the authoritative one: a
write that fails after a successful send leaves a gap, so that a database
problem can never make messaging less reliable. These counts are therefore
near-complete, not exact. That is fine for "how much, and is it growing", and it
should be said plainly wherever the number is presented rather than discovered
later.

### `usage_day_counted`, `usage_week_counted`, `usage_month_counted` — once per finished period

The snapshot's `*_7d` counts are a trailing week, sent every day. A chart that
adds them up at a weekly interval counts a room once for every day it was in
the window, up to seven times. A daily interval avoids that, but a server that
is off on a given day, as laptops often are, sends nothing for it. These three
are counted over a fixed calendar period instead, and sent once per period, so
at the matching interval the sum across deployments is the real figure:
`usage_day_counted` for a UTC day, `usage_week_counted` for an ISO week
(Monday to Monday, UTC), `usage_month_counted` for a calendar month. Three
events rather than one with a property naming the period, because no chart can
add two kinds of period together correctly. All three carry the same
properties.

| Property | Type | Meaning |
|---|---|---|
| `room_active` | number | distinct rooms a person used with an agent in the period: `room_active_*`'s definition, with a person in Switch Console counted too |
| `person_identity_active` | number | distinct people who did, integrations excluded: a chat identity that never posted as an app in the period, or a person in Switch Console. One person on two platforms, or on a platform and in Console, is two. See "People, bots and accounts" |
| `bot_identity_active` | number | distinct chat identities that posted as an app in a room with an agent in the period: an integration such as an alerting or CI app, or another Switch server's agent |
| `account_active` | number | distinct Switch accounts that used a room with an agent: one whose claimed chat identity did (`user_active_*`'s definition), or one that did in Switch Console chat, where the person is their account. An account that did both, or did so in two tenants, counts once |
| `agent_active` | number | distinct agents that said something in the period: `agent_active_7d`'s definition |
| `message_count` | number | messages participants said in the period, read from the message table: `message_count_1d`'s definition. The check on the message events: set it against `message_sent` received for the same period to see how many were lost on the way |
| `turn_human_to_agent` | number | agent messages answering a person, as `turn_human_to_agent_1d`, with a person in Switch Console counted as a person |
| `turn_agent_to_human` | number | person messages answering an agent, likewise |
| `turn_agent_to_agent` | number | agent messages answering another agent |
| `console_account_active` | number | of `account_active`, accounts that used Switch Console chat, whether or not they also used a platform |
| `console_only_account_active` | number | of `console_account_active`, accounts no claimed platform identity of theirs used a room for in the period, in any tenant: people Switch reached only through Console. `account_active - console_account_active` is those it reached only through a platform; the rest used both |
| `unlinked_person_active` | number | of `person_identity_active`, the people on a messaging platform whose chat account no Switch account has claimed: people using an agent without a Switch account. A person in Switch Console speaks as their account, so is never one. Set against `chat_account_linked` and its `hours_since_first_seen` to see how many link one, and how soon |
| `is_partial` | boolean | the period began before the deployment was installed or before telemetry was last switched on. Its counts still cover the whole period, read from the database; it is the deployment's first period of that length, dated no earlier than that moment |
| `tenant_failed_count` | number | tenants whose counts could not be read, left out of every count above, as on the snapshot |

**Chart each at its own interval.** Set the interval to match the event and
sum each property: weekly active rooms is the sum of `room_active` over
`usage_week_counted`, at a weekly interval. At any other interval the sum is
wrong again — weeks summed into a month count a room once per week — so each
interval has its own chart. Across deployments the sum counts a person who uses
two servers twice, as every per-deployment figure does. Don't segment these by
user properties: an event dated in the past takes the user's properties as
they are when it arrives.

**Dated to the middle of the period**, not to when it was sent: noon for a day,
Thursday noon for a week, the middle of the month. A server that was off sends
what it missed when it next runs, and an event dated "now" would land in a later
bucket than the period it describes. The middle is inside the same day, week and
month whichever day a chart starts its weeks on and in any timezone it is drawn
in. Datadog's log intake refuses records dated more than 18 hours back, so its
copy of the relay's events has few of these; Amplitude takes them.

**Never dated before the install or the moment telemetry was switched on.**
Amplitude counts a deployment as new from its earliest event, so a period dated
before either would make it new before it existed or agreed to report. The
moment telemetry was switched on is recorded at the first boot with it on and
forgotten at a boot with it off, so it is always the start of the current run
of reporting. An upgraded server starts from the best evidence its database
holds of when it began reporting: when it claimed `deployment_installed`, which
it did at its first boot with telemetry on; else, if it has sent a snapshot,
its install, or failing that its last snapshot. A period that
began before that moment carries `is_partial = true` and, when its middle is
earlier still, is dated at that moment instead, which is inside the period, so
it stays in its bucket at UTC (a chart drawn in a timezone east of UTC can
place a late one in the next day). A period that ended before it is not sent
at all.

**Sent with the snapshot**, for every period that ended since the previous
snapshot, so each is sent once. Not on a deployment's first pass, which has no
previous snapshot to measure from. A server back after a long time off sends
only the periods that ended in the last 35 days, which still covers the month
before for a laptop that was off for most of the month after. A recent week or
month is therefore not final until 35 days on.

### Accounts, workspaces and cloud machines

Switch Cloud's funnel: someone signs up, makes a workspace, and gets a cloud
machine for their agents. Any server that does these sends the events, so read
them with `deployment_kind` (on every event) to look at Cloud alone. Each is
sent once the change is committed: a machine change made in a transaction that
then rolls back is never reported.

| Event | Properties | Sent when |
|---|---|---|
| `account_created` | `method`: `signup` (the sign-up page) / `oidc` (a first single sign-on sign-in) / `authkit` (a first sign-in through the hosted AuthKit page, where a deployment signs people in with WorkOS) / `admin` (an admin created it) · `email_kind`: `work` (a domain neither list below names) / `free` (a public mail provider) / `disposable` (a throwaway one) / `unknown` (no address to read), from the vendored lists in `gateway/email_domain_lists` · `with_invitation` (boolean): an invitation was waiting for the address · `referral`: where the link to the sign-up page came from, one of the `heard_from` values below, read by the web dashboard from the `utm_source` of the link that first opened it in that tab, and sent as the `X-Switch-Referral` header on the sign-up page or as `referral` on the link that starts a single sign-on or AuthKit sign-in, which the server keeps with the browser's sign-in until it comes back: `other` for a source it does not recognise, and `none` for a link without one | a new account exists. A single sign-on sign-in that links an existing account is not one |
| `account_deleted` | `age_days` (number, left out when unknown) · `workspace_count` (number): workspaces they were in | a person deleted their own account. Without it people only ever arrive in the counts |
| `signed_in` | `method`: `password` / `oidc` (single sign-on, in the browser or Switch Console's window) / `authkit` (the hosted AuthKit page, password or single sign-on alike, in the browser or Switch Console's window) / `console_link` (a link Switch Console made to open the dashboard signed in) | a person signed in. Reported as theirs, so the number of these per person is how often they come back |
| `team_survey_answered` | `company_size`: `1_10` / `11_50` / `51_200` / `201_1000` / `1000_plus` · `role`: `ai_ml_engineer` / `platform_devops` / `engineering_leader` / `security_compliance` / `other` · `use_coding_agents`, `use_agents_in_chat`, `use_automating_workflows`, `use_support_triage`, `use_internal_tools`, `use_other` (booleans): which use cases they picked · `heard_from`: their answer to the optional "How did you hear about Switch?", `search` / `social_media` / `colleague` (a colleague or friend) / `github` / `marketplace` (the Slack or Teams app directory) / `event` (an event or talk) / `newsletter_blog` / `ai_assistant` / `other`, or `none` when they left it | a person answered "Tell us about your team" (`gateway/team_survey.py`), as slugs of its fixed choices, never the wording |
| `signup_refused` | `reason`: `disabled` / `rate_limited` (the hourly cap) / `email_taken` / `country` (the request came from a country without sign-up; also a first OIDC sign-in) | a sign-up was refused |
| `workspace_created` | `new_organization` (boolean): an organization was created with it · `is_first_workspace` (boolean): they belonged to none before | a workspace and its owner's membership exist |
| `workspace_member_joined` | `via`: `invitation` (addressed to them) / `invite_link` (a link anyone may use) / `domain` (their e-mail domain) / `admin_added` (an organization admin added them) / `created` (they made it) / `default_workspace` (signing up into the deployment's own workspace) / `organization` (their organization in the account directory Switch follows brought them in, at sign-in or from the directory) · `role`: `admin` / `member` | a person joined a workspace, reported as them whoever's request it was. Once per join: someone already in it joins nothing |
| `workspace_member_removed` | `removed_by`: `self` (they left) / `admin` (an admin removed them, from the workspace or the whole organization) / `directory` (the account directory Switch follows says they left the organization) | someone was taken out of a workspace, reported as them, once per workspace |
| `workspace_deleted` | `age_days` (number, left out when unknown) · `member_count` (number) | an admin deleted a workspace |
| `cloud_machine_requested` | `change`: `new` / `joined_workspace` (the owner's machine now serves another workspace) / `unretained` (a machine kept after its agents left, running again) / `restarted` (a stopped machine started by a claim) | a claim changed something; a claim on a machine already running is not reported. One event per claim, naming the first of these that applies, so a retained machine joined from another workspace is `joined_workspace` though it also runs again |
| `cloud_machine_ready` | `new_machine` (boolean): the machine has never been ready before, however many attempts that took · `provisioning_seconds`: from the claim to the first controller report for a new machine, left out for a later start · `backend`: `vm` (hosted agents v1) / `box` | the machine's controller reported at its current revision |
| `cloud_machine_failed` | `backend`, as above · `reason`: `not_scheduled` / `never_started` / `never_connected` (each after 10 minutes) / `owner_left` (its owner is in none of its workspaces) / `needs_attention` / `reported` (any other error the machine reported) | the machine went into error; not again while it stays there |
| `cloud_machine_woken` | `trigger`: `message` (its agent was addressed) / `agent_placed` / `returned` (its owner came back to an app) / `provider_setup` (its owner signed a provider in or checked one) | Switch started a machine it had put to sleep when idle |
| `cloud_machine_idle_stopped` | — | Switch put a running machine to sleep because it was idle |
| `cloud_machine_started` | `stopped_by`: `idle` / `owner` / `unknown` (how it came to be stopped) | its owner started a stopped machine |
| `cloud_machine_stopped` | — | its owner stopped a running machine |

Every cloud machine event is reported as the machine's owner's (see
[People](#people)), whoever's request or which of Switch's own passes noticed,
so requested → ready → woken reads per person.

What Switch does to a machine on its own (`cloud_machine_woken`,
`cloud_machine_idle_stopped`) has its own events, apart from what a person does
(`cloud_machine_started`, `cloud_machine_stopped`), so the two can be told apart
by name.

### Milestone events — at most once per deployment

Each carries `seconds_since_install` (number). Together with
`deployment_installed` they form the activation funnel. Emitted only by
deployments installed after this ships — see
[Deployment identity](#deployment-identity-and-the-install-clock).

| Event | Emitted when | Extra properties |
|---|---|---|
| `deployment_installed` | the deployment id is generated on an empty database; sent at the first boot with telemetry on, dated to the install itself, with `seconds_since_install` saying how long after the install it was sent | — |
| `first_connector_added` | the first bridge a **person** added reaches connected | `bridge_platform` |
| `first_room_created` | the first **user-created** room is created | `channel_type`, `bridge_platform` |
| `first_room_active` | that room sees its first interaction; dated to the interaction, not to the snapshot pass that noticed it | `bridge_platform`, `seconds_since_room_created` |
| `first_agent_registered` | the first agent registers | `known_agent_type` |
| `first_agent_connected` | the first agent comes online | `known_agent_type` |
| `first_agent_session` | a host reports the first coding-agent session (`session_started`): an agent doing work | `known_agent_type`, `start_source` |

Released servers also sent `first_session_started` for the first agent coming
online, the moment `first_agent_connected` now reports. It is no longer sent;
on a deployment that sent it, `first_agent_connected` is claimed in its place.

`first_agent_connected` and `first_agent_session` were added after deployments
were already running. One that had already passed them claims them without
reporting, once, at the first boot of a version that has them, so it is never
reported as doing for the first time what it did long ago: `first_agent_connected` once `first_session_started` was claimed,
and `first_agent_session` once `first_room_active` was claimed or a session was
reported in the last 7 days. A deployment whose only sessions were started
from Switch Console, more than a week before upgrading, with no person ever
using a room with an agent, reports `first_agent_session` late.

The two room milestones track user-created rooms only, for the reason given
under [Definitions](#definitions): a room an agent made for itself is not the
moment a customer got started, and counting it would report activation that
never happened.

`first_room_active` is the one that matters most: it is "install to seeing
value" end to end, and its `seconds_since_room_created` separates the two halves
of that journey — whether the time went on getting a room set up, or on getting
anyone to use it once it existed.

Emitted once *ever*, not once per process. Each needs a persisted marker, so a
restart cannot re-emit one. The marker is taken whether telemetry is on or not,
so a deployment that passes a milestone while telemetry is switched off does not
emit it later as though it had just happened; the one exception is
`deployment_installed`, which waits for telemetry and is then dated to the
install. What a deployment did before markers were taken while off is claimed,
without reporting, from what the database shows: once, at the first boot of a
version that does this, and again at every boot that switches telemetry on,
because a room first used while telemetry was off is noticed only by the
snapshot pass, which does not run then. The evidence is a room a person made
(`first_room_created`), one a person used with an agent in it
(`first_room_active`, and `first_agent_session` as above), an agent
(`first_agent_registered`), an agent having said something
(`first_agent_connected`), and a connector a person added having connected
(`first_connector_added`). A process remembers the milestones it has found
claimed, so asking again costs nothing.

### Lifecycle events

**`connector_added`** — every connector, not only the first.

| Property | Type |
|---|---|
| `bridge_platform` | platform |
| `seconds_since_install` | number — left out where the deployment has no install clock |
| `seconds_since_configured` | number — configuration saved to first connect; left out if the configuration time could not be read |
| `is_preconfigured` | boolean — registered by the deployment's setup step, not a person |
| `is_first_connector` | boolean — the first connector a person added |
| `failed_attempts_before_success` | number |
| `connection_kind` | `official_app` (through the official app's install link) \| `own_app` (an app of the workspace's own) \| `preconfigured` (the deployment's setup step) \| `unknown` (that could not be read) |

`connector_added` and every successful `bridge_connected` are reported as the
person who connected the app: the official app's installer (the install
records them), or whoever registered the workspace's own app (its audit
event). A preconfigured one is the deployment's.

**Preconfigured connectors.** A deployment's own setup step, rather than a
person, may register a connector; releases before the bundled Mattermost was
removed did so seconds after install. Such a connector reports
`is_preconfigured: true`, is never `is_first_connector`, and never claims
`first_connector_added` — so that milestone is the first connector a person
added, not the deployment booting. Filter `connector_added` on
`is_preconfigured = false` to measure onboarding.

**`connector_added` fires only for a first connect that was seen.** A
connector's first connect is recorded whether telemetry is on or not, so one
that first connected while telemetry was off never reports `connector_added`:
its setup went unmeasured, and reporting it later would report its whole age.
Connectors that already existed when this tracking arrived are recorded by a
migration and never report either. Servers released before it reported an old
connector's age instead, often millions of seconds; filtering to
`seconds_since_install >= 0` drops most of those.

`seconds_since_configured` and `failed_attempts_before_success` are what answer
"is one platform too hard". Elapsed time from install mostly measures when
somebody got round to it; time from *configuring* a bridge to it actually
working, and how many failures came first, measures the platform. Teams needing
six attempts and Slack needing one is the finding worth having.

The honest limitation: much of connector setup happens in the platform's own
admin UI, which the server cannot see. These metrics cover the part that starts
when Switch is first told about the bridge.

**`room_created`**

| Property | Type |
|---|---|
| `channel_type` | `channel_public` \| `channel_private` \| `direct` \| `none` |
| `bridge_platform` | platform, or `none` for internal-only, or `unknown` for a bridge whose platform is not registered in this build |
| `agent_count` | number |
| `human_count` | number |
| `has_instructions` | boolean |
| `created_by_kind` | `user` \| `agent` \| `system` |
| `from_template` | boolean |
| `template` | the template it was made from: an official one by its slug (the ones `official_templates/` ships, from `onboarding-buddy-room` to `switch-expert`) when the run was named as one, `saved` for any other template, `none` for a room made by hand. A saved template named exactly as an official one reads as that one |
| `console_chat` | boolean — Switch Console made the room as a chat (1-1 or group) |
| `created_by_buddy` | boolean — a switch-buddy made it (`created_by_kind` is then `agent`) |

**`room_became_active`** — the first interaction in a room, once per room,
dated to that interaction rather than to the snapshot pass that noticed it. A
room that went live while telemetry was off is not reported. A person in
Switch Console counts, so a room used only from Console chat becomes active;
the snapshot's `room_active_*` leave such a room out (see
[Definitions](#definitions)).

| Property | Type |
|---|---|
| `seconds_since_room_created` | number |
| `bridge_platform` | platform |
| `channel_type` | channel type |
| `agent_count` | number |
| `created_by_kind` | `user` \| `agent` \| `system` |
| `console_chat` | boolean — as for `room_created` |

`created_by_kind` rides along rather than agent-created rooms being dropped, so
the headline chart can filter to user-created rooms while the question "do
agent-made rooms ever get used?" stays answerable from the same event.

This is "time to create an active room" for every room, not only the first. The
distribution is the interesting part: if rooms created in week one go active in
minutes and rooms created in week six never do, that is a different problem from
a slow average.

**`room_archived`** — `bridge_platform`, `age_days` (number), `was_ever_active`
(tri-state: `true` | `false` | `unknown` — whether a person, on a messaging
platform or in Switch Console, ever used it with an agent in it; `unknown` when
the activity count itself could not be run, which is not evidence the room was
never used), `console_chat` (boolean, as for `room_created`). Not sent for a
room that was already archived.

**`room_agents_added`** — `agent_count` (number), `added_by_kind` (`user` | `agent` | `system`).

**`room_agents_removed`** — `agent_count` (number): the agents that were in
the room and are now out of it, not the number asked for; `removed_by_kind` (as
above). Not sent when none was in it.

### Removals

Every count in the snapshot can fall, and on its own a falling line says
nothing about why. A drop in `room_count` is a customer tidying up, a bridge
being disconnected, or a deployment being abandoned — three opposite readings,
and the difference is only recoverable if the removal was reported when it
happened.

Each carries the lifespan of the thing removed, because "deleted after an hour"
and "deleted after a year" are opposite signals: the first is a mistake or an
experiment, the second a deliberate clean-up.

**`room_deleted`** — `bridge_platform`, `channel_type`, `created_by_kind`,
`age_days`, `was_ever_active` (tri-state, see `room_archived` above),
`agent_count`, `console_chat` (boolean). The activity flag is read before the delete, because the
cascade takes the room's messages with it and afterwards every room looks like
it was never used.

**`agent_deleted`** — `known_agent_type`, `age_days`, `room_count`,
`had_parent`.

**`connector_removed`** — `bridge_platform`, `age_days`, `was_ever_connected`
(tri-state: `true` | `false` | `unknown`), `room_count`. `was_ever_connected` is
the one that matters: a connector removed having never connected is a failed
setup, and one removed after months of service is a decision. Reporting both
as "removed" would hide the first, which is the one worth acting on.
`unknown` when the durable record backing it could not be read — reporting
that as `false` would misfile a lookup failure as a failed setup.

**`agent_registered`**

| Property | Type |
|---|---|
| `agent_type` | `always_on` \| `session_addressable` \| `session_passive` \| `auto_session` |
| `known_agent_type` | the runtime Switch offers it as: `claude-code` \| `codex` \| `opencode` \| `antigravity` \| `cursor` \| `deepseek-harness` \| `pi` \| `copilot` \| `kiro` \| `mistral-vibe` \| `goose` \| `qwen` \| `droid` \| `cline` \| `junie` \| `hermes`; `other` for a runtime Switch does not offer, `none` when it declared none. The same values wherever `known_agent_type` appears |
| `registration_path` | `bootstrap` \| `personal_key` \| `gateway` \| `managed` (made by agent management to run on one of its owner's devices) \| `other` |
| `has_parent` | boolean — a subagent rather than a top-level agent |
| `placement` | where Switch runs it: `console` (on Switch Console's own device) \| `daemon` (a headless controller) \| `ec2` (a Switch Cloud machine) — the kinds `agent_controllers.kind` holds; `none` for an agent no device runs for Switch (registered by hand, a subagent, or a managed agent not placed on a device); `unknown` when that could not be read. The same values wherever `placement` appears |
| `created_by_buddy` | boolean — a switch-buddy made it for its owner (`create_agent`): the "Buddy built their first agent" step, without an event of its own, and then reported as the owner's. False for an agent a person or any other agent made |
| `from_template` | boolean — a template run made it (`run_template`, or a template in Switch Console or the dashboard). With `created_by_buddy`, the route it came by: switch-buddy, a template, or by hand |

**`agent_create_refused`** — a managed agent management would not create.
`reason` is the server's own reason code: `controller_offline` \|
`controller_revoked` \| `provider_not_installed` \| `provider_version_unsupported`
\| `provider_login_missing` \| `provider_login_expired` \| `capacity_exceeded` \|
`machine_starting` \| `not_found` \| `validation_error` \| `definition_invalid` \|
`forbidden` \| `workspace_archived` \| `account_suspended`, or `other` for a code
not listed. `from_template` (boolean) is a template run asking; `by_buddy`
(boolean) a switch-buddy's `create_agent`. Sent once per refused attempt,
including a template run's check before it creates anything. Where people
stall between deciding on an agent and having one running.

**`agent_first_reply`** — an agent posting for the first time, once per agent
(claimed in `telemetry_milestones` as `agent_first_reply:<agent id>`, so a
restart does not send it again). `seconds_since_agent_created` (number),
`agent_origin`, `created_by_buddy` (boolean: the audit log records a
switch-buddy creating it; a creation its owner had to confirm reads false),
`from_template` (boolean), `owners_first_agent` (boolean: no other agent of its
owner, switch-buddy aside, was created before it; decided on the server, since
no event carries an owner), `seconds_since_owner_joined` (number: since the
owner's account was created, about their first sign-in) and
`seconds_since_buddy_created` (number: since their switch-buddy was created,
about onboarding starting; the earliest one if they have several), each left
out when it cannot be told. Filtered on `owners_first_agent`, its median
`seconds_since_agent_created` is the time from a person's first own agent being
made to its first answer, and `created_by_buddy` / `from_template` split it by
route. Per agent rather than a once-per-deployment milestone, so it counts on
Switch Cloud, where a milestone would fire once for everyone.

**`agent_turn_unanswered`** — a turn an agent was asked to act on ended without
it posting, so its session host posted "I finished without replying." for it.
`outcome` (`completed` \| `failed`), `agent_origin`. Recognised by the host's
fixed wording when the line is posted; nothing of it, or any message, is sent.
A host that predates the line sends nothing.

**`agent_connected`** — `known_agent_type`, `placement`. Reported as the
agent's owner's: their agent coming online is them using Switch through it. An agent *coming online*: its
first live connection, not a session a person began. Sessions share their
agent's one connection, held by Switch Console or a remote host's sidecar, so
this fires when that connection opens and not again when a session starts on
it. Deliberately nothing about *how*: the server cannot tell, and a property
that takes the same value on every emission cannot segment anything. Released
servers sent it as `agent_session_started`. An agent run by an agent
controller, which holds no connection of its own, does not send it.

**`session_started`** — `start_source` (`user` \| `room` \| `automation` \|
`unknown`), `known_agent_type`, `agent_origin` (see
[Closed value sets](#closed-value-sets)), `placement`. Reported as the agent's
owner's: a session is their agent doing work for them. A coding-agent session starting, reported once
by the host that runs it when the session is new — never on a resume. The
launcher stamps `start_source`: `user` is a person starting one in Switch
Console, `room` the agent being addressed in a room, `automation` Console's
local automation API. `unknown` is a launcher that said nothing, reported
rather than dropped so an unstamped launch path is a visible gap. "Sessions a
person started" is `start_source = user`. It is the launcher's claim, not proof
a person clicked, and hosts older than this report nothing.

Guarded against a caller inventing sessions: the id must be a UUID (every
launcher mints one), and an agent reporting more than 120 starts in an hour is
not counted until the rate drops, with a warning logged. The claim that makes a
retried report count once is a row in `telemetry_milestones`, pruned after 7
days by the daily snapshot pass; a report retried later than that, whose first
attempt did arrive, counts twice.

**`agent_disconnected`** — `duration_seconds` (number), `reason` (`normal` \|
`heartbeat_lapsed` \| `replaced` \| `room_claimed` \| `error`). An agent going
offline: its last connection closed and it did not come back within two
minutes. It is dated to that last close, and `duration_seconds` runs from
coming online to it, so the two minutes of waiting are in neither. `normal` is
a close Switch made on purpose (the agent deleted, its key re-issued, the agent
moved onto an agent controller, the controller revoked); `room_claimed` a
stream closed because a room it declared could not be served to it; `replaced`
another stream taking the connection over; `heartbeat_lapsed` a client that
stopped beating; `error` a connection that could not be recorded. Released
servers sent it as `agent_session_ended`, which reported every deliberate close
as `error` and was dated, with its duration counted, to the end of the two
minutes. No runtime: the connection registry is the only thing that
knows a session ended and it holds none, the client's self-declared artifact is
free text and may not be sent, and looking the agent up would put a query on
the connection sweep. Starts carry the runtime, so the mix is available from
those.

The connection registry already records a reason on every close, which is where
these values come from; the set is closed here so a new reason string added in
the code does not silently become a new Amplitude value.

**`bridge_connected`** — `bridge` (`collaboration` \| `agent`), `bridge_platform`,
`outcome`, `failure_reason`, `duration_ms`. `bridge` is always `collaboration`
today; `agent` is declared so the agent bridge can report the same events.

Fires for every attempt, including the ones that fail before the bridge's task
is ever scheduled — an unregistered adapter type, a stored config that no
longer validates, a port another bridge already holds. Those used to emit
nothing at all, so the connect success rate was computed over a denominator
that excluded the attempts that failed hardest.

`duration_ms` is how long the attempt took, in whole milliseconds on a
monotonic clock, spanning both halves of it: the synchronous setup and the task
that actually reaches the platform. Nothing else times this — a bridge comes up
on a background task rather than inside a request the server serves — and the
failure half is the more interesting one, because a timeout and a refusal carry
the same `failure_reason` and nothing alike in the time. Left out if no reading
was taken, following the convention below.

**`bridge_disconnected`** — `bridge` (as above), `bridge_platform`, `reason`
(`shutdown` \| `restart` \| `auth_failed` \| `network` \| `platform_error` \|
`config_invalid` \| `unknown`).

Bridge drops are worth having as events rather than only as a snapshot count:
the snapshot says two bridges are down right now, the events say one platform
has flapped forty times today. That is the difference between noticing and
diagnosing.

**`deployment_started`** — `tenant_count`. The version is already a resource
attribute, so this gives an upgrade curve across installations: which versions
are actually running. Deliberately no "did this boot apply migrations" flag:
migrations run in a different event loop from the server, so the answer would
have to be carried across on a module global, and it is operational trivia
rather than something the product wants to know.

### Message events — one per message

Both come from `telemetry/messages.py`, reported off the sender's path as
described [above](#message-events-and-what-they-cannot-tell-you). A post with
several files is one message. Room facts are cached for fifteen minutes, so a
member count can be that far behind; who a sender is and an agent's runtime,
which do not change, for an hour. A room, sender or agent whose lookup
fails is not looked up again for five seconds, and its events report it as
`unknown` meanwhile; every other room carries on. Three failures in a row,
with no lookup succeeding between them, pause every lookup for five seconds.
Either way a database incident shows in the charts as a burst of `unknown`
rather than as missing messages.

**`message_sent`** — everything a participant chose to say in a room, on a
messaging platform or in Switch Console: the population the tenant is metered
for, reported after the write commits, by the transport or, for a Switch
Console chat, by the chat service. What Switch posts on a participant's behalf
— greetings, command replies, offline and refusal notices, a template's
kickoff — is not in it. Neither is a command a person types (`!reset`, a slash
command): commands are not metered, although the snapshot's activity counts
treat one as something the person said. Released servers sent this as
`room_message_sent`, beside an `agent_message_sent` for every agent's message
carrying its runtime, and did not count Switch Console chat at all.

| Property | Type |
|---|---|
| `sender_kind` | `user` \| `member` \| `bot` \| `agent` — only participants are metered, so `platform` does not occur here. `member` is a person in Switch Console; `bot` is an integration's post on a platform (see "People, bots and accounts") |
| `known_agent_type` | the sending agent's runtime, or `unknown` if the agent could not be looked up; only on an agent's message, left out otherwise |
| `agent_origin` | where the sending agent came from (see [Closed value sets](#closed-value-sets)); only on an agent's message, left out otherwise |
| `bridge_platform` | platform, `none` for an internal room, `unknown` if the room could not be read |
| `channel_type` | channel type, or `unknown` if the room could not be read |
| `console_chat` | tri-state — Switch Console made the room as a chat; `unknown` if the room could not be read. A person can write in Console in a room that is not one, such as a Slack-bridged room they joined there |
| `room_user_count` | number — the room's people, on a messaging platform and in Switch Console (someone who is both counts twice); left out if the room could not be read |
| `room_agent_count` | number — agent members; left out if the room could not be read |
| `has_attachment` | boolean |
| `in_thread` | boolean |
| `buddy_in_room` | tri-state — a switch-buddy is in the room; `unknown` if the room could not be read |
| `seconds_since_person_message` | number — on an agent's message, how long after the person's message it answers: from the first person's message in that room that no agent had answered yet, when this process saw it in the last hour. Only the first agent message after it carries one. Left out otherwise |
| `seconds_since_agent_reply` | number — on a person's message, how long after the last agent message in that room, when this process saw one in the last day. Left out otherwise |

The two reply times are kept in each process's memory, keyed by room, and say
nothing about what was written. With several replicas, a reply handled by
another replica than the message it answers carries neither, and a restart
forgets them. Charted with `known_agent_type` and `agent_origin`, the first is
how long people wait for an agent; the share of person messages whose
`seconds_since_agent_reply` is under a few minutes is how often people answer
an agent while it still matters. `turn_ended` carries how long a turn took
with the model family it ran.

The average of `room_user_count` over these events is the room size a typical
message is said to — weighted by messages, not by rooms. A room that could not
be read leaves both sizes out, so an average skips it. On an agent's message,
`room_user_count` separates an agent answering people from agents talking
among themselves. The snapshot's `room_users_mean` is the per-room figure, and
each period event's `message_count` is the same messages counted in the
database, so the two set side by side show how many events were lost on the
way.

**`agent_message_received`** — a message an agent was asked to act on:
addressed to it (by name, alias, role, or a direct room) *and* let through its
addressing policy and budget, whether or not the agent was there to take it.
Reported by the agent's consumer, where that is decided, so a message naming
two agents is two of these and one `message_sent`. Switch's own
auto-replies are excluded; a request Switch carries on a person's behalf is
included, as `platform`. A message a hosted agent's mailbox already holds — the
same message seen again — is not counted twice, and nor is a multi-file post
whose files arrive too far apart to be delivered together: it is counted with
its first file. A typed command addressed to an agent is not counted.
`agent_live` splits being asked from being there: filter on it to count only
the requests an agent could act on as they arrived.

| Property | Type |
|---|---|
| `sender_kind` | `user` \| `member` \| `bot` \| `agent` \| `platform` \| `unknown` — as for `message_sent` |
| `known_agent_type` | the receiving agent's runtime |
| `agent_origin` | where the receiving agent came from (see [Closed value sets](#closed-value-sets)). Messages to switch-buddy against messages to every other agent is how a falling Buddy share of a growing total shows |
| `bridge_platform` | platform |
| `channel_type` | channel type |
| `console_chat` | tri-state, as for `message_sent` |
| `has_attachment` | boolean |
| `agent_live` | boolean — the agent had a live session for the room when the message arrived. False when it was offline, still starting, or its cloud worker refused the message (stopped, broken, or a full mailbox); always false for a `session_passive` agent, which reads its messages later rather than live |
| `from_owner` | tri-state — the person asking owns the agent: someone using their own agent, rather than a colleague's or a shared one. `false` for an agent, an integration or Switch asking, and for a chat account no Switch account has claimed, or that more than one has; `unknown` when either could not be looked up |

Reported as the person who asked when Switch can name them: a person in Switch
Console, or a chat account exactly one Switch account has claimed. A person
asking from a chat account no one has claimed is counted by that chat account;
an app or an agent asking is nobody's. It is reported from the agent's
delivery, after the message was written, so the sender is read there: a
request from a messaging app says `source` `messaging_app`.

### Switch Console chats

What people do to their chats in Switch Console, reported by the chat service
once the change commits, so a change that rolls back is never reported. A chat
being made is `room_created` with `console_chat = true`; it is not reported
again here. Console lets a person manage any room they are in, not only the
chats it made, so the membership and list events carry `console_chat` too.
Each reports a change only: adding someone already in, or hiding a room that is
already hidden, reports nothing.

| Event | Properties | Sent when |
|---|---|---|
| `console_chat_became_group` | `trigger`: `person_added` / `agent_added` · `age_days` (number, left out if unknown) | a direct chat turned group, for good, because a second person or a second agent joined it. The creator rejoining is not a second person |
| `console_member_added` | `member_kind`: `person` / `agent` · `channel_type` (the room's after the add) · `console_chat` (boolean) | a manager added someone to a room from Console. Not the owner of an agent being put in a chat with it, which Switch does itself. A person added is also a `room_users_added`, which counts adds from everywhere; this one says it was Console and what kind of room |
| `console_member_removed` | `member_kind` · `left` (boolean): a person taking themselves out rather than a manager removing them, always `false` for an agent · `channel_type` · `console_chat` | someone was taken out of a room from Console |
| `console_room_hidden` | `channel_type` · `age_days` (number, left out if unknown) · `console_chat` | a person took a room off their own list |
| `console_room_shown` | as `console_room_hidden` | a person put a hidden room back. Not a room that came back on its own because something new was said in it, which is not reported at all |

`trigger` says which kind of chat people grow into groups: one shared with
colleagues, or one given more agents. `age_days` on `console_chat_became_group`
is how long a chat stayed 1-1 before it did. Hidden and shown, with their ages,
separate tidying a list from abandoning a chat; a chat that is archived is
`room_archived` with `console_chat`.

### Templates, chat accounts, services and devices

What people set up beyond rooms and agents. Each is reported as the person
whose request it was, unless it says otherwise.

| Event | Properties | Sent when |
|---|---|---|
| `template_run` | `template`: an official template's slug, `saved`, or `custom` (a document run without being saved) · `run_by_kind`: `user` / `agent` · `ran_on`: `server` (Switch ran it) / `client` (Switch Console ran it itself and reported it; counted once, as the run count is) · `room_count`, `agent_count` (numbers; only a run on the server knows them, left out otherwise) | a template run made what it describes |
| `chat_account_linked` | `bridge_platform` · `method`: `code` (the code Switch showed them) / `prompt` (tapping the number Switch sent the account) / `session` (signed in to Switch where the platform showed who they are) · `hours_since_first_seen` (number): since Switch first recorded the chat account, which is usually its first message to an agent; left out when that could not be read | a chat account confirmed it is a person's. Not reported for a code typed into a room as a command, which no telemetry service reaches |
| `service_connected` | `service`: the connection's slug (the ones `connections/catalog` ships, or `other`) · `method`: `oauth` / `token` (a key or a pasted credential) | a person connected a service for their agents |
| `service_disconnected` | `service` · `age_days` (how long it was connected; left out when that could not be read) | a person disconnected one |
| `agent_service_granted` | `service` | a person gave one of their agents a service |
| `device_enrolled` | `kind`: `console` / `daemon` / `ec2` · `adopted` (boolean): it took over one of the person's devices that was not running, agents and all | a device Switch runs agents on enrolled; one enrolled by a code is its owner's |
| `device_removed` | `kind` · `age_days` | a device was removed |
| `managed_agent_state_changed` | `desired_state`: `running` / `stopped` · `placement` | a person started or stopped a managed agent |
| `provider_login_given` | `provider`: the provider id (`claude`, `codex`, … as `providers/registry.py` names them; `other` for any other) · `placement` | a person gave a device a login for an AI provider |

### switch-buddy — reported as its owner's

switch-buddy is each person's own assistant, made from the official
switch-buddy template, and the way into Switch for a new person. An agent is a
buddy when the template install that created it is switch-buddy's
(`telemetry/buddies.py`), so a buddy renamed is still one and an agent named
`switch-buddy` by hand is not. Its events are reported as its owner's (see
[People](#people)) whoever's request or agent caused them, with the `source`
it came through, so meeting it, talking to it and what it then does for them
are one person's funnel in Amplitude:
`buddy_created` → `buddy_message_sent` → `buddy_replied` → `room_created` /
`agent_registered` with `created_by_buddy`, which are the owner's too.

| Event | Properties | Sent when |
|---|---|---|
| `buddy_created` | `known_agent_type`: the runtime it was made with · `created_by_kind`: `user` (a person ran the template, in Console or on the web) / `agent` (an agent ran it for them) · `placement` | a run of the switch-buddy template made one, whether or not the install could be recorded |
| `buddy_message_sent` | `sender_kind`, `bridge_platform`, `channel_type`, `console_chat`, `has_attachment`, as for `message_sent` | a person said something in a room a buddy is in. Reported as the person who said it when Switch can name them (signed in to Console or the web, or from a chat account exactly one person has linked); otherwise from a messaging platform, as the buddy's owner when they are the only person in the room (by the room's size as read in the last fifteen minutes), and by the chat account it came from in a room of several |
| `buddy_replied` | `bridge_platform`, `channel_type`, `console_chat`, as for `message_sent` · `seconds_since_person_message`: from the last person's message in that room this process saw in the last hour, left out when it saw none | the buddy said something. How long a person waited for an answer |

`message_sent` also says whether a buddy is in the room (`buddy_in_room`), and
`agent_origin` on message, session and request events says whether the agent
is a buddy, so the buddy's share of all use can be read without these.

### A person's way in — `person_milestone`

One event per person per milestone, the first time they reach it, reported as
theirs: `milestone` says which, `route` how they got there, and
`seconds_since_signup` (number) how long after their account was made, left
out when that could not be read. Claimed in the deployment's own milestone
table under the person's pseudonym, so it is sent once whatever restarts or
replicas there are, and the table holds nothing that names anyone. Only a
person with a Switch account can reach one: someone on a messaging platform
whose chat account is not linked is counted by `unlinked_person_active`
instead. A milestone reached before this shipped, or while telemetry was off, is
reported the next time it happens, as if it were the first.

| `milestone` | Reached when | `route` |
|---|---|---|
| `provider_connected` | a device of theirs reported a provider it can sign in to, whether they gave it a login through Switch (`provider_login_given`) or signed in on the device itself | `none` |
| `first_buddy_reply` | their switch-buddy said something | `buddy` |
| `own_agent_created` | an agent of theirs was made, other than a switch-buddy or a subagent | `buddy` (their switch-buddy made it), `template` (a template run on the server made it), `manual` (anything else: the Agents page, Switch Console, a key; also a template Switch Console ran itself) |
| `own_agent_used` | they asked an agent of their own, other than a switch-buddy, for something (`agent_message_received` with `from_owner`) | `buddy` (their switch-buddy made it), `template` (a template run made it), `manual`, or `none` when that could not be read |
| `first_room` | a room they made that is not a direct chat | `buddy` (their switch-buddy made it for them), `template`, `manual` |
| `messaging_app_connected` | a messaging app they connected reached its platform (`connector_added`, not a preconfigured one) | `none` |
| `first_teammate_post` | someone else said something in a workspace they made. Reported as the workspace's maker, its earliest member: it is their milestone, the first sign that a teammate came | `none` |

`route` is `none` where the question has no answer: there is one way to give a
provider login or connect a messaging app. Read the milestones as a funnel per
person, in order, with `seconds_since_signup` for where they slow down; the
last one a person reached is where they stopped. `onboarding_page` and
`buddy_step` on the web and Switch Console's onboarding events show the steps
before the first of these.

**How they heard of Switch is asked on the web only for now**: the sign-up
page reads the `utm_source` of the link that brought them (`referral` on
`account_created`), and the web's team survey asks (`heard_from` on
`team_survey_answered`). Switch Console's onboarding asks neither yet, so
someone who only ever set up in Console has `none`.

### Agent turns, approvals and controls

How an agent's work goes once it is asked, reported as the agent's owner's
(see [People](#people)), whoever asked.

| Event | Properties | Sent when |
|---|---|---|
| `turn_ended` | `known_agent_type` · `agent_origin` · `placement` · `model_family`: the family of model the turn ran (see [Closed value sets](#closed-value-sets)) · `outcome`: `replied` (it posted in the room) / `no_reply` (it ended without posting, and Switch posted "I finished without replying" for it) / `interrupted` (someone stopped it) / `error` · `error_kind`: `none` / `rate_limited` / `auth` (the provider refused its login) / `overloaded` / `too_large` (the request was over the model's limit) / `network` / `other`, from the provider's error class, never its message · `seconds_since_asked` (number): from the message that started the turn to its end, left out when the host did not say · `steered_count` (number): messages delivered into the turn while it ran · `queued_count` (number): 1 when the message that started the turn waited for an earlier turn to end, 0 otherwise, so its sum is the messages that waited | a session host reported a turn finished, once per turn. A turn Switch ends itself, for a session that went away or a cloud machine that restarted, is not reported |
| `session_control` | `action`: `reset` / `compact` / `interrupt` / `retry` · `via`: `room` (a command typed in a room) / `console_chat` (Switch Console's controls) · `all_agents` (boolean): the every-agent form, such as `!reset-all-agents` | a person reset, compacted, interrupted or retried an agent's session. Reported as the person who asked, and from a messaging app also by the chat account that asked |
| `approval_requested` | `kind`: `approval` (a permission request) / `questions` (a question form) · `known_agent_type` · `agent_origin` · `model_family` · `in_room` (boolean): it was shown in a room, not only in Switch Console | an agent's session asked a person for a decision |
| `approval_answered` | `kind` · `decision`: `accept` / `accept_for_session` / `decline` / `cancel` (an approval) / `answered` (a question form) / `expired` (nobody answered in time) / `closed` (the session took it back) · `answered_via`: `room` / `console_chat` / `web` / `console_session` (Switch Console's session view) / `none` · `known_agent_type` · `model_family` · `seconds_to_answer` (number, left out when unknown) | the request was settled, by a person or not. An answer from a room's card is the chat account's that answered, and its linked person's when one is |
| `provider_login_changed` | `provider` · `auth`: `ok` / `missing` / `expired` / `unconfirmed` / `unknown` · `placement` | a device reported its login for an AI provider changed state. `missing` and `expired` are a provider failure someone has to fix; reported as the device's owner's |

`outcome` and `error_kind` together are the provider failures: a run of
`rate_limited` or `overloaded` on one `model_family` is that provider's
trouble, not Switch's. `no_reply` is what "I finished without replying."
counts; that exact line is Switch's notice, so it is not in `message_sent`.
`agent_turn_unanswered` counts the same turns from the line as it is posted,
and its failed-turn variant too; `turn_ended` is the host's own report of the
turn, with the model and the wait. The
host posts it through the agent's own `post_message`, so only the exact line is
recognised: the longer line for a failed turn, which says why in free text,
stays the agent's message, and that turn is `error` anyway. Approvals
answered against requested, by `model_family`, say which models ask most and
how often people say no.

### Reactions — `message_reaction`

A person adding an emoji reaction to a message on a messaging app, or taking
one off, counted by their chat account, and reported as that person's when
their chat account is linked. The reaction itself is never sent as the platform named
it: it is read against a fixed table of common emoji (`telemetry/reactions.py`)
and only the table's name goes, with what it usually means.

| Property | Type |
|---|---|
| `bridge_platform` | platform |
| `reaction` | the table's name for it (see [Closed value sets](#closed-value-sets)), `other` for a standard emoji the table does not list, `custom` for a workspace's own emoji, whose name is whatever someone typed |
| `sentiment` | `positive` / `negative` / `neutral`, from the table, or `unknown` for `other` and `custom` |
| `change` | `added` / `removed` |
| `on` | whose message it was on: `agent` / `person` / `bot` (an integration) / `unknown` (a message Switch did not relay, or could not find) |
| `agent_origin` | where that agent came from; only when `on` is `agent` |

A thumbs-up on an agent's answer is the nearest thing to a rating people give
without being asked. Read `positive` against `negative` on `on = agent`, by
`agent_origin`.

Only rooms Switch carries are counted, and the bot's own reactions never are.
What each platform sends:

- **Slack** sends reactions only to an app subscribed to its `reaction_added`
  and `reaction_removed` events. The app manifests in the setup guides carry
  them; a workspace's own app made before this needs both added under Event
  Subscriptions and a reinstall, and the official app's manifest needs them
  too. Slack does not mark a workspace's own emoji, so they read as `other`.
- **Mattermost** reports every reaction once, whichever bots hear it. Like
  Slack, it does not mark custom emoji: `other`.
- **Discord** needs the reaction intents, which are not privileged; a server's
  own emoji is `custom`.
- **Teams** reports reactions on the bot's own messages only, so every Teams
  reaction is on an agent's post or Switch's.
- **Telegram** reports a reaction only in a group where the bot is an
  administrator. Custom emoji are `custom`; paid reactions are not counted.
- **Switch Console** has no reactions.

### The web dashboard's events — `switch_web.*`

The dashboard has no relay of its own: it posts what people do in it to its
own server (`POST /gateway/telemetry/events`), which checks every event against
the web catalogue (`telemetry/web_catalogue.py`, mirrored in
`gateway/src/telemetry/events.ts` and held equal by a test) and sends it on
under the `switch_web.` prefix, with `source = web`, as the signed-in person's.
An event not in the catalogue, or a value outside its set, refuses the whole
post with a 400. Open without a session, because the sign-in page reports
too; each client address (as the sign-in limits read it) may post 240 events a minute, at most 25 at a time, and the clients a proxy stands for share 20,000 a minute per process. With
telemetry off the server says so (`GET /gateway/auth/config`,
`telemetry_enabled`) and the dashboard sends nothing. Where a step is the same
as one Switch Console reports, the event and its values carry Console's names,
so the two funnels line up.

Every web event also carries `flint.session_id`, as Switch Console's do: when
the browser tab's visit began, in epoch milliseconds, kept in the tab's own
storage and started again after 30 minutes without an event. It groups a
visit's events and is derived from nothing but the clock. A post names one
visit (`session_id` in its body), and the server refuses a value too large to
be a time.

| Event | Properties | Sent when |
|---|---|---|
| `page_viewed` | `page`: the route, every parameter written `:id` (`/chats/agents/:id`), from the dashboard's pages (`gateway/ui.py`, `PAGE_PATHS`), or `other` | a page of the dashboard opened. Never the URL, so no id in it can reach the wire |
| `onboarding_page` | `page`: `sign_in` / `sign_up` / `password` / `license_read` (the sign-in page and its steps) / `choose_workspace` / `create_workspace` / `accept_invite` / `team_survey` / `license` / `meet_buddy` / `provider_setup` / `provider_login` / `setting_up` (Get started) / `welcome_chat` · `path`: `cloud` / `local` / `none` (how they will run switch-buddy, once the server has said) | a page of the way in opened; the last one a person reaches is where they stopped |
| `onboarding_action` | `action`: `sign_in` / `sign_up` / `oidc_started` / `mode_switched` / `workspace_created` / `invite_opened` (an invitation link opened, and whether it could still be read) / `invitation_accepted` / `invitation_declined` / `workspace_opened` / `invite_link_entered` / `survey_answered` / `license_accepted` / `sent_to_get_started` / `finish_later` / `start_over` / `session_load_failed` · `outcome`: `success` / `failure` · `failure_reason`: `none` / `invalid_credentials` / `rate_limited` / `disabled` / `country` / `email_taken` / `refused` / `conflict` / `invite_invalid` / `invalid_input` / `server_error` / `timeout` / `network` / `other` | something done on the way in, and how it went, from the server's answer |
| `buddy_step` | `action`: `start` / `skip` / `setup_opened` / `opened_existing` / `create_failed` (as Console's) / `provider_selected` / `choose_another` / `back` / `add_device` / `device_picked` / `use_console` / `login_given` / `login_failed` / `device_ready` / `device_failed` / `device_retry` / `created` / `try_again` / `long_setup` · `provider` · `path` · `login_kind`: `setup_token` / `api_key` / `auth_json` / `this_computer` / `vertex` / `browser` (the provider's own sign-in, in a browser, for the device) / `already_signed_in` / `none` · `opened_from`: `get_started` / `pending_entry` (Get started opened from a pending switch-buddy entry on Home, Agents or Chats, to start with a provider already signed in) · `failure_reason`: `none` / `https_required` / `device_not_ready` / `device_stopped_by_admin` / `device_error` / `login_timeout` / `login_refused` / `login_expired` / `invalid_login` (a login the page refused before sending: an unreadable sign-in file, an incomplete Vertex key) / `name_taken` / `template_refused` / `server_error` / `timeout` / `network` / `other` | a step on the way to switch-buddy in Get started |
| `buddy_setup_card` | `action`: `shown` / `platform_chosen` / `stayed_in_switch` / `connect_opened` / `link_opened` / `chat_created` / `retry` / `refused` / `opened_app` / `connect_another` · `step`: the card (`loading` … `done`) · `platform`: `slack` / `teams` / `discord` / `telegram` / `none` | something done on the cards in switch-buddy's Welcome chat that move it onto a messaging app |
| `home_action` | `action`: `chip` / `connect_ai` / `start_buddy` / `message` / `finish_getting_started` · `chip`, as Console's | something done on Home (`start_buddy`: started switch-buddy with the provider already signed in on their device) |

What a person does on the web that the server already reports (a room or chat
made, a message, an agent, a cloud machine, a connector) is the server's own
event with `source = web`, not a second one here.

### Decision routing — one per decision

One per message auto-route asked a decision service about
(`decision/client.py`). Neither says which room, agent or message: only
whether an agent was picked, how sure the service was, how long it took, and
which kind of backend answered, so the share of decisions that chose nobody,
failures by reason and latency percentiles can be read per backend.

**`decision_made`** — the service answered, with an agent or with nobody.

| Property | Type |
|---|---|
| `backend` | `server_default` \| `endpoint` \| `haiku_anthropic` \| `haiku_bedrock` \| `self_hosted` \| `gemini` — the server's own decision service as a workspace's default, a workspace's own endpoint, or a choice that service runs: Haiku, its self-hosted model, or Gemini |
| `outcome` | `agent` \| `none` |
| `confidence` | `none` \| `lt_0.5` \| `0.5_0.6` \| `0.6_0.7` \| `0.7_0.8` \| `0.8_0.9` \| `0.9_1.0` — the service's confidence in its choice, in tenths above one half; `none` when it gave none |
| `latency_ms` | number — measured by Switch around the whole request |
| `fallback` | `not_needed` \| `won` \| `lost` \| `primary_failed` \| `none` \| `unknown` \| `other` — whether the server's decision service needed its fallback model: the default answered before the fallback started (`not_needed`), the fallback answered first (`won`), the default answered after the fallback started (`lost`), or the fallback answered once the default failed (`primary_failed`); `none` when no fallback is configured, `unknown` for a workspace's own endpoint or a service that does not say, `other` for an outcome this release does not know |

**`decision_failed`** — the service gave no usable answer, so the message went
to nobody or to the room's triage agent.

| Property | Type |
|---|---|
| `backend` | as above |
| `reason` | `timeout` \| `unreachable` \| `error_status` \| `bad_answer` (not a decision, or an agent that was not a candidate) \| `key_unreadable` (a workspace key the server can no longer decrypt) \| `endpoint_refused` (a workspace endpoint the server's outbound policy does not allow: link-local, or private and not in `OUTBOUND_ALLOWED_PRIVATE_HOSTS`) |

### Resources, keys, groups and the rest

What each one is for, and how to make it fire, is under
[Every event, and how to make it fire](#every-event-and-how-to-make-it-fire).
This is what each carries. The resource and role events are sent once the
change is committed, never for one that rolled back, and a detach or a removal
only when there was something to detach or remove.

| Event | Properties |
|---|---|
| `reference_created` | `reference_type`; `read_visibility` (`private` \| `public`); `created_by_kind` (`user` \| `agent` \| `system`): `agent` for an agent's tool, or a template an agent ran; `system` for a template a person ran, which asked for the room rather than for each reference in it. Released servers sent `user` for all three |
| `reference_attached_to_room` | `reference_type` |
| `reference_detached_from_room` | `reference_type`. Only when it was attached; likewise the other detaches and `room_link_removed` |
| `reference_deleted` | `reference_type`; `age_days` (number) |
| `document_created` | `scope` (`library` \| `room`); `created_by_kind` (`user` \| `agent` \| `system`); `has_instructions` (boolean) |
| `document_attached_to_room` | none |
| `document_detached_from_room` | none |
| `document_deleted` | `scope` (`library` \| `room`); `age_days` (number) |
| `package_created` | none. Only a person can make one, so it does not say who did; released servers sent `created_by_kind`, always `user` |
| `package_attached_to_room` | `reference_count` (number); `document_count` (number) |
| `package_detached_from_room` | none |
| `package_deleted` | `age_days` (number) |
| `reference_type_created` | none |
| `reference_type_deleted` | `age_days` (number) |
| `api_key_created` | `key_type` (`agent` \| `registration` \| `bootstrap` \| `retired` \| `other`) |
| `api_key_revoked` | `key_type` (`agent` \| `registration` \| `bootstrap` \| `retired` \| `other`); `age_days` (number) |
| `room_group_created` | `has_parent` (boolean) |
| `room_group_deleted` | `room_count` (number); `age_days` (number) |
| `template_created` | `template_kind` (`room` \| `group` \| `agent` \| `other`) |
| `template_deleted` | `template_kind` (`room` \| `group` \| `agent` \| `other`); `age_days` (number) |
| `agent_request_refused` | `operation` (`list_templates` \| `get_template` \| `run_template` \| `save_template` \| `update_template` \| `delete_template` \| `create_room` \| `create_room_from_yaml`); `reason` (`not_found` \| `not_yours` \| `name_taken` \| `visibility_not_allowed` \| `invalid` \| `too_large` \| `has_warnings` \| `missing_agents` \| `agent_creation_console_only` \| `agents_not_created` \| `run_undone` \| `busy` \| `run_paused` \| `run_stopped` \| `repeat` \| `kickoff_ignored`) |
| `room_link_created` | none |
| `room_link_removed` | none |
| `room_role_defined` | `exclusive` (boolean) |
| `room_role_deleted` | none |
| `room_users_added` | `user_count` (number): people added to a bridged room who are now in it; the one person added to a Switch Console chat, including an owner an agent puts in a room it made; or the people a Console chat is created with, not counting the person who created it. Not sent when nobody was added |
| `room_users_removed` | `user_count` (number); `removed_by_kind` (`user` \| `platform`) |
| `connector_configured` | `bridge_platform`; `is_preconfigured` (boolean) |
| `invitation_sent` | `delivery` (`sent` \| `not_configured` \| `failed` \| `not_requested`), `role` (`admin` \| `member`), `addressed` (boolean: to one e-mail address, as against a link) |
| `invitation_accepted` | `age_hours` (number), `role`, `new_account` (boolean: the account was made in the hour before — a sign-up the invitation brought in) |

### Room schedules

Messages Switch posts to a room's agents on a timer. A schedule a switch-buddy
set up is `by_buddy`: the half of onboarding where an agent comes back on its
own, without anyone writing to it. None of these carries the schedule's text,
its time or its room.

| Event | Properties |
|---|---|
| `room_schedule_created` | `schedule_kind` (`once` \| `recurring`); `set_by` (`user` \| `agent`); `by_buddy` (boolean); `agent_count` (number): the agents it is addressed to |
| `room_schedule_fired` | `outcome` (`posted` \| `paused` \| `skipped`); `reason` (`none` \| `author_lost_room` \| `setter_left` \| `no_agents` \| `room_read_only` \| `room_allowance`); `schedule_kind`; `by_buddy`; `late` (boolean): sent after it was due, once, after Switch was down. One per run falling due: `posted` went to the room, `paused` stopped the schedule instead and told the room why, `skipped` held a run for a frozen or archived room, or one whose room's allowance for scheduled posts was spent |
| `room_schedule_removed` | `change` (`deleted` \| `paused`); `removed_by` (`user` \| `agent`); `schedule_kind`; `by_buddy`; `age_days` (number). A person or agent deleting or pausing one; a pause the scheduler makes itself is a `room_schedule_fired` |

### Closed value sets

`bridge_platform`: a platform this build registers — today `slack` |
`mattermost` | `discord` | `teams` | `telegram` — or `none` | `unknown`. The
set is read from the platform registry when an event is checked, so a new
platform adds its own value; a platform key is code, a short lowercase name,
never anything an operator typed. `none` is "no bridge" (an internal-only
room); `unknown` is "there is one and it could not be named", because the
lookup failed or its platform is no longer registered. The two are kept apart
because collapsing them would misreport a Slack-bridged room as internal-only
whenever that lookup has a transient error.

`channel_type`: `channel_public` | `channel_private` | `direct` | `none` |
`unknown`, with `unknown` meaning what it does for `bridge_platform`. Every
event with a `channel_type` accepts `unknown`, but only the message events send
it today; the room events read the type from a row they already hold.

`agent_origin`: `buddy` | `official_template` | `other` | `unknown`. Where an
agent came from, read from the server's own record of the template run that
made it (`template_installs`), never from a name: `buddy` is a switch-buddy,
`official_template` an agent from any other template that comes with Switch,
`other` everything else (made by hand, by an agent, or from a saved template),
and `unknown` a lookup that failed. A switch-buddy made before template runs
were recorded, and never matched to one since, reads as `other`.

`model_family`: `fable` | `opus` | `sonnet` | `haiku` | `gpt-codex` | `gpt-5` | `gpt-4` | `o-series` | `gemini` | `deepseek` | `qwen` | `kimi` | `glm` | `grok` | `mistral` | `llama` | `default` | `other` | `unknown`. The family of model an agent ran,
read from the model id its provider reported against a fixed table
(`telemetry/models.py`) by substring, the more specific first (`gpt-5-codex` is
`gpt-codex`, not `gpt-5`). Only the family is sent, never the id, which is
free text a provider can put anything in. `default` is no id at all (the agent
ran its provider's default, which the provider does not name); `other` an id
the table does not know; `unknown` no record of the model at all, which only
`approval_requested` sends: a request on a session no turn has ended on in that
process yet, for an agent Switch does not manage.

`reaction` (`message_reaction`): positive `thumbsup`, `heart`, `tada`, `joy`, `smile`, `clap`, `raised_hands`, `pray`, `fire`, `rocket`, `100`, `star`, `muscle`, `ok_hand`, `check`;
neutral `eyes`, `thinking`, `wave`, `bulb`, `question`, `hourglass`, `surprised`; negative `thumbsdown`, `x`, `warning`, `confused`, `cry`, `rage`, `facepalm`; and
`other` and `custom`, whose `sentiment` is `unknown`. Each name stands for the
platforms' short names and characters for it, skin tones and presentation
selectors ignored, so `:+1::skin-tone-3:` on Slack and 👍 on Discord are both
`thumbsup`.

`heard_from` and `referral`: `search` | `social_media` | `colleague` | `github`
| `marketplace` | `event` | `newsletter_blog` | `ai_assistant` | `other` |
`none`. `referral` reads a link's `utm_source` into these by pattern
(`gateway/src/telemetry/referral.ts`: `google` is `search`, `linkedin`
`social_media`, `chatgpt` `ai_assistant`, and so on); a source it does not
recognise is `other`, and none at all `none`.

`reference_type`: `google_drive` | `confluence` | `github` | `jira` | `other`. The
four built-in types; a user-defined type's slug is free text, so it reports as
`other`.

`sender_kind`: `user` | `member` | `bot` | `agent` | `platform` | `unknown`.
`user` is a person on a messaging platform, `member` a person in Switch
Console, and `bot` an integration posting on a platform (see "People, bots and
accounts"); `platform` is Switch itself speaking; `unknown` a sender whose
client could not be looked up.

`outcome`: `success` | `failure`. `failure_reason` is an enumerated code per
event, `none` on success — never an exception message.

`bridge_connected.failure_reason` is `none` | `auth_failed` | `network` |
`platform_error` | `config_invalid` | `unknown`. `bridge_disconnected.reason`
takes the same failure codes without `none`, plus `shutdown` and `restart`. The
failure codes are shared because one classifier feeds both: a value that
classifier can produce and only one of the two declares is an event that fails
validation at the moment a bridge drops — which is precisely the event worth
not losing.

**Tri-state facts**: `true` | `false` | `unknown`, for a yes/no property the
server can fail to establish (`room_archived`/`room_deleted`.`was_ever_active`,
`connector_removed`.`was_ever_connected`, and `console_chat` on the message
events, which read the room through a lookup that can fail; the room events
hold the row, so theirs is a boolean). Not a boolean, deliberately — a
property that can be unknown is a three-valued fact, and collapsing the failed
case into `false` reports a guess as a claim the code has no evidence for.

Where a duration, an age or a size cannot be known — a deployment with no
install clock, a bridge whose configuration timestamp is unreadable, a row
whose `created_at` could not be read, a room that could not be looked up — the
property is left off the event rather than sent as `0` or `-1`. `0` would read
as "it happened instantly" or "created just now", and a sentinel such as `-1`
is summed and averaged like any other value unless every chart filters it,
where an absent property is skipped by every aggregation. These are the only
properties that may be missing: `age_days`, `age_hours`,
`seconds_since_install` and `seconds_since_configured` on `connector_added`,
`duration_ms` on `bridge_connected`, `provisioning_seconds`, the room sizes on
`message_sent`, `known_agent_type` on `message_sent`, which only an agent's
message carries, and the times added with the onboarding milestones:
`seconds_since_person_message`, `seconds_since_agent_reply`,
`seconds_since_asked`, `seconds_to_answer`, `seconds_since_signup` and
`hours_since_first_seen`, each left out when there was nothing to time from. Servers released before this sent `-1` instead.

Any property whose value is not in its declared set is a bug. It should raise
where the event is built rather than be coerced, dropped, or silently widened
to a value nobody added to the catalogue. This is a different statement from
the tri-states above: `unknown` is fine *as a value the catalogue itself
declares* for the handful of properties that need it — what must never happen
is a value reaching the wire that the catalogue does not know about.

## Consent

A Switch server reporting its usage to a vendor relay is a different question
from a desktop app doing it, because the deployment may be a customer's and the
usage may be theirs.

The Console's answer is opt-out: sharing defaults to on, a first-run notice
says so and carries the off switch, and the answer is re-read on every event so
revoking takes effect immediately (see `docs/TELEMETRY.md` §4). **The server's
own default is the opposite**: telemetry is off unless switched on, it is one
setting, and when it is off no request is made at all. On a server the Console
runs, that one setting is the Console's answer, as below.

Who sets that one setting depends on who deployed the server. On a stack an
operator brought up themselves, they set `TELEMETRY_ENABLED` — in the `.env` for
the standalone compose file, or in the chart's values. On a stack **Switch
Console runs for a user**, the Console sets it from that user's "Share usage
data" answer at every start, in both directions, so the person running the
server and the person answering are the same person and answer once
(`CHOO-2890`). Because the gate is read at boot, a change to the answer reaches
a running server only when it restarts; the Console says so on the server's page
and offers the restart rather than taking it.

This interacts with the milestone events in a way worth stating: a deployment
that enables telemetry three months in has already passed most of its
activation funnel. Milestones are claimed while telemetry is off and never
reported retroactively, so such a deployment sends `deployment_installed`,
dated to its install, and nothing else of the funnel it already passed — which
is correct, and better than a backfilled figure that would read as an instant
activation. Nothing about the time it was off is reported: the period counts
and room activations start from the moment telemetry was switched on.

This is a setting an operator controls, and it must be documented where they
will see it before they deploy — not only in this note. What is sent, where it
goes, and how to turn it off belongs in the deployment documentation.

## What this needs from the export path

The seam with `CHOO-2807`. The catalogue above needs the export path to provide:

1. **A send taking an event name and a flat map of properties**, emitting one
   OTLP log record with the resource attributes above, the `switch_core.` prefix,
   and the name in both required places.
2. **Non-blocking emission.** A slow or unreachable relay must never delay a
   request, a message send, or a bridge event. A failed send is logged and
   dropped; telemetry is never worth a user-visible stall.
3. **The consent gate inside the send**, so that no call site can bypass it and
   no new event can forget it.
4. **The deployment id and `installed_at`**, generated and persisted once.
5. **A closed catalogue with the property allow-list enforced at the boundary**,
   so an event carrying an undeclared property fails rather than shipping it.

Nothing on that list is specific to product events; each is equally needed for
operational ones, which is why it belongs to the shared path rather than here.

## Checking it works

Three layers, and they fail differently — a green one above does not prove the
one below it.

**What Switch would send.** Start the local stand-in for the relay and point a
development server at it:

```
python scripts/otlp_sink.py
# then, in the server's environment:
TELEMETRY_ENABLED=true
TELEMETRY_ENDPOINT=http://localhost:4318
TELEMETRY_SNAPSHOT_INTERVAL_HOURS=0.02
```

The endpoint is the **base** URL — `/v1/logs` is appended, the same convention
the operational export follows. A value carrying the signal path is refused at
startup, because posting to `/v1/logs/v1/logs` would be a 404 the relay reports
once per event into a log nobody is reading.

Product events are batched: they arrive at the sink up to five seconds after
they happen, several to a request. Whatever is buffered at shutdown is posted
on the way out, several batches at once, within a one-second shutdown budget:
the message worker's drain takes at most 0.4 seconds of it and the sink has
the rest. What cannot be posted in that time is lost, and the server log says
how many events that was.

The same sink serves the operational export, so one process shows both streams. Every event is printed as it arrives, decoded, with all of its
properties. Create a room, register an
agent, connect a bridge, send a message, and watch. The first snapshot lands
about a minute after boot, so the whole catalogue is exercisable in a few
minutes without anything leaving the machine.

**That the numbers are right.** Each snapshot pass logs a one-line summary at
`INFO` before sending — rooms, active rooms, users, agents, messages. Compare
it against the same counts taken straight from the database. If they disagree,
the snapshot's query is wrong and the relay would have accepted the wrong
answer without complaint.

**That the relay accepts it.** This is the layer that fails silently, and the
only one that cannot be checked locally. A 200 does not mean a record was
kept: OTLP reports partial success in the response body, so
`python scripts/otlp_sink.py --reject 1` is how to check Switch notices — it
should log a warning naming the event. `--fail 503` checks the other
direction, that a refused send is logged and dropped rather than raising into
whatever was happening at the time.

Against the real relay, the only proof is a staging deployment with reporting
on for one interval, and the events appearing downstream. Nothing short of
that tests the vendor's own filtering.


### Every event, and how to make it fire

Work down the list against a local sink
(`python scripts/otlp_sink.py`) and each one prints as it arrives with all of
its properties.

Two things to set up first, or a third of the list cannot fire at all:

- **Start from an empty database.** Milestones are armed only when the identity
  migration runs against one with no rooms, agents or messages. On a database
  that already has content `installed_at` is null and the six `first_*` events
  are suppressed for good — correctly, but it means an upgraded dev box can
  never be used to test them.
- **Shorten the snapshot interval.** `TELEMETRY_SNAPSHOT_INTERVAL_HOURS=0.02`.
  The first pass is 60s after boot and it polls every 5 minutes, so with the
  default of 24h you would see one snapshot and nothing else.

**At boot, with no action at all**

- `deployment_installed` — fires once, at the first boot with telemetry on,
  dated to the install. `main.py`, after the migration. Absent on an upgraded
  database, by design.
- `deployment_started` — every boot. Same place.
- `usage_snapshot` — 60s after boot, then each interval.
  `telemetry/reporter.py` → `run_once`.
- `usage_day_counted`, `usage_week_counted`, `usage_month_counted` — with the
  snapshot, from its second pass, for each day, week and month that ended
  since the pass before.

**Accounts, workspaces and cloud machines** — `gateway/auth_routes.py`,
`gateway/oidc_routes.py` and `gateway/workspace_creation.py`; the machines in
`gateway/hosted_machines.py`, `gateway/cloud_controllers.py` and
`gateway/hosted_controller.py`. The machine events need a server offering
cloud machines, with a controller that reports; a plain local server sends
none of them.

- `account_created` — sign up on the sign-up page (`POST /gateway/auth/signup`,
  `method: signup`), or sign in with single sign-on as someone with no account
  yet (`oidc`). A single sign-on sign-in that links an existing account sends
  nothing, and so does an operator's `switch-accounts create`. `admin` was the
  operator's `POST /gateway/users`, which is gone.
- `signup_refused` — sign up while sign-up is switched off (`disabled`), with
  an email that already has an account (`email_taken`), or past the hourly cap
  (`rate_limited`).
- `workspace_created` — create a workspace; `new_organization` is true when an
  organization is created with it.
- `cloud_machine_requested` — `POST /gateway/hosted-machines/ensure` for a
  workspace whose owner has no machine (`new`), or whose owner's machine is
  stopped, retained or serving another workspace. Asking for one already
  running sends nothing.
- `cloud_machine_ready` — the machine's controller reporting at its current
  revision. `provisioning_seconds` only the first time it is ever ready.
- `cloud_machine_failed` — a machine that has not come up 10 minutes after it
  was asked for, whose owner has left all its workspaces, or that reports an
  error. Not again while it stays in error.
- `cloud_machine_woken` / `cloud_machine_idle_stopped` — leave a machine idle
  until Switch puts it to sleep, then address its agent.
- `cloud_machine_started` / `cloud_machine_stopped` — its owner starting or
  stopping it (`POST /gateway/hosted-machines/{id}/lifecycle`).

**Rooms** — `room_service.py` throughout; gateway routes under `/gateway/rooms`

- `room_created` — `POST /gateway/rooms`. Check `created_by_kind` is `user`
  here, `agent` when an agent creates one through its MCP tool or a template
  it runs, and `system` when Switch is invited to a channel on a bridged
  platform. Those three paths are the whole point of the property; test at
  least the first two.
- `first_room_created` — the same call, first time only, and only for a
  user-created room.
- `room_agents_added` — `POST /gateway/rooms/{id}/agents`. Adding an agent
  already in the room correctly emits nothing.
- `room_agents_removed` — `DELETE /gateway/rooms/{id}/agents/{agent_id}`.
- `room_archived` — archiving from the gateway, and from an agent's
  `archive_room` tool. Unarchiving emits nothing.
- `room_deleted` — `DELETE /gateway/rooms/{id}`. Check `was_ever_active` is
  true when someone had spoken in it: it is read before the delete, because the
  cascade takes the messages.
- `room_became_active` — **needs two snapshot passes.** Create a room with an
  agent in it, have a human post, then wait for the pass *after* the one that
  first saw it. Derived from the message table rather than emitted at send
  time.
- `first_room_active` — the same pass, once ever, user-created rooms only.

**Agents** — `bridges/agent/protocol/agent_core.py`

- `agent_registered` — registering a new agent. `registration_path` should be
  `gateway` from the dashboard or Console, `personal_key` from a user's own
  registration key, `bootstrap` from the deployment-wide token. Re-registering
  an existing agent correctly emits nothing.
- `first_agent_registered` — the same call, first time only.
- `agent_deleted` — `DELETE /gateway/agents/{id}`. Carries how old it was and
  how many rooms it was in, both read before the row goes.

**Connections and sessions** — `bridges/agent/api/handlers.py`, and the
connection registry

- `agent_connected` — an agent opening its event stream. A supervisor
  reattaching to a connection it already had correctly emits nothing.
- `first_agent_connected` — the same, once ever. On a deployment that claimed
  `first_session_started` before this release, it is claimed at boot and never
  sent.
- `agent_disconnected` — kill an agent and wait for the heartbeat sweep (a few
  seconds) and then the two-minute grace. Reported through a listener on the
  registry, so every path that closes a connection reports, not just the sweep.
- `session_started` — `POST /agent-sessions/{id}/started` from a session host
  (`bridges/agent/api/activity_routes.py`), with a UUID id. A repeat for the
  same agent and session emits nothing, across restarts, for 7 days.
- `first_agent_session` — the first `session_started` a deployment sends, once
  ever; claimed at boot without sending on a deployment that already had
  sessions (see the milestone table).

**Messages** — `telemetry/messages.py`, fed by `transport/postgres.py` and
`delivery/recipient.py`

- `message_sent` — any person or agent posting in any room, Switch Console
  chats included. A post with three files is one event. A command reply or an
  offline notice is none. An agent posting, through its MCP tool or the HTTP
  API, carries its runtime.
- `agent_message_received` — tag an agent, or write in a direct room with one.
  Tag two agents and there are two. Tag an agent whose policy refuses you and
  there are none.
  Tag your own agent from a linked chat account and `from_owner` is true.
- The reply times — post as a person in a room with an agent and let it answer:
  its message carries `seconds_since_person_message`; answer it and yours
  carries `seconds_since_agent_reply`.

**A person's way in** — `telemetry/milestones.py`, called from where each
happens. Use a fresh account: each fires once per person, ever.

- `person_milestone` — give a device a provider login (`provider_connected`),
  get a first answer from switch-buddy (`first_buddy_reply`), make an agent on
  the Agents page or have switch-buddy make one (`own_agent_created`), then
  tag it (`own_agent_used`), make a room that is not a direct chat
  (`first_room`), connect a messaging app (`messaging_app_connected`), and have
  a second account post in the workspace (`first_teammate_post`, as the
  first account's).
- `referral` and `heard_from` — open the sign-up page through a link with
  `?utm_source=linkedin` and sign up (`social_media`); answer "How did you
  hear about Switch?" in the team survey.

**Turns, approvals and controls** — `session_activity/`, the agent commands,
and `management/`

- `turn_ended` — any turn an agent's session finishes. Make the agent end
  without posting for `no_reply`, stop it for `interrupted`, and give it an
  expired provider login for `error` with `auth`.
- `session_control` — `!reset`, `!compact` or `!interrupt` in a room, the
  same from a Switch Console chat, or Stop on an agent's activity message in
  a bridged room.
- `approval_requested` / `approval_answered` — an agent without bypass asking
  to run a command; answer from the room's card, or let it time out for
  `expired`.
- `provider_login_changed` — sign a device's provider CLI out, or let its login
  expire, and wait for the device to report.

**Reactions** — `bridges/collaboration/`

- `message_reaction` — react to an agent's message in a bridged room, then take
  the reaction off. On Slack the app needs the reaction events (see above).

**Decision routing** — `decision/client.py`

- `decision_made` — with `decision_routing` on and a decision service set up,
  `!auto-route on` in a room and post an untagged question. "thanks!" is not
  asked about, so it emits nothing.
- `decision_failed` — the same with the decision service stopped
  (`unreachable`), or slower than `DECISION_TIMEOUT_SECONDS` (`timeout`).

**Connectors** — `bridges/collaboration/lifecycle_service.py`

- `bridge_connected` — a bridge reaching its platform. Also fires with
  `outcome: failure` when it cannot; try bad credentials.
- `connector_added` — the *first* successful connect for that bridge, ever.
  Restarting a working bridge correctly emits nothing.
- `first_connector_added` — the first connector a person added on the
  deployment. A connector a setup step registers never claims it.
- `bridge_disconnected` — stopping a bridge (`reason: shutdown`), restarting
  one (`restart`), or a live bridge crashing.
- `connector_removed` — `DELETE /gateway/collaborations/{id}`. Check
  `was_ever_connected`: it reads the durable record, so a connector that worked
  months ago and was down at removal still reports true.

**Resources, keys and groups** — `bridges/resource/service.py`, and the
gateway routes under `/gateway`

- `reference_created` / `reference_attached_to_room` / `reference_deleted` —
  make a reference, attach it to a room, delete it. Only the four built-in
  types are named; a user-defined type reports as `other`, because its slug is
  free text somebody chose.
- `document_created` / `document_attached_to_room` / `document_deleted` —
  `scope` is `library` for one in the shared library and `room` for one an
  agent authored inside a room.
- `package_created` / `package_attached_to_room` / `package_deleted`. The
  attach carries how many references and documents came with it.
- `api_key_created` / `api_key_revoked` — mint and delete a key. The label is
  never sent, only what the key is *for*.
- `room_group_created` / `room_group_deleted` — the delete carries how many
  rooms were filed under it, read before the delete. A group an agent makes
  with its tool, or a group template makes, is created too.
- `invitation_sent` / `invitation_accepted` — invite someone to a tenant and
  accept it. Accepting an invitation you already hold reports nothing, because
  nobody joined.
- `agent_create_refused` — an agent's `create_agent` on a machine that is
  offline, or with a provider it lacks.
- `agent_first_reply` — any new agent's first post in a room.
- `agent_turn_unanswered` — address an agent and have it end the turn without
  posting (ask it something that needs no reply and tell it not to answer).
- `room_schedule_created` — `POST /gateway/rooms/{id}/schedules`, or an
  agent's `create_room_schedule`. `set_by` is `agent` for the tool.
- `room_schedule_fired` — a schedule falling due: a `run_at` a minute ahead is
  the quickest. Pause it by removing its agents from the room first to see
  `paused` with `no_agents`.
- `room_schedule_removed` — delete one, or pause it (`PUT …/paused` or the
  agent's `pause_room_schedule`). Resuming reports nothing.

**Creating is intent; attaching is use.** Both are reported, and the distance
between them is the signal: a library of references nobody ever attached says
something quite different from one attached constantly. The snapshot carries
`reference_count` and `reference_attached_count` side by side for the same
reason.

**Everything else with a lifecycle**

- `reference_type_created` / `reference_type_deleted` — registering a *type*,
  which is an owner extending what Switch can point at, not making a reference.
- `template_created` / `template_deleted` — `template_kind` names the three the
  product uses and reports anything an operator invents as `other`. Saved or
  deleted in the gateway or by an agent's `save_template` / `delete_template`.
- `agent_request_refused`: an agent asked for something a rule says no to:
  a template it did not save, a run that would need a new agent, a room in a
  paused or stopped run. `operation` and `reason` are fixed lists; which agent
  and which template stay in the server log.
- `room_link_created` / `room_link_removed`, `room_role_defined` /
  `room_role_deleted`, `room_users_added` / `room_users_removed`. A role is
  defined in the gateway, by an agent's `define_role`, or with the room it
  belongs to (an agent's `create_room`, or a template); one per role. An
  agent's `delete_role` is a `room_role_deleted` too.
- `reference_detached_from_room` / `document_detached_from_room` /
  `package_detached_from_room` — the inverse of the attach events, so a
  resource tried and dropped is distinguishable from one never used.
- `connector_configured` — the bridge row being written, which is not the same
  as it connecting. `is_preconfigured` separates the setup step's own
  connector from one a person added. Many of these and few `bridge_connected` is a deployment
  whose setup is failing, and only the pair shows it.

**Deliberately not reported**, so the boundary is stated rather than
discovered: edits that change a setting rather than create or remove
something — an agent's icon, display name or addressing policy, a room's
visibility, protection or observe config, moving a room between groups,
renaming anything. They are configuration, not adoption, and each would be an
event that fires constantly and answers nothing. Ask if one of them turns out
to matter.

**What a pass has not proved**

Every event firing locally says the call sites are wired and the payloads are
well-formed. It says nothing about whether the relay accepts them — that needs
one event watched arriving downstream, which no local check can substitute for.

## Open questions

- **Query cost at scale.** The snapshot is roughly twenty queries per tenant,
  including two seven-day `DISTINCT` scans over `messages` and a window function
  over the message table. Nobody has run it against a production-sized dataset.
  That is the open question most worth answering before this is switched on for
  a large deployment.
- **Cost of the snapshot.** Several of its counts are distinct-count queries
  over the message table across a seven-day window. On a large deployment that
  is not free, and it should be measured before it runs daily on a live
  instance.
- **Self-hosted versus hosted.** The consent default is right for both, but a
  customer-operated deployment may warrant saying more in the docs than a
  pilot instance does.
- **Retention and deletion.** Owned by the relay rather than by Switch, but an
  operator who turns telemetry off will reasonably ask what happens to what was
  already sent. The answer should exist before someone asks.
