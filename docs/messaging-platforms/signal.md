# Signal

Connect a Signal account to Switch, so people who have linked their Signal
account to Switch can write to it to reach their switch-buddy, and teammates
can add it to Signal groups that become rooms.

Signal has no bot API. The only way in is a program that acts like a Signal
app, the way Signal Desktop does: it holds the account's keys and stays
connected to Signal as a **linked device** of the phone that owns the account.
That program is [signal-cli](https://github.com/AsamK/signal-cli), an
unofficial client. It runs as a daemon, and Switch talks to it over HTTP: one
event stream per account for what arrives, and JSON-RPC calls to send. Switch
dials out to the daemon, so Signal needs no webhook and no public address for
Switch.

A workspace connects Signal in one of two ways, like the other messaging apps:

- **The official Switch app.** The server runs the daemon, and a workspace
  admin links the team's phone by scanning a QR code. Nothing to install.
- **Your own daemon.** The workspace runs signal-cli itself, and gives Switch
  its address and secret.

## What you need

- **A Switch server that offers Signal.** Signal has its own feature flag: a
  server offers it only with `signal_messaging` in `FEATURE_FLAGS_ENABLED`.
  `additional_messaging_platforms` no longer turns it on.
- **A Signal account just for Switch**, never anyone's personal Signal:
  - a spare phone number with Signal installed, on a phone the team keeps.
    signal-cli is a linked device of that phone, so the phone stays the
    account's main device; or
  - an account created on Signal Android without a phone number. People then
    reach it by its Signal username or link rather than a number.

  Why it has to be an account kept for Switch:
  - Switch receives **every message** sent to the account.
  - Switch **leaves every group** that a linked teammate didn't add it to.
  - People who write to it and aren't linked yet **get a short hello** from
    Switch (see [Who reaches Switch](#who-reaches-switch)).
  - Agents' replies come **from that account**.

  On someone's own phone, all of that would happen to their friends and their
  groups.
- **For the official app:** a server whose operator has turned it on (see
  [Operator runbook](#operator-runbook-the-official-app)). Connect a messaging
  app then lists Signal under **Connect with official Switch app**.
- **For your own daemon:** a signal-cli daemon you run (see
  [Connect your own daemon](#connect-your-own-daemon)).

Only workspace admins connect messaging apps.

## Connect with the official Switch app

1. In Switch Console or the dashboard, open **Connect a messaging app**. Under
   **Connect with official Switch app**, choose **Connect** beside Signal.
2. Switch shows a QR code and a countdown. On the phone that holds the team's
   account, open **Signal → Settings → Linked devices → Link new device** and
   scan the code before the countdown runs out. Each code works once; once it
   has expired, **Get a new code** makes another. The daemon links one phone
   at a time, for every workspace on the server, and keeps waiting on a code
   for up to two minutes after it was made, even one you closed: until then
   Switch says how long before a new code can be made. A workspace can start
   four links to the official app an hour, and one person six across all
   their workspaces. Now and then Switch tidies up the daemon, and new codes
   wait a few minutes for it. If Signal refuses the link once the phone has
   scanned the code, Switch says why: for example, that the phone already has
   as many linked devices as Signal allows.
3. Once the phone has scanned it, Switch shows a six-digit code. **On that same
   phone, send the code to Note to Self** in Signal. When it arrives the
   connection is confirmed and starts relaying.

Until the code arrives, the connection is **paused**: Switch drops every
message sent to the account, and they are not delivered later. It remembers
no one who wrote and sends nothing from the account: an agent's reply or a
scheduled message in one of its rooms doesn't go out, and the room is told
once. You can
close the dialog meanwhile: the connection shows the code until it is
confirmed. If the phone doesn't confirm within a day, Switch deletes its
copy of the account, and the connection says so and stops showing the code;
disconnect Signal and connect it again to start over.

The confirmation proves the phone itself agreed: a QR code could be
forwarded to someone else, and a personal Signal linked by mistake would hand
Switch every message its owner gets.

Messages typed on the team's phone itself are never relayed: only messages
sent *to* the account reach Switch.

A Signal account that is already connected on this server can't be linked
again from another workspace. If its phone removed Switch from its linked
devices and then scans another workspace's code, Switch refuses the link and
removes what it made, and the workspace the account was connected to is asked
to link it again.

Whenever Switch removes what a link made after the phone scanned the code
(a refused link, or one cancelled or expired as the phone finished), the
phone still lists the new **Switch** device, and the link, if it is still on
screen, says to remove it under **Linked devices** on the phone.

## Connect your own daemon

On a server with the official app, choose **Use your own app instead** in
Connect a messaging app, then Signal. On a server without it, choose Signal
straight away. Either way the guided form opens.

### Run the daemon

Use either:

- **Switch's image, `switch-signal-cli`.** It runs signal-cli (0.14.11,
  unmodified) on `127.0.0.1` inside the container, behind a token proxy on
  port 8080 that refuses every request without `Authorization: Bearer
  <token>`. It is released with Switch, under the same version as the server,
  and its source is `deploy/shared_resources/signal-cli/` in this repository.

  ```bash
  export SIGNAL_CLI_TOKEN="$(openssl rand -hex 32)"   # keep it: it is the daemon secret
  docker run -d --name switch-signal --platform linux/amd64 \
    --restart unless-stopped \
    -e SIGNAL_CLI_TOKEN \
    --read-only --tmpfs /tmp:exec \
    -v switch-signal-data:/var/lib/signal-cli \
    -p 127.0.0.1:8080:8080 \
    ghcr.io/sandbox-quantum/switch-signal-cli:<your Switch version>
  ```

  The token must be 32 or more letters, digits and `. _ ~ + / -`. `/tmp` must
  allow executables (see [the runbook](#operator-runbook-the-official-app)).
  The volume holds the account's keys. The container exits when signal-cli
  or its proxy stops (running out of memory included), so that `--restart
  unless-stopped` starts it again rather than leaving it down.
- **Your own signal-cli**, version **0.14.11 or later**, running its HTTP
  daemon in **multi-account mode**: `signal-cli daemon --http …`, without
  `-a`. A daemon started for one account has no account list and can't link
  a phone, and Switch refuses it. signal-cli's HTTP interface has no login of
  its own and answers only requests addressed to `localhost`, so put a proxy
  in front of it that:
  - requires `Authorization: Bearer <secret>`;
  - sets the `Host` header to `localhost`;
  - passes the event stream on without buffering it;
  - doesn't time out a long request: linking a phone holds one open for up
    to two minutes, and a message with a large file waits until signal-cli
    has uploaded it;
  - doesn't compress what it sends back. Switch can't read a compressed
    answer, and doesn't send again a message whose answer it couldn't read,
    since signal-cli may have sent it.

  Switch's image runs signal-cli with these options, which we recommend:
  `--scrub-log --trust-new-identities always` (before `daemon`), then `daemon
  --receive-mode on-connection --no-receive-stdout --sse-keepalive-interval 5
  --ignore-avatars --ignore-stickers --ignore-stories`.
  `--no-receive-stdout` matters most: without it signal-cli writes every
  message it receives, body and sender's number included, to its log.
  `--scrub-log` masks the phone numbers and ids it still logs.
  signal-cli also never deletes downloaded attachments, so prune its
  `attachments` folder. Switch takes an event stream that sends nothing for
  45 seconds, keepalives included, for a dead connection and opens it again,
  so if you set `--sse-keepalive-interval` yourself, keep it well under 45
  seconds (signal-cli's default is 15).

**Where Switch can reach it.** A daemon on a public address must use https and
have a secret, since a signal-cli anyone can reach with no secret is an open
Signal account. Put TLS in front of the proxy, which speaks plain HTTP. A
daemon with no secret is accepted only on a private host the server's operator
allows (`OUTBOUND_ALLOWED_PRIVATE_HOSTS`, `switchCore.outbound.allowedPrivateHosts`
in the Helm chart). That list is for the whole server, so on a server with
more than one workspace, every workspace's admins can reach a daemon with no
secret there: they can see its accounts and link phones to it. Switch refuses
a daemon another connection already uses, but it knows a daemon only by the
address entered, so the same daemon under another name or IP address isn't
caught. We strongly recommend a secret wherever the daemon runs. The server's
own Signal daemon is refused here: connect with the official app instead.

### Connect it

1. **Point Switch at your daemon.** Enter its address (for example
   `https://signal.example.com`, without `/api/v1/…`) and its secret, then
   **Check**. Switch says what is wrong if the daemon can't be reached or
   doesn't answer within 20 seconds, refuses the secret, answers only
   `localhost`, is older than 0.14.11, or was started for one account. A
   daemon another connection already uses, in your workspace or another, is
   refused before Switch asks it anything.
2. **Which account?** Pick one of the accounts the daemon already has, or
   **Link a new phone**: **Show the code** shows the same QR code as the
   official app, run against your daemon. Scan it under **Signal → Settings →
   Linked devices → Link new device**. A phone that was already scanning
   when you cancel the code can still finish linking, and Switch removes
   nothing from your daemon, so the guide says to **Check** again to see the
   account and to remove it from the daemon if you don't want it.
3. **Connect.** The connection then waits for the phone's confirmation, as
   the official app does: it shows a code to send to Note to Self from that
   phone, and neither relays nor sends anything until it arrives. An
   account registered on the daemon itself, with no phone and no other
   device linked, has nothing to send the code from, so it is confirmed as
   soon as it connects.

The address, secret and account can be changed later, and are checked again
when you do. A new account is confirmed from its own phone, as at first, and
the connection neither relays nor sends anything until it is. If your daemon
refuses the secret, answers only `localhost`, can't be reached for about a
minute, or sends nothing on its event stream for a few minutes (as behind a
proxy that buffers it), the connection says so, and Switch keeps trying until
it gets through. If your daemon loses the account (it was
unlinked from the phone, or its files are gone), the connection says so within
a few minutes and offers **Link again**: it shows a QR code run against your
daemon, with the address and secret the connection already has, and the
connection carries on once the same phone has scanned it. A different account
is refused, and left on your daemon.

Linking a phone works against your own daemon whether or not the server runs
the official app.

## How it behaves

### Who reaches Switch

- **A direct chat is the person's chat with their switch-buddy, and only
  theirs.** When someone who has linked their Signal account to Switch, and
  has a switch-buddy, writes to the team's account, the message reaches their
  buddy in a direct room they own, made on their first message. Every message
  there reaches the buddy with no mention.
- **Linking.** A person first writes to the team's account from their own
  Signal, then links it from **Settings → Messaging apps** in Switch Console.
  Switch sends their Signal a short message and a poll of numbers: voting for
  the number Console shows confirms the link, and **Not me** cancels it. Where
  the poll can't be sent, Console shows a one-time code instead, and they send
  `!link-account CODE` to the team's account in a direct chat with it. A vote
  on that poll after switch-core has restarted can't be matched any more, so
  Switch says so and asks them to start again in Console or use the code.
  `!unlink-account` lists the Switch users the account is linked to, and
  `!unlink-account NAME` removes one.
- **Strangers get a short hello, at most once a day each.** Anyone else who
  writes is told how to link their account, and gets no room and no agent. A
  connection sends at most 20 such hellos a day, and never one to anyone the
  phone has a name for (saved in its address book, or given a nickname in
  Signal): they know the phone's owner, and a bot writing back would surprise
  them. Someone the account has only chatted with, or who turned on
  disappearing messages, is greeted like anyone else. When the contacts can't
  be read, nobody is greeted. These limits are counted in switch-core's
  memory, so a restart starts them afresh. A linked person is never held to
  them.
- **Groups become rooms only through a linked teammate.** When a teammate
  whose Signal account is linked adds the team's account to a group, or
  invites it, Switch joins and the group becomes a room. They then bring an
  agent in with `!invite-agent @agent-name` in the group. Switch leaves any
  other group it finds itself in: one a stranger added it to, and, each time
  the connection starts, any group that has no room. If an add can't be
  handled when it arrives (the daemon or the database briefly out), Switch
  stays in the group and decides again at its next message. In a group that
  is a room, everyone's messages are relayed, as in any channel; people
  joining and leaving and the group's name follow it, and what changed while
  switch-core was stopped is caught up when Switch next hears from the group.
- **The buddy chat takes no room changes.** A message starting with `!` is a
  Switch command (Signal has no slash-command menu): `!reset`, `!interrupt`,
  `!compact` and `!help` act on the buddy, and commands that change the room,
  such as `!invite-agent`, `!remove-agent` and the alias commands, are refused
  with "This chat is just you and your switch-buddy, so it can't take other
  agents or room changes." In a group they work as in any room.
- **Phone numbers are never shown.** People are known by their Signal account
  id (ACI). In rooms and to agents they appear under the name they gave
  themselves in Signal, never one the team's phone saved for them, with any
  phone number in it left out, plus a short tag, so two people of one name
  never share an identity. Someone with no such name, or whose name Switch
  can't read from signal-cli at the time, appears as `signal_` and the tag
  until their name can be read. The team's own number names the connection,
  for its admins, and if that number changes the connection carries on under
  the new one, after a restart too, though its settings still show the old
  one.

### Messages

- **Agents reply under their name.** Every agent sends from the one account,
  so the agent's name is put in bold at the start of each message, after a
  coloured mark that is always the same for the same agent.
- **Formatting is converted.** Bold, italic, strikethrough and monospace
  become Signal's text styles. Headings are written as plain lines, and a
  link becomes `label (https://…)`. An agent naming a person Switch has seen
  on this connection mentions them in Signal.
- **Long replies arrive whole.** Signal's apps show a long message in full
  (signal-cli sends anything over 2,000 characters as Signal's long-text
  attachment). Only a reply over 30,000 characters is split into several
  messages.
- **Working state.** While an agent works on a message, Switch reacts to it
  with 👀, marks it read and shows Signal's typing indicator, sent again
  every 10 seconds for up to 15 minutes. The reaction is taken back when the
  agent is done. A turn with no Signal message to react to (one started by
  a schedule, or whose question hasn't reached Signal yet) shows the typing
  indicator once. There is no status message.
- **Approvals and questions are polls where they fit.** A card is posted as
  text with its numbered options. When it takes one choice of 2 to 10
  options, a Signal poll follows it, in groups and in direct chats: a vote
  answers the card. The first vote counts; a vote taken back changes nothing,
  and once the card is settled Switch posts the outcome and closes the poll.
  Typing the card's handle and the option's number (`A1 1`) works too, and is
  the only way for a question that takes several answers or has more than ten
  options.
- **Outcomes are new messages.** Switch doesn't edit or delete what it sent
  on Signal (Signal's apps cap edits at ten per message), so a card is never
  updated: a short message says what happened instead.
- **No threads.** Signal has none. An agent's reply in a thread quotes the
  thread's first message, and a person's quote-reply reaches the room in the
  thread of the message they quoted.
- **Refusals reach the room.** When Signal won't take a reply (the person's
  Signal account no longer exists, or only a group's admins may send there),
  Switch posts a notice in the room saying it didn't reach Signal and why. A
  group message that reached only some of its members gets one notice in the
  group, saying how many it missed and never who. When Switch's account is no
  longer in a group, its room is unlinked and kept as a room of Switch alone.
- **Throttles delay, they don't drop.** When Signal rate-limits the account,
  or the daemon can't be reached or its proxy says it's down (as it does
  while signal-cli starts), Switch sends the reply later. When Signal wants a
  captcha solved first, the connection says so, with what to do (see
  [Captchas](#captchas-and-rate-limits)).

### Files

Files are relayed both ways. An agent's files go in one Signal message, as
real attachments. Signal takes files of up to 100 MB: a larger one is not
sent, and the message names it instead. An incoming file larger than the
deployment's attachment limit, or one that can't be fetched, is reported in
the room rather than dropped.

### What happens to Signal's own features

| On Signal | In Switch |
|---|---|
| An edited message | The room's copy is updated. |
| A message deleted for everyone, or by a group admin | The room's copy is deleted, however late the delete arrives. |
| A view-once photo or video | Not relayed. A linked sender is told, at most once a day and in their direct chat with the account, to send it as an ordinary message. |
| Disappearing messages | Relayed, and Switch keeps its copy. A group with a room, or a linked person's direct chat, is told once that its messages don't disappear from Switch. |
| A call | Not answered. A linked caller is told, at most once a day, that agents can't take calls. |
| A sticker | Shown as "(sticker)". |
| A poll someone else made | Shown as text with its options. Votes on it are ignored. |
| Reactions, pins, stories | Not relayed. |
| A message sent more than 7 days before it arrives (a backlog after a long stop) | Not relayed. The chat is told how many arrived late, so anything still needing an answer can be sent again. |

Someone who hasn't linked their Signal account to Switch is told none of
this: each notice would be a message to a new contact, which Signal counts
against the account. They get only the hello, within its daily limit. A
notice about something they wrote in a group (a message Switch didn't take,
say) is posted in the group instead of sent to them.

## Upgrading a connection made before this release

Earlier releases connected Signal with an allow-list of numbers and an
**Agent that answers**, and suggested linking your own phone. That model is
gone: without the allow-list, such a connection would greet every personal
contact on the phone.

So a Signal connection made by an earlier release **stays paused** after the
upgrade, sends nothing, and says why. Disconnect it and connect Signal again,
on an account kept for Switch, either way above. The new connection goes
through the confirmation from the phone like any other. Then:

- **Rooms.** Disconnecting keeps the old connection's rooms in Switch, no
  longer linked to Signal. Their messages up to then are deleted 30 days
  later, as when the official app is disconnected.
- **People.** Accounts linked on the old connection go with it: each person
  links their Signal account again (above), and their next message reaches
  their switch-buddy.
- **Groups.** If you connect the same Signal account again, the groups it is
  in have no room on the new connection, so Switch leaves them once the new
  connection is confirmed. A linked teammate adds the account to a group
  again to make its room.

A server that turned Signal on with `additional_messaging_platforms` adds
`signal_messaging` to `FEATURE_FLAGS_ENABLED`; until then Signal isn't
offered.

## Disconnecting

Disconnect the connection in Switch Console or the dashboard.

- **Official app:** Switch deletes the account from the server's daemon: its
  keys, sessions and messages. If the daemon can't open the account's files
  to delete them, Switch says so when you disconnect, and Switch or the
  server's operator deletes it.
- **Your own daemon:** the account stays on your daemon, still linked to the
  phone.

Either way the phone still lists Switch as a linked device. Remove **Switch**
under **Signal → Settings → Linked devices** on the phone.

If removing an official-app connection fails after its account was deleted,
the connection left behind reads nothing and forgets no one on that account,
even once the same phone is linked again into another workspace. It stops
sending within a minute, the longest it trusts its last check of who holds
the account. It says Signal was disconnected; delete it under **Messaging
apps**.

If the server's operator has turned the official app off, its connections
are paused and say so. You can still disconnect one (**Disconnect…** in its
menu under **Messaging apps** on the dashboard, or **Disconnect app…** on
Console's **Messaging apps** card), but Switch can't reach the daemon that
held the account, so the account stays there: Switch says so when you
disconnect, and the operator deletes it on the daemon.

## Keep it running

Signal is widely reported to unlink a linked device that stays offline for
about 30 days. With Switch's image, signal-cli fetches an account's messages
only while Switch holds that account's stream, so a connection that is
stopped, or a daemon that is down, is offline as far as Signal is concerned.
Messages sent meanwhile wait on Signal's servers and arrive when it is back,
except those more than 7 days old by then (see the table above). A connection
left stopped for weeks may find the phone has unlinked it, and then has to be
linked again.

## Operator runbook: the official app

The official app is one signal-cli daemon per server, holding every
workspace's linked account. Setting the daemon's address and token on
switch-core is what offers the official Signal app to every workspace.
Signal also needs `signal_messaging` in `FEATURE_FLAGS_ENABLED`. Without it,
no workspace can connect, and switch-core logs a warning at startup; the
daemon's upkeep still runs on the accounts already on it.

### Turning it on

- **Helm:** `signal.enabled: true`. The chart runs one pod of the
  `switch-signal-cli` image, a Service on port 8080, a volume for its data
  and a NetworkPolicy that admits only switch-core, and sets
  `SIGNAL_DAEMON_URL` and `SIGNAL_DAEMON_SECRET` on switch-core. The chart's
  README (`deploy/remote/helm/switch/README.md`, "Signal and its daemon")
  covers every value.
- **A daemon run elsewhere** (the same image, run by you): leave
  `signal.enabled` off and set `switchCore.signal.daemonUrl`, and
  `switchCore.signal.daemonSecret.existingSecret` to a Secret holding its
  token. Setting these and `signal.enabled` together is refused at render
  time.
- **Without the chart:** set `SIGNAL_DAEMON_URL` (the token proxy's address)
  and `SIGNAL_DAEMON_SECRET` on switch-core. Set both or neither: one alone
  stops switch-core at startup, and a blank value counts as unset.
- **Docker Compose**, for development or a standalone server, has a `signal`
  profile:
  - **Local development** (`deploy/local/docker-compose.yml`, switch-core on
    the host):
    `docker compose -f deploy/local/docker-compose.yml --project-directory . --profile signal up -d --build signal`.
    The token proxy is published on `127.0.0.1:8240` (`SIGNAL_PORT` moves
    it), so `.env` has `SIGNAL_DAEMON_URL=http://localhost:8240`.
  - **Standalone** (`deploy/local/standalone-docker-compose.yml`): start the
    `signal` profile (`--profile signal`, or `COMPOSE_PROFILES`). It
    publishes no port; switch-core reaches it on the compose network, so
    `.env` has `SIGNAL_DAEMON_URL=http://signal:8080`.

  Both pass `SIGNAL_DAEMON_SECRET` from `.env` to the daemon as its token,
  and the daemon refuses to start without one. `docker compose down -v`
  deletes the linked accounts, and every workspace then links again.

### The token

The token proxy refuses every request without `Authorization: Bearer
<token>`, except `/healthz`, for probes, which asks signal-cli only whether
it is up and reads nothing. The token is
the daemon's whole access control: whoever holds it can read and send as
every linked account.

- 32 or more characters, only letters, digits and `. _ ~ + / -` (with `=`
  only at the end). `openssl rand -hex 32` makes one. switch-core and the
  daemon each refuse anything else.
- The chart generates it into the Secret `<release>-signal-token` on the first
  install and keeps it on upgrades. To manage it yourself, name a Secret of
  your own in `signal.token.existingSecret`. `helm template` renders a new
  token each time, so apply its output directly only with an existing Secret.
- **Rotating it:** change the Secret, then restart both the signal pod and
  the switch-core pods.

### Storage

The volume (`/var/lib/signal-cli`) holds every linked account's keys,
sessions and contacts, signal-cli's database, and downloaded attachments,
which are deleted an hour after download.

- **Encrypt it at rest.** signal-cli keeps the keys in plain files, so give
  `signal.persistence.storageClass` a class that encrypts.
- **Don't back it up.** A backup is a second copy of every account's keys, and
  a restored one is stale. The chart labels it so that Velero leaves it out.
  If the volume is lost, each workspace links its phone again.
- It is kept when the release is uninstalled. Deleting it unlinks every
  workspace.
- **One replica, always.** Two daemons on the volume would be two copies of
  the same linked device, so the pod upgrades with `Recreate`. Signal is
  unavailable for the minute it restarts; messages wait on Signal's servers
  meanwhile.

### The image

- **linux/amd64 only.** libsignal, which signal-cli bundles, ships no Linux
  arm64 library. The chart's `signal.nodeSelector` keeps it on amd64 nodes.
  On Apple silicon the compose profile runs it under Rosetta. The image uses
  signal-cli's Java build rather than its native one, which needs a CPU with
  AVX2 and doesn't start under Rosetta.
- **`/tmp` must allow executables.** libsignal and SQLite unpack their native
  libraries (about 220 MB) there at start. The chart's emptyDir does; Docker's
  `--tmpfs /tmp` is `noexec` unless you add `:exec`. On a `noexec` `/tmp` the
  container exits with status 78 and says so.
- It runs as user 10001 with a read-only root filesystem. If signal-cli or the
  proxy stops, the container exits, so a running container is both.
  Kubernetes starts it again, and so does compose (`restart:
  unless-stopped`).
- Memory: the chart requests 384Mi and limits it to 1Gi; signal-cli's heap is
  held to half the limit. Running out of heap ends the container.
- **Logs** carry no message bodies. signal-cli runs with
  `--no-receive-stdout`, so it doesn't log the messages it receives, and with
  `--scrub-log`, so the phone numbers, ACIs and group ids it does log (the
  team phone's number when it links or fails to load, for instance) show only
  their last two digits or characters. The proxy keeps no access log, and
  its error lines, written when signal-cli doesn't answer, leave out the
  account a request named.

### Health

- The chart's probes ask `/healthz`, which signal-cli answers once it has
  loaded every account and is listening; until then the proxy answers 502.
  Loading takes longer the more accounts the daemon holds, so the startup
  probe allows five minutes, and `signal.startupProbe.failureThreshold`
  (60 tries, 5 seconds apart) gives a large daemon longer. A daemon that
  stops answering fails the liveness probe and is restarted.
- An outage of the server's daemon is the operator's, not each workspace's:
  a connection on the official app doesn't raise an attention when the daemon
  is down or doesn't list its account. switch-core logs it as an error and
  keeps trying. A health check that polls the daemon's accounts tells the
  operator first, and a workspace is asked to **Link again** only when its
  account is still missing.
- Strangers' messages that make no room are counted in
  `switch.messaging.events_ignored` with reason `not_linked_member`.

### An account missing from the daemon

When the daemon doesn't list an account a workspace installed, switch-core
logs an error naming the account's ACI and the workspace. If it is still
missing on the next check, a few minutes later, the workspace is asked to
link again.

An account no workspace has installed, and that Switch didn't delete, gets a
warning instead, naming its ACI, on the first check that misses it. Switch
keeps what it knows of an account the daemon leaves out for three days. If
the account failed to load, restart the daemon within that time: after it,
Switch no longer deletes an account its own links left behind when the
daemon loads it again.

An account Switch asked the daemon to delete, on a disconnect, after a link
it discarded or in its upkeep, that the daemon couldn't is the exception. The
daemon couldn't open the account's files to delete them, so they may still be
on the volume, and the daemon's next restart may fail on them for every
workspace. switch-core logs a warning naming its ACI, and a disconnect still
ends the install and tells the admin. Remove the files by hand as in
[A corrupt account stops the daemon](#a-corrupt-account-stops-the-daemon),
steps 1 to 4, finding the account's entry in `accounts.json` by its ACI,
then delete the moved files: nobody links an account Switch ended back, and
they hold its keys. A restart is enough only if the failure was transient, such as a lock on the
files held for a moment. Switch keeps that account however long the daemon
leaves it out, and keeps asking the daemon to delete it: about once an hour,
and when the daemon lists it. Once the files can be opened they are deleted.
Once they are gone from `data/`, signal-cli finds nothing left to delete and
Switch forgets the account; it can't tell whether files moved elsewhere were
deleted, so its warning says to check.

The daemon's log won't show that ACI. `--scrub-log` masks numbers and ids to
their last two digits or characters, and signal-cli names an account by its
number. To find the account's lines:

1. Look the ACI up in `accounts.json` on the running daemon:

   ```bash
   kubectl exec deploy/<release>-signal -- \
     grep -i -B3 -A1 '<ACI>' /var/lib/signal-cli/data/accounts.json
   ```

   (with compose, `docker compose exec signal grep …`). Nothing found means
   the account's files are gone, and a workspace that installed it has to
   link again.
2. Note the last two digits of the entry's `number`, and look for them in
   the daemon's log:
   - `Failed to load +*********67: … (AccountCheckException)`: its check
     failed as the daemon started, often because Signal didn't answer.
     Restart the daemon.
   - `Ignoring +*********67: … (NotRegisteredException)`: Signal no longer
     accepts the linked device, usually because it was removed on the phone.
     The workspace links again.

### Captchas and rate limits

Signal rate-limits accounts that send a lot, and sometimes wants a captcha
solved before an account sends more. Messages wait, and the connection raises
an attention.

For the official app, only the operator can solve it, so the attention asks
the workspace admin to tell them. switch-core logs an error naming the
account and the challenge token. To solve it:

1. Open <https://signalcaptchas.org/challenge/generate.html>, solve the
   captcha, and copy the `signalcaptcha://…` link it ends on.
2. Send it to the running daemon through its token proxy. Don't start a
   second signal-cli on the daemon's data: it waits on the running daemon's
   lock.

   ```bash
   kubectl port-forward svc/<release>-signal 8080:8080
   curl -sS http://localhost:8080/api/v1/rpc \
     -H "Authorization: Bearer $SIGNAL_DAEMON_SECRET" \
     -H 'Content-Type: application/json' \
     -d '{"jsonrpc":"2.0","id":1,"method":"submitRateLimitChallenge",
          "params":{"account":"<account>","challenge":"<token>","captcha":"<link>"}}'
   ```

On a workspace's own daemon, the attention shows the account and token itself
and gives the same steps, to send to the workspace's daemon.

Switch tries the waiting messages again every five minutes at most, whatever
wait Signal names, so they go out within five minutes of the captcha being
solved, and the attention goes away then.

### A corrupt account stops the daemon

signal-cli loads every account when it starts. If one account's files are
corrupt, the daemon doesn't start, and Signal is down for every workspace on
the server. The container exits and is started again, failing the same way
each time. Its log names the account that failed, masked to the last two
digits of its number (or characters of its ACI), as in
`Failed to load +*********67`. To bring the others back:

1. Stop the daemon (`kubectl scale deploy/<release>-signal --replicas=0`, or
   stop the compose service) and open the volume from a one-off pod or
   container of the same image that mounts it, as user 10001, with a `/tmp`
   that allows executables.
2. In `data/accounts.json`, find the entry whose number (or ACI) ends that
   way and note its `path`. If more than one does, run `signal-cli --data-dir
   /var/lib/signal-cli listAccounts` there: it loads every account as the
   daemon does, and names the one that fails in full. The account's files
   are `data/<path>` and the folder `data/<path>.d`.
3. Move both out of `data/` to somewhere outside the daemon's reach, and
   remove the entry from `accounts.json`.
4. Start the daemon again.

The workspace whose account it was then links its phone again. Delete the
moved files once it has: they hold that account's keys.

## What Signal can't do

- **No chats started from Switch.** Switch can't create a Signal group, add
  people to one or start a direct chat, so creating a room on a Signal
  connection fails. A person writes to the team's account, or a linked
  teammate adds it to a group, and the room appears.
- **No directory search.** Switch knows only the people who have written to
  the account or share a group with it.
- **One identity for every agent.** Agents share the account's name and
  picture; their name heads each reply.
- **No edits or deletes from Switch,** and no buttons: single-choice cards
  get a poll, everything else is answered by typing.
- **No calls,** and view-once messages aren't relayed.
- **A direct chat can't be linked to a room by hand.** It becomes the
  person's buddy chat when they write, once linked.

## Risks

- **signal-cli is unofficial.** It is not made by Signal, and a change on
  Signal's side can break it until signal-cli catches up. Switch's image pins
  a version, and Switch refuses a daemon older than 0.14.11. Keep the image
  current.
- **Signal's terms.** Signal's terms of service forbid using it for bulk
  messaging, auto-messaging and auto-dialing, and forbid selling, renting or
  charging for the service. Whoever runs the account accepts those terms: the
  workspace, for its own daemon; for the official app, also the server's
  operator, who runs the daemon for every workspace. Check that your use of
  Switch fits them.
- **Rate limits and captchas.** Signal can rate-limit, or ask for captchas
  from, an account that sends a lot of automated messages, and can block one.
  Switch caps its hellos to strangers and surfaces captchas, but use a number
  you can afford to lose.
- **One daemon per server** for the official app: one corrupt account stops
  it for every workspace (see the runbook).
