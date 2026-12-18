# Data retention

What Switch deletes on its own, what a workspace can ask it to delete, and how
that relates to the GDPR. The first half describes what is built. The second
half is a design note for what is not built yet, so later work starts from a
shared picture and not from scratch.

## What is built

### A message-retention window per workspace

Each workspace keeps room messages forever until a workspace admin sets a
window on the Workspace page ("Data retention"). With a window of N days, room
messages older than N days are deleted from every room in the workspace,
archived rooms included. Their attachments go with them, as does the record of
which chat-platform post carried each message.

- **Storage.** `tenant_retention_policies` holds one row per workspace that has
  a window. No row means keep forever, so turning retention on is always the
  workspace's choice and never a deployment default.
- **API.** `GET`, `PUT` and `DELETE /tenants/{id}/retention` read, set and clear
  the window. `GET /tenants/{id}/retention/preview?days=N` counts what a window
  would delete now, which the page shows before anything is saved. All four are
  limited to workspace admins.
- **Audit.** Setting and clearing the window are recorded as
  `retention_policy.set` and `retention_policy.cleared`, with the previous and
  new values.
- **Enforcement.** A pass runs at startup and then hourly, as a background
  task of its own (`retention_loop` in `retention/service.py`). It is kept out
  of the session-activity upkeep loop, which expires approval requests every
  few seconds, so a long pass cannot hold up what unblocks a stuck session. A
  change therefore takes effect within the hour, not in the request that made
  it. Deletion runs in batches of 1000 messages, each in its own transaction,
  and each workspace gets two minutes per pass. A larger backlog, such as the
  first pass after a short window is set on an old workspace, is finished by
  the passes after it, and running out of time logs a warning. Messages, unsent
  chat uploads, files and leftover records are separate steps: one failing is
  logged and does not skip the others.

### Message numbering survives deletion

Messages are numbered per room (`messages.seq`), and every delivery cursor is a
position in that sequence. New numbers came from "highest existing + 1", so a
room whose messages had all been deleted would have started again at 1. Every
cursor already past that point would then have silently skipped the new
messages. `rooms.seq_floor` records the highest live position deleted
(retention, erasure, a platform deletion), and numbering continues above
whichever is higher. Reconstructed
history (negative `seq`) never moves the floor.

Other effects of deleting old messages, all already handled:

- `read_context` reads by time window and reports `truncated` correctly.
- A reply whose thread root has been deleted shows the root as elided.
- Unread counts come from an in-memory buffer, not from the table.
- Posting a new reply into a thread whose root was deleted is refused with
  "thread_id not found". That is a visible failure, not a silent one.

One effect is not signalled. A message an agent has not yet received (its
cursor is behind it) and that ages out is simply never delivered, with no
"history lost" notice. In practice this needs an agent to be days behind a
room. A window shorter than the longest an agent may be offline is a choice
the workspace makes with that trade-off.

A downgrade past this migration drops `seq_floor`, so a room retention has
emptied numbers from 1 again, and cursors past that point skip new messages
until they are reset.

### Orphaned files are swept

Attachment bytes live in `media_blobs`, which deliberately has no foreign key to
the attachments that use it: two messages may quote the same file. Every hourly
pass deletes blobs that no attachment row refers to, whatever the workspace's
policy, because an orphaned file is not something anyone chose to keep. That
covers files left behind by retention and also those left behind when a room is
deleted, which nothing cleaned up before.

A blob is only a candidate once it is a day old. A file is uploaded before the
message that carries it, in a separate transaction. A blob named by a chat
upload that is staged but not yet sent is not a candidate while the upload
waits.

### Unsent chat uploads expire

Switch Console uploads a file before the message that carries it, and the
upload is kept as a staged upload (a `chat_operations` row of kind `upload`)
naming its blob. One that no message uses within
`CHAT_STAGED_UPLOAD_TTL_SECONDS` (a day by default, the age at which any other
unreferenced file goes) is deleted by the hourly pass, in the step before the
file sweep, so its blob goes in the same pass once it is a day old. An upload
a message carries is kept for as long as that message has its attachment;
once retention or a deletion removes the message, the upload is unused and
expires like any other.

Until then, one person may have at most `CHAT_STAGED_UPLOAD_MAX_FILES` files
(50), of `CHAT_STAGED_UPLOAD_MAX_BYTES` in all (200 MB), staged and not sent in
a workspace. A further upload is refused with why, and what to do: send them,
or wait for them to expire. An upload id or request id is at most 128
characters.

### Deletions and edits on chat platforms are followed

Switch's copy of a message follows what is done to it where it was written
(`retention/platform_deletes.py`, called by each bridge's `CollaborationCore`).

- **A deleted post** deletes its room message at once: every file of a
  multi-file post, their attachment rows, the record of which platform post
  carried it, the copies stored as events for agents (`agent_events`), a
  question still waiting for the decision service, a multi-file post still
  assembling, and the stored files nothing else refers to. The files go
  without the sweep's day of grace, as erasing a person's do, because they are
  known to have been attached.
- **Only what was written on that platform follows it.** A post the bridge
  made for a message written in Switch (an agent's reply, a card) is the copy,
  not the original, and deleting it on the platform leaves the room message
  alone. The bridge deletes its own posts too (typing notices, answered
  cards), and platforms report those like any other deletion. A post is
  recognised as written on the platform by its sender: the person's identity
  on that bridge.
- **An edited post** has its message's words replaced in place, and the words
  in the agents' copies too; the old words are not kept. The content is
  stamped `com.switch.edited_at`. The row keeps its `seq`, so no reader is
  handed it a second time: an agent that already received it keeps what it
  received, and anyone reading from then on reads only the new words. An edit
  addresses no one afresh. The new words pass Switch Trust as a new message
  would; words it refuses are not stored, and nor are the withdrawn ones, so
  the message is deleted. An edit to a post Switch never stored (one Switch
  Trust blocked, or from before the channel was bridged) changes nothing and
  never writes a new message.
- **A deleted channel** takes every message of its room with it, whoever
  wrote them, in batches of 1000 each in its own transaction, and the room is
  unlinked from the channel and kept as a room of Switch alone. A room has one
  channel, so the room is wholly the channel's copy. **An archived channel**
  only unlinks the room: archiving can be undone on Slack and Mattermost, and
  linking the room again relays from then on.
- **Numbering.** A deleted post usually leaves a gap in the middle of its
  room, as erasing a person already does. Readers page on `seq > cursor`, so a
  gap is skipped like any row they never had, and `rooms.seq_floor` is raised
  as retention raises it, so a deleted newest row's number is never given out
  again.

What each platform reports:

| Platform | Post deleted | Post edited | Channel deleted | Channel archived |
|---|---|---|---|---|
| Slack | `message_deleted`; a thread root left as a `tombstone` | `message_changed` whose words changed | `channel_deleted`, `group_deleted` | `channel_archive`, `group_archive` |
| Mattermost | `post_deleted` | `post_edited` | `channel_deleted`, when the channel is gone | `channel_deleted`, when the channel is still there |
| Discord | a message deleted, one or in bulk | a message edit whose words changed | a channel deleted; a thread deleted, for a room bound to it | none (a thread archiving itself is not followed) |
| Microsoft Teams | Graph `deleted`, or `updated` with `deletedDateTime`; Bot Framework `messageDelete` | Graph `updated` with `lastEditedDateTime`; Bot Framework `messageUpdate` (`editMessage`) | Bot Framework `conversationUpdate` `channelDeleted` | none |
| Telegram | never reported to a bot | `edited_message`, `edited_channel_post` | never reported to a bot | none |
| Signal | a delete for everyone (`remoteDelete`), or a group admin's delete | an edit (`editMessage`) | never reported | the account no longer in the group (removed, or it left) |

Not followed:

- **A deletion the bridge never hears of.** Telegram reports none. A Slack
  file deleted on its own is reported only by a file id, which Switch does not
  keep. Platforms do not replay what happened while a bridge was down.
- **A deleted Discord thread's posts.** A Discord thread is a thread of its
  parent channel's room, and Discord sends no deletion for each of its posts,
  so they stay in the room.
- **Microsoft Teams chats** are followed only through Bot Framework, for
  chats the bot is in; Graph subscribes to channels alone. An archived or
  deleted team is not followed.
- **What a reader already has.** Switch Console keeps showing a deleted or
  edited message until it reads the room again; nothing tells it to yet. An
  agent keeps what it received in its own transcript, on a machine Switch
  does not control.
- **Session activity lines** may quote the message. They are pruned after 7
  days.

### What the Signal daemon keeps

Signal has no bot API, so a Signal connection runs through signal-cli, which
holds the account as a linked device of the team's phone
(`docs/messaging-platforms/signal.md`). For the official Signal app that
daemon is the server's own, one for every workspace on the server. A
connection on a workspace's own daemon keeps its data there, which Switch
never deletes.

On the daemon's volume (`/var/lib/signal-cli`), for each linked account:

- **Its keys**: the account's root key, identity keys and sessions, in plain
  files. That is why the volume needs an encrypted storage class and is never
  backed up: a backup would be a second copy of every key.
- **signal-cli's database**: the contacts and groups synced from the phone;
  a record of everyone who has written to the account or shares a group with
  it, strangers included (their ACI, their number where Signal gives it, their
  profile name, profile key and identity key); and message metadata, such as
  a short log of what the account sent (Switch's own replies, which rooms hold
  anyway) and a cache of messages it could not process yet.
- **Downloaded attachments**, in one folder shared by every account. signal-cli
  never deletes them, so the image deletes each an hour after download.

The image keeps message bodies out of its logs: signal-cli runs with
`--no-receive-stdout`, and its token proxy keeps no access log, since a
request's address can name an account. signal-cli also runs with
`--scrub-log`, so the phone numbers, ACIs and group ids it does log (the
team phone's own number when it links, say) show only their last two digits
or characters, and the proxy's error lines leave out the account a request
named.

What is deleted, for the official app:

- **Disconnecting** deletes the account from the daemon: its keys, sessions
  and database (`deleteLocalAccountData` with `ignoreRegistered`, without which
  signal-cli shuts the account down and leaves its files). The phone keeps
  listing Switch as a linked device until someone removes it there. If
  signal-cli doesn't hold the account loaded and can't load it to delete it,
  nothing is deleted: the install still ends, the admin is told, switch-core
  logs a warning naming the ACI, and the sweep keeps asking signal-cli to
  delete the account until it does: about once an hour while the daemon
  leaves it out, and when the daemon lists it.
- **Deleting a workspace** and **purging an organization** delete its
  account the same way, as part of ending its messaging installs. An account
  one of its links left on the daemon with no install is the sweep's, below:
  deleting the workspace doesn't hide it from the sweep.
- **With the official app turned off** (`SIGNAL_DAEMON_URL` unset), all three
  still end the install and remove its connection, but nothing reaches the
  daemon, so the account stays on it. The admin who disconnects is told so,
  a purge lists it among its warnings, and switch-core logs a warning; the
  operator deletes the account on the daemon.
- **Erasing a person** forgets them (`removeContact --forget`) on that
  workspace's account only, whether or not the connection is running where
  the erasure runs. If that fails, the erasure request says so. Only people
  Switch knows can be erased: someone who wrote to the account directly is
  known, but a group member who never wrote stays in signal-cli's record
  until the account is deleted. A connection left behind after its install
  ended touches nothing on the account. Either no install holds the account,
  and the disconnect deleted it, or the same phone was linked again and
  another connection's install holds it, so what is on it is that
  connection's. When the disconnect could not delete the account (the daemon
  couldn't open its files), the person is still on it until it is deleted,
  and the erasure request says so. A connection made by an earlier release forgets nothing
  either: it ran on someone's own phone, which Switch no longer reaches.
- **The sweep** deletes accounts that a link started and nothing finished: the
  phone scanned the code, but no connection was made, or the phone never
  confirmed it within a day. It reads every workspace explicitly, since a
  plain read would see none of them and take every account for unclaimed; it
  deletes only a few in a pass, the longest due first, and leaves the rest to
  the next pass; and it never touches an account Switch didn't create. Which
  accounts Switch's links made is recorded apart from the links and their
  workspaces, so an account a link left behind is still deleted, after an
  hour's grace, when its workspace has been deleted. The sweep waits for a link in progress to
  finish, and no new link starts meanwhile, so links can't hold it off.

Switch's own database holds, in the bridge's `adapter_state`, a
connection's stream position, its confirmation code, and which chats it has
told that their disappearing messages don't disappear from Switch. Those
chats are kept as hashes keyed by the connection, never as chat ids, since a
direct chat's id is the person's ACI; a hash gives back no id. The
`adapter_state` goes with the connection. Each link is kept in
`messaging_link_flows`: who started it, how it ended and the account it
linked. The address a link's code shows and a workspace daemon's secret are
never stored there. Link flows are deleted with their workspace. For the whole
server, `messaging_daemon_accounts` lists the accounts on the server's daemon
by ACI, never by number, with when each showed up and whether a link of
Switch's made it. A row is deleted once the daemon has left the account out
for three days, since a daemon leaves out an account that failed its check
as it started: once it is back, the row tells it from one that just showed
up, and lets the sweep delete it if a link of Switch's made it. The row of
an account Switch asked signal-cli to delete that it couldn't is kept,
however long the daemon leaves the account out, until the sweep has deleted
it.

### Leftover operational records

After a 30-day grace period, every pass also deletes:

- approval requests that are settled: closed, or answered or expired and
  already delivered. An answer still owed to an agent is kept, however old.
  Their platform posts are deleted with them.
- invitations that expired or were revoked
- messaging install links that expired. Once expired, a replayed link is
  refused whether or not the row exists.
- agent-controller operations that finished (succeeded, failed, cancelled or
  expired), and any still open that are older than the grace period: an open
  operation expires an hour after it is created.

With no grace period, it also deletes the controller enrollment codes a person
issued that expired unused, with the credential each code was. A code given to
a Switch Cloud machine is replaced by that machine's own flow and is left.

Once a pass has been through every workspace, it also deletes the records of
people's sessions at WorkOS AuthKit (`identity_sessions`) that ended, or were
last signed in on, more than 44 days ago: the 14 days a sign-in can last, then
the same 30-day grace. A sign-in that joins a session already recorded (the
same browser signing in again while its AuthKit session lives) counts as
the latest, so a row is never pruned under a cookie that can still stand on
it. They hold an account id, its WorkOS user id and WorkOS's session id,
nothing else.

### What is deliberately not touched

- **A live workspace's audit log** (`audit_events`). It is append-only by
  design, and the runtime database role cannot delete from it. Only a deleted
  workspace's history is purged, two years after the deletion. See below.
- **Support request records** (`support_requests`). One row per message sent
  from the dashboard's Contact support dialog (Switch Cloud): who, which
  workspace, when, never what they wrote. Only the last day's rows are read,
  for the rate limits, and the limits keep the table small, so nothing prunes
  it. Rows go with their workspace or their sender.
- **Usage records** (`tenant_usage`). They are billing and quota data, hold no
  message content, and are aggregated per hour.
- **Copies on chat platforms.** A message bridged to Slack, Mattermost, Discord,
  Teams or Telegram is also stored by that platform under the customer's own
  retention settings. Switch does not delete it there, and the Workspace page
  says so.

## Design note: GDPR

The relevant obligations are storage limitation (Art. 5(1)(e)), erasure
(Art. 17), access and portability (Art. 15 and 20), and accountability. The
retention window covers storage limitation for message content. The rest is
below, in the order it is likely to be needed.

### Where personal data lives

| Data | Where | Personal data |
|---|---|---|
| Message content and attachments | `messages`, `message_attachments`, `media_blobs` | Anything people write. Sender ids. |
| Switch accounts | `users`, `oidc_identities`, `identity_sessions`, `tenant_members` | Name, email, IdP subject, IdP session id |
| Chat-platform identities | `external_users`, `external_user_claims` | Platform user id and username |
| Signal accounts (official app) | the Signal daemon's volume, outside the database; `messaging_daemon_accounts` | The account's keys, the contacts and groups synced from its phone, the numbers, profile names and keys of everyone who wrote to the account or shares a group with it (kept until the account is disconnected; erasure reaches only people Switch knows), message metadata, attachments for an hour. Its ACI, while the account is on the daemon and for three days after |
| Invitations | `invitations` | Invitee email |
| Support requests | `support_requests` | Sender user id and when they wrote. The message itself is only e-mailed. |
| Audit log | `audit_events` | Actor user id, target ids, details |
| Session activity | `session_activity_items`, `approval_requests` | Who answered what. Prompt and tool text. Already pruned after 7 days (activity) or 30 days once settled (approvals). |
| Logs and backups | outside the database | Whatever the deployment's log and backup policy keeps |

### Erase a person (built)

A workspace admin can erase one person from the People list on the Workspace
page, for example to answer an Art. 17 request. Because it cannot be undone,
it takes the caller's own admin membership, as deleting the workspace does:
the deployment operator's bypass and an organization admin acting as one are
refused.

**Who a person is.** Everyone in a room is a chat-platform identity: an
`external_users` row on one bridge, standing behind a `clients` row that is
the room participant. Most have no Switch account. One person seen on two
platforms is two identities. When a member has claimed the chosen identity,
the dialog also offers the other identities that member claims, unticked:
claims are self-asserted and several members may claim one account, so a
shared claimant is a hint, not proof of a shared person.

**The flow.**

1. The admin picks the person and confirms by typing their name. The typed
   name is not stored.
2. `POST /tenants/{id}/erasures` queues a `person_erasures` row naming the
   identities, and records `person_erasure.requested` (who asked, the internal
   identity ids). It refuses an identity outside the workspace (404) or one
   already being erased (409).
3. A background loop (`retention/erasure.py`, every 5 s) claims a request,
   marking it running in the same statement and skipping one another process
   holds, and works it. For each identity it:
   - deletes every message it sent, in every room including archived ones, in
     batches with their attachments, bridge post mappings and the copies stored
     as events for agents (`agent_events`), keeping each room's `seq_floor` and adding to the request's
     counts in the same transaction;
   - stops the client that stood in for the person;
   - in one transaction: drops their name and the words they typed from
     approval answers (`answered_by` becomes `erased`; the options they picked
     stay, as the agent's record of what it was told), replaces their name on
     the cards they answered on their chat app with `erased` (the bridge keeps
     it on the card's own post mapping, `bridge_message_map.card_answer`,
     which belongs to the agent's message, with their transport id beside it,
     which goes too; the button they pressed stays. An answer recorded before
     the id was is matched by their username, so one the platform showed under
     another display name keeps it),
     takes their name out of
     the names of direct rooms they were in, deletes the identity row (claims
     go by cascade), its room memberships and its client, and only then
     deletes anything they sent meanwhile. Deleting the client waits for any
     send naming it to commit, and afterwards no send can name it, so nothing
     they send outlives the transaction;
   - tells the bridge to forget the identity, and has what its platform side
     keeps about them (a Signal account's contact) forgotten there, even where
     the bridge isn't running in this process. What is to forget there is
     written on the request in the transaction above
     (`pending_platform_forgets`, which names them by platform id) and taken
     off once done, so a request cut off in between redoes it when it is
     resumed; finishing the request empties it. Only the copy of the bridge
     in the erasure's process forgets them in memory. A copy in another
     process, such as the one holding the bridge, still has their deleted
     client until it next meets them. When they write, it finds the client
     gone and provisions a new one, as a copy that starts later does from
     the outset. A member listing that passes over them as already known
     only drops the deleted client, and makes no one nameless in its place;
   - deletes the stored files that only their messages carried, with the same
     staged-upload guard as the hourly sweep but no grace period, because
     these files are known to have been attached.
4. The page polls `GET /tenants/{id}/erasures` for progress, and re-reads the
   people list once the last request finishes. Once everything in Switch is
   erased, the request records `person_erasure.completed` with its counts and
   `left_on_platform`: how many identities their platform could not forget,
   which also fails the request (below).
5. A failure before an identity's rows are deleted marks the request `failed`
   with the error. It is not retried, and since the identity is still there
   the admin can queue it again. A failure after also marks it `failed`,
   though the identity is gone and queueing again could not help: when the
   files could not be deleted, the hourly sweep takes them a day later; when
   the platform side could not forget them, the error names the connection
   (never the person) that still has what it kept about them, and nothing
   redoes it. A request whose process died is resumed by the next pass once
   its progress is ten minutes old, and first redoes any platform forget the
   process was cut off before; one that fails again fails the request the
   same way.

**The client row goes, it is not renamed.** Its transport id is built from the
person's username, so keeping it would keep the name. With every message they
sent deleted, nothing would show a placeholder anyway.

**What stays, and why.**

- **Quotes and mentions in other people's messages.** Erasing them would
  rewrite other people's records. The usual reading of Art. 17 does not
  require it. This includes mentions as data: another message's `m.mentions`
  holds the person's transport id, which embeds their username.
- **Their Switch account and membership.** Removing a member is its own
  action, and deleting an account is deployment-level because one account may
  belong to several workspaces.
- **Copies on chat platforms.** The platform's copy is the customer's to
  erase in that platform. The dialog says so.
- **Agents' copies.** An agent may hold the person's messages, or their
  transport id, in its own transcript or memory, on a machine Switch does not
  control.
- **Session activity lines** may quote what the person wrote. They are pruned
  after 7 days.
- **The bridge's in-memory mention map** keeps the platform's
  username-to-id pair until the bridge restarts. The person is still on that
  platform, so the pair is the platform's data, not Switch's record of them.
- **Channel room names.** Only direct rooms are named after a person. A
  channel's name is the platform's.
- **Usage counters** (`tenant_usage`) keep the id of the client that stood in
  for them, which their posts were counted under. The client is deleted, so the
  id names nothing, and the counts stay right.

**Members who wrote from Switch Console.** A member chatting from Switch
Console writes through a member client (`type = 'member'`) of their own,
whose transport id is `@switch-member-{user id}:{server}`: it embeds the
account's id, never a name or email. The People list shows these clients
under "Switch Console", and an erasure request names them by client id
(`member_client_ids`). Erasing one deletes the messages it sent, their files,
bridge post mappings and agent event copies, and scrubs its approval answers,
exactly as for an identity. The client, its memberships and the Switch
account stay: the member is still a member and can go on writing, and
removing them is its own action. Once their account is deleted, the client
is kept under "Former member" (see below) and can still be erased.

**People from a disconnected chat app.** Disconnecting an app deletes its
identity and client rows but keeps their messages in the detached rooms. These
former participants are found by their messages instead: every sender whose id
has the shape a bridge gives a person (`@switch-{platform}-{bridge id}-…`) and
for whom no client row is left. The People list shows them under "Disconnected
app", named by the display names their messages carry, and an erasure request
names them by that sender id (`former_sender_ids`). Erasing one deletes their
messages, files, bridge post mappings and agent event copies, scrubs their approval
answers, and replaces their names in their direct rooms. Their memberships went
with their client, and disconnecting the app detached its rooms, clearing their
bridge and channel type, so a room says what it was only through
`detached_from` in its metadata, which detaching writes: the bridge it was on
and its channel type there. Their direct rooms are those detached from the
bridge named in their sender id that were direct, whether or not they wrote in
them. A room detached before `detached_from` was written is found only among
the rooms their messages were deleted from. Their card answers went with the
bridge's post mappings. There is no identity left to delete and no bridge to
tell. Listing them scans
the tenant's messages, which is fine for an admin-only page opened rarely; an
index on the sender's shape would be the fix if it is not.

### Deleting a Switch account (built)

Deleting an account (`accounts/deletion.py`), by its holder or by the server's
administrator, keeps the messages it sent, so other people's conversations
stay whole, but takes the person's name off them. The account's name goes
from every place a copy of it was stored, replaced by "Former member":

- `messages.sender_name`, and the `sender_name` (or, for a command, the
  `user_name`) inside each message's content, for every row the account's
  member client sent, in every workspace it held rows in. This runs in
  batches of 1000 rows, each in its own transaction, before the transaction
  that removes the membership, which renames whatever was sent meanwhile;
- the copies stored as events for agents (`agent_events`): the sender's name
  on a message, the user's on a command, the member's on a join;
- the member client's `display_name`, and its link to the account, which is
  cleared. The client and its transport id stay, since the id embeds only the
  account's id;
- the account's name in the descriptions of the Switch Console chats the
  client is in ("Switch Console chat with …").

Invitations addressed to the account's email are deleted in every workspace,
whether still open, accepted, expired or revoked, matching the address without
regard to case. Audit rows are not changed: they hold the account's id, not
its name, and are kept for accountability (see "The audit log").

Not renamed: what other people wrote (quotes, mentions), names in session
activity lines, which are pruned after 7 days, a chat or room name someone
chose, copies on chat platforms, and the name a running process still holds
in memory for the client until it next loads it. Erasing the messages
altogether is the workspace admin's erase action above.

### Exporting an organization on request (built)

When a customer asks for their data back, before or instead of a purge, the
operator runs `switch-purge-organization ORGANIZATION --export PATH --request
REFERENCE` where switch-core runs, with its configuration
(`accounts/organization_export.py`). It writes one zip archive to `PATH` and
changes nothing else, except one entry in the server's audit log
(`organization.exported`) with the request reference, the archive's SHA-256,
the workspaces and the counts. It refuses a `PATH` that exists, an
organization already purged, and, as the purge does, an organization holding
the server's default workspace: every new account starts there, so its export
would hold other organizations' people. On a self-hosted server with one
organization, `--include-default-workspace` (valid only with `--export`)
exports it anyway. Exit codes: `0` written, `1` refused or failed
(nothing is left at `PATH`), `2` the options don't go together. Like the purge,
it refuses a database connection row-level security does not bind.

- **Scope.** The organization is found as the purge finds it, and its
  workspaces through the same lookup. Every table is either exported or left
  out with a reason (`EXPORTED`, `EXCLUDED_TABLES`), and a test fails if a
  table the purge deletes from, or any table scoped to a workspace or an
  organization, or any global table, is in neither. Exported: every row of
  each workspace (rooms and their configuration, messages with their threads
  and edits as stored, agents and their definitions, tasks, documents,
  references, templates, connectors and messaging integrations, the
  workspace's audit log, usage counters and the rest), the organization's
  own rows and its
  audit log, and the `users` and `oidc_identities` rows of the people who
  are members of the organization or of one of its workspaces.
- **Credentials are left out**, column by column (`EXCLUDED_COLUMNS`):
  encrypted secrets, API key, invitation and link-code hashes, service and
  bot tokens, sealed provider logins, password hashes, a messaging app's
  encrypted connection settings and an organization's Switch Trust and
  connector app keys. Sign-in flows and messaging installs in progress are
  left out whole, as are the global tables that hold the server's own
  settings, credentials and bookkeeping, and the server's audit log. A test
  fails if an exported column is encrypted or named like a credential and is
  neither left out nor named as no secret.
- **Internal plumbing is left out**, table by table, each with its reason in
  the manifest: delivery cursors, each agent's delivery queue
  (`agent_events` and its heads, drops, positions and read marks, a copy of
  messages already in `messages`), live agent connections and session
  placements, queued session and device commands, agents' busy state, room
  role leases, the router's pending queues, platform event receipts, the
  map from messages to platform posts, the status reactions and approval
  cards posted on platforms, people's read marks, chat-request retry
  records, device enrolment codes and data-migration bookkeeping. What
  people wrote, configured and decided stays in.
- **One snapshot.** Everything is read on one connection, in one `REPEATABLE
  READ READ ONLY` transaction, binding each workspace (or the organization
  alone) with `set_config` for the reads in it, so the policies still apply.
  The workspaces are looked up just before and just after the snapshot is
  taken, and the export refuses if a workspace came or went in between.
  Tables are streamed to the archive, never loaded whole.
- **The archive.** `manifest.json` (format version, organization, workspaces,
  `generated_at`, the schema's Alembic revision, the request reference, each
  table's file, row count and columns, every table and column left out with
  its reason, and what Switch does not hold), `tables/<table>.jsonl` (one JSON
  object per row, tables in foreign-key order) and
  `attachments/<workspace>/<blob id>/<file name>`. Attachments are stored in
  Postgres (`media_blobs`), so their bytes come from the same snapshot; each
  `media_blobs` row names its file, and `message_attachments` rows refer to
  them by `uri`.
- **Not included**, and said so in the manifest: what Switch Trust holds
  under each room id (Switch has no way to read it back; ask the policy's
  operator, by the room ids in `rooms.jsonl`); WorkOS's sign-in and directory
  records (export them from WorkOS, by the ids in `organizations.jsonl` and
  `oidc_identities.jsonl`); files on hosted machine disks; copies on
  messaging platforms; files on people's own devices; backups and logs.

A workspace admin's export of everything held about one person in a
workspace (account fields, platform identities and the messages they sent)
is not built. It would need the same identity resolution as erasure
(`ErasureStore.people_with_ids`).

### Deleting a workspace (built separately)

A workspace admin can delete a workspace once it has been emptied
(`accounts/workspace_deletion.py`): its own setup goes with it in one
transaction, including its retention policy and erasure requests, and the
deletion is recorded in the server's audit log. The workspace's own audit
history stays for two years, then goes (below).

### Purging an organization on request (built)

When a customer asks for everything to be deleted, the operator can first
export it (above), and then runs
`switch-purge-organization ORGANIZATION` where switch-core runs, with its
configuration (`accounts/organization_purge.py`). Without `--execute` it only
reports what would go and what stays; with `--execute --request REFERENCE` it
purges, and the reference to the request goes in the server's audit log.
Nothing waits for the customer to empty anything first.

1. **Outside Switch first.** Every service sign-in is removed and revoked at
   its vendor with the tokens issued on it, and each cloud machine of an
   account the purge deletes is set to be deleted with its disk's retention
   ended (`retain_until` set to now), so the hosted controller deletes the
   data volume at once rather than after `HOSTED_DISK_RETENTION_DAYS`. A
   machine its owner had already deleted keeps a later date at the
   controller, which never brings a deleted machine's date forward on its
   own; the purge sends `expedite_deletion` with it, the one request it
   honours to take an earlier date. While
   a machine is still being torn down or a token is still live at its
   vendor, the purge says so, deletes nothing and exits 3; the same command,
   run again, carries on. The controller reports a machine `deleted` only
   once its instance is terminated and its data volume is gone (or was never
   created), so a purge that goes on past this step has left no disk behind.
2. **A record of the run**, in the server's audit log
   (`organization.purge_started`), naming the accounts it is to delete, the
   WorkOS users of the people involved, and every room id of every workspace,
   so a resumed run can still clean up outside after the rows are gone.
3. **Switch Trust**, which keeps the messages it checked under the room
   they were sent in (`x-agent-session-id`). When the organization connected
   a Switch Trust policy, each room of each workspace is sent for deletion
   with that policy's endpoint and key, the credentials its checks used.
   Those settings are deleted with the organization's rows, so this happens
   before any row goes: if any deletion fails, the purge stops here with
   nothing in Switch deleted and exits 1, and the same command, run again,
   retries it. A run resumed after an earlier one deleted the organization has
   no settings left: the rooms an earlier run recorded deleting there
   (`organization.purge_trust`) are done, and for any other the tool can no
   longer delete anything there, so it lists those room ids for a person to
   have deleted and exits 4. The deletion call,
   `DELETE {endpoint}/guardrails/sessions/{room id}` with 404 meaning
   nothing is held, is provisional: Switch Trust has not published a
   deletion API yet, and `HttpTrustClient.delete_session` is the one place
   to change when it does. Rooms deleted before the purge are not sent, as
   their ids are gone. An organization with no policy sent nothing there,
   and the outcome says so.
4. **Every workspace**, in its own transaction, with everything in it. Just
   before, its live messaging installs are ended as disconnecting them does
   (Slack's bot token revoked, a Teams organization withdrawn from, a Telegram
   chat left). After, the processes running its agents, clients, bridges and
   machines are told: agents' connections close and their cached keys go at
   once, as when an agent is deleted.
5. **The organization's own rows**, except its audit log, which outlives it
   as a workspace's does. The server's audit log records the purge.
6. **Every account that belonged to nothing else**: no membership of another
   workspace or organization and no rows left in one. Others keep their
   account and lose only what was here; the server's administrator account is
   always kept. Each deletion, or failure, is recorded on its own.
7. **WorkOS**, only when `--delete-workos` is passed and the server has
   `WORKOS_API_KEY` (`accounts/workos_offboarding.py`). Because the WorkOS
   environment may be shared with Switch Trust (where one WorkOS organization
   serves both products), the purge leaves WorkOS untouched by default, lists
   the organization, users and memberships remaining there, records
   `skipped_by_operator: true` in `organization.purge_workos`, and exits 4.
   Pass `--delete-workos` only after confirming no Switch Trust tenant depends
   on the WorkOS organization. With `--delete-workos`, only what Switch alone
   had there goes: each person's membership of the organization's WorkOS
   organization is removed, in any status; a WorkOS user is deleted only when
   no account here signs in as it any more and, those memberships gone, it is
   a member of no organization in the environment (anyone still in another
   organization is kept, and the outcome says so); and the WorkOS organization
   is deleted only when nobody is left in it in any status and it has no SSO
   connection or directory. Without `WORKOS_API_KEY` nothing at WorkOS changes:
   the command lists what remains there and exits 4.
Steps 3 and 7 run on every run, the resumed ones included, and each
records what it did (`organization.purge_trust`, `organization.purge_workos`).
Every deletion there treats 404 as done, so a failure is retried by running
the command again.

The command ends with a receipt: the accounts deleted, the service sign-ins
revoked, the messaging installs ended, the cloud machines deleted, what was
done at WorkOS and Switch Trust, and that backups still hold the
organization for up to 37 days (below). Exit codes: `0` done, `1` refused or
something failed (run again), `3` waiting outside Switch (run again later),
`4` done but WorkOS or Switch Trust left for a person to clean up.

A run that stops part-way is finished by running the command again. The
record of each started run brings back the accounts found through workspaces
already deleted, and finds the organization by its id, slug or WorkOS id once
its own rows are gone, for the accounts still to delete.

A cloud machine whose owner keeps their account is not torn down: it loses
the organization's workspaces and is prepared again without them.

The workspaces' audit history stays for two years, as for any deleted
workspace. Copies on chat platforms stay, as always.

The server's default workspace refuses the purge. The command refuses a
database connection that row-level security does not bind, since the service
broker finds a workspace's sign-ins through it.

### The audit log

Audit entries keep the acting account's id, including after the account is
deleted. The legal basis is accountability (Art. 5(2)): the log is how the
operator and the customer show who did what. Entries hold ids and small
details, not message content, so keeping them longer than messages is
proportionate.

A workspace's audit log is kept for as long as the workspace exists. Once the
workspace is deleted, its history is kept for `AUDIT_HISTORY_HORIZON`, two
years, and then deleted by the hourly retention pass
(`retention/audit_history.py`). The horizon is a constant, not a workspace
setting, because the log protects the operator as well as the customer.

- **When the workspace was deleted** comes from the server's audit log, which
  outlives every workspace: the `workspace.deleted` row deleting it wrote. A
  workspace whose `tenants` row exists is never purged, whatever that log says.
- **Purged:** the workspace's `audit_events`, every row carrying its tenant id.
- **Kept:** the server's `workspace.deleted` row, which proves when the
  workspace went and so why its history did; and the organization's audit log
  (`organization_audit_events`), which is the organization's history rather
  than the workspace's and outlives the organization: nothing purges it.

The runtime role has `UPDATE` and `DELETE` revoked on the audit tables, so a
compromised process cannot erase its tracks, and the serving process is not
given the schema owner's password. The purge is therefore a database function,
`purge_deleted_workspace_audit_history()` (`db/audit_history_ddl.py`), which
the retention pass calls on its ordinary runtime connection:

- It is `SECURITY DEFINER` and owned by the schema owner, so it deletes as the
  owner of `audit_events`. Row-level security does not apply to the table's
  owner (nothing sets `force row level security`), so it reaches every
  tenant's rows with none bound.
- It takes no arguments. The horizon is written into its body and the time is
  the database's `now()`, so a caller cannot widen what it deletes: holding
  `EXECUTE` on it allows only what the retention pass would do anyway, and the
  runtime role still cannot delete an audit row any other way.
- Its `search_path` is pinned (`pg_catalog, public, pg_temp`), `EXECUTE` is
  revoked from `PUBLIC`, and the runtime role is granted it with the other
  functions in the schema when the grants are re-issued.

Because the horizon is part of the function, changing
`AUDIT_HISTORY_HORIZON` needs a migration that replaces the function. Startup
refuses to serve if the function is missing, is not `SECURITY DEFINER`, or the
runtime role may not execute it.

### Backups and logs

Deleted rows remain in database backups until those backups expire. On the
hosted service the nightly dumps and point-in-time restore keep them for up
to 37 days, so a purged organization is gone from every copy 37 days after
the purge; restoring a backup within that time brings it back, and the purge
is then run again. A deployment's backup retention should be documented
alongside its message retention, and restoring a backup should be followed by a retention pass, which
happens on its own within the hour. Application logs do not include message
bodies by default. Any change that starts logging them should be treated as
personal-data processing.

### Not covered yet

- `bridge_message_map` rows orphaned by deleting a whole room. Retention
  removes the rows for the messages it deletes, but not these.
- Expired controller enrolment codes. Each is tied to an `api_keys` row that
  needs to go with it.
- `tasks`.
