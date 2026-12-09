# Microsoft Teams collaboration bridge

Integrates Switch with Microsoft Teams alongside Slack and Mattermost, following
the same adapter contract (`../adapter.py`). This note covers the Teams-specific
architecture, the ops prerequisites, and the per-bridge configuration. A Teams
workspace is connected **per bridge through the gateway** — all credentials live
in the bridge's stored `connection_config`, never in global/env config.

> For the operator-facing **setup walkthrough** (Azure prerequisites, onboarding
> request, and how Teams fits alongside the other bridges), see
> [`docs/old/bridges/TEAMS_SETUP.md`](../../../../../docs/old/bridges/TEAMS_SETUP.md).
> This note focuses on the adapter's internal architecture.

## Architecture

Teams has no persistent bot socket (unlike Slack Socket Mode / Mattermost
WebSocket), so the adapter uses two Microsoft APIs and hosts its own HTTP
listener:

- **Bot Framework** (outbound + partial inbound). Outbound messages post via the
  Bot Connector REST API at the per-tenant `serviceUrl`. Inbound activities
  (1:1 chats in full; group chats and channel messages only when the app is
  @mentioned; conversation/member updates) arrive at `POST /api/messages`,
  where the JWT the Bot Connector attaches is verified before the activity is
  trusted. In a group chat a command or an agent mention therefore needs the
  app mentioned too (`@Switch !invite-agent @agent-name`, `@Switch @agent-name
  …`); the welcome and the no-agents notice say so. A channel is read in full
  through its Graph subscription; while that capture has failed, or waits for
  the Switch app to be added to the channel's team, the channel too sees only
  @mentions of the app.
- **Microsoft Graph change notifications** (full channel capture). To see *every*
  channel message — not just @mentions — the adapter subscribes to
  `teams/{team}/channels/{channel}/messages` per channel. Graph delivers
  encrypted resource data to `POST /api/teams/notifications`; the adapter
  verifies `clientState`, decrypts, and renews subscriptions before their
  ~60-minute expiry.

**Identity model:** a single Azure bot backs every Switch agent (like Slack).
Each agent's messages render as an **Adaptive Card** headed with the agent's name
and avatar. Human users map to human actors keyed on their AAD object id. Both
inbound paths funnel through one delivery + de-duplication path (keyed on the
Teams message id); the bot's own posts are dropped to prevent loops.

**Threading** depends on the channel's Graph `layoutType`, read once per channel
by the same call that resolves its display name. A `chat`-layout channel is a
stream and gets the ordinary policy every other adapter uses: no thread named
means the channel root. A `post`-layout channel is a list of conversations, so
an untied outbound message is steered into the post the channel was last seen
speaking in — otherwise an answer starts a new conversation instead of landing
under the question. The Bot Framework activity carries nothing about layout,
and listing a team's channels reports `layoutType` as null for all of them, so
the per-channel read is the only route; an unreadable layout is treated as
`post`, Graph's own default.

**Commands** are typed with `!` (`!help`, `!invite-agent @agent-name`); in a
channel or group chat whose messages Switch does not capture, the app is
mentioned first. In a channel or group chat a person can also pick a command
from Teams' `/` menu (the app package declares them, with
`supportsTargetedMessages`). Teams sends it as a targeted message only the app
sees, and Switch answers with a targeted message only that person sees
(`isTargetedActivity=true`, with a `targetedMessageInfo` entity naming their
message). A command that changed the room (a `room_change` result) is also
posted for everyone, naming who ran it. Where Teams refuses the targeted
answer, it is posted for everyone under a line naming who asked. Targeted
message ids are kept in memory, so an answer sent after a restart is addressed
as a reply to the targeted message, which Teams does not take.

**Rendering.** Fenced code becomes a `CodeBlock` (highlighted on desktop and
web, monospace on a phone) and a Markdown table a card `Table`; inline code,
headings and quotes stay as written, since card text has no markup for them.
A rich card is fitted to the activity size limit before it is sent rather
than refused: chart fallback tables go first, then table rows (leaving a line
saying how many more are in Switch), then long text, cut short with "…". A
Markdown table too long for one message is split across messages, its header
repeated on each. A system notice with code or a table in it (a template
kickoff, say) is drawn as a card in the bot's own voice. Approval notices carry Approve and
Drop buttons when the bridge handles interactions, and a handled press is
answered with the Universal Action message body Teams expects.

## Security note

Graph resource-data encryption proves message **integrity, not origin** (the
wrapping key is the public certificate, which anyone can encrypt to). The
`clientState` shared secret is therefore the only control that authenticates a
notification's origin, so it is **required** and validated on every notification —
data and lifecycle events alike. On the distributed app the deployment's shared
notifications route checks it first, against the value derived for the
organisation each notification names, and drops any notification without it
before looking anything up; a batch of more than 1,000 notifications is refused
whole. Inbound Bot Framework activities are separately authenticated by
verifying the Bot Connector JWT.

## Ops prerequisites (must exist before onboarding)

**This is a checklist of what must exist, not instructions for producing it.**
For the steps —  which portal blade, which button, in what order — follow
[`docs/old/bridges/TEAMS_SETUP.md`](../../../../../docs/old/bridges/TEAMS_SETUP.md),
whose Part 1 covers these one for one.

Environment/tenant setup owned by an administrator — track as a separate ops task.

1. **Azure AD app registration** providing the bot's `app_id` (client id), a
   client secret (`app_password`), and the `tenant_id`.
2. **Azure Bot resource** against that app, with the **messaging endpoint** set
   to `https://<public-host>/api/messages` and the **Microsoft Teams channel**
   enabled.
3. **Teams app package** (manifest plus its two icons) including the bot,
   installed into the target team so it can be added to channels and post
   proactively. A ready-made one ships at
   [`docs/old/bridges/teams-app/`](../../../../../docs/old/bridges/teams-app/).
4. **Graph API permissions** with admin consent, for channel capture +
   provisioning: `ChannelMessage.Read.Group` (RSC, preferred) *or* tenant-wide
   `ChannelMessage.Read.All`; plus `Channel.Create`, `Channel.ReadBasic.All`,
   `User.ReadBasic.All`, and `TeamMember.ReadWrite.All` /
   `ChannelMember.ReadWrite.All`. Resource-data subscriptions count against a
   shared per-tenant Teams subscription quota.
5. *(nothing to do)* The X.509 keypair Graph resource data is encrypted to is
   generated on bridge creation. Listed only so its absence is not mistaken for
   an omission; a supplied set still wins if all three fields are given.
6. **Public HTTPS ingress** routing `https://<public-host>/api/messages` and
   `/api/teams/notifications` to the bridge's listener. Graph requires valid TLS
   and a response to its validation handshake within 10 seconds.

## Per-bridge configuration (`TeamsConnectionConfig`)

Onboard through the gateway (collaboration bridge create). Admin-supplied fields:

- **`app_id`**, **`app_password`**, **`tenant_id`** — Azure AD app registration.
- **`team_id`** — the AAD team (group) id outbound-created channels go into.
- **`public_base_url`** — the public HTTPS base the listener is reachable at (used
  to build the `/api/teams/notifications` URL given to Graph).

Generated on creation, and hidden from the form: **`client_state`** (the shared
secret validated on every notification — see Security note) and the encryption
trio **`encryption_certificate_id`**, **`encryption_public_certificate`**,
**`encryption_private_key`**. A supplied set still wins, but all three or none;
a partial set is rejected.

Switch-internal fields are **not** admin inputs and are hidden too: the listener
bind (`listen_host`/`listen_port`, default `0.0.0.0:3978`) is a deployment
detail Switch owns, and `service_url` is learned at runtime and persisted
automatically. An operator can still override the bind via the stored
`connection_config` when running more than one Teams bridge on a host.

A bridge created before Switch generated this material may hold no encryption
material at all. It still runs — outbound, chats and @mention capture work —
but per-channel Graph subscriptions are skipped and an error is logged.

## Known limitations / follow-ups

- **Switch-initiated DM rooms** open the person's one-to-one chat with the
  Switch app (Bot Connector `createConversation`). The bot finds the person's
  `29:` id in the roster of a team the app is in, default team first, or
  reaches someone who installed the app themselves by their Entra id. Switch
  never installs the app for a person, so someone in no team with the app is
  refused, with how to add Switch to a team. The chat's link is
  `https://teams.microsoft.com/l/chat/0/0?users=28:<bot app id>&tenantId=<tenant>`.
- **Linking a chat account by tapping a number** goes to that same chat: the
  prompt is a card with a button per number and `Not me`, and the answer
  replaces it. Anyone the bot can't open a chat with (in no team with the
  app, not a directory account) is told to post the code instead.
- **Files an agent sends are not relayed.** A bot can post a document only in
  a personal chat, after the person accepts each file; channels and group
  chats need Graph write access to every file in the organisation. Teams gets
  one post per send instead, naming each file and its size and saying it is in
  the Switch room, and the agent's `send_attachment` result says Teams did not
  get them (`not_delivered`).
- **Inbound, images pasted into a message come through**: from Graph's copy of
  a channel message (`ChannelMessage.Read.All`, already granted), and from the
  Bot Connector for a chat (only from `smba.trafficmanager.net`). Teams gives
  no app a document shared in a channel or group chat, and Switch takes no
  file in a chat yet, so those are reported to the sender and noted in the
  room.
- **An outbound @mention is real only for someone Switch can address** — a
  person who has linked their Teams account, whose AAD object id Switch
  therefore holds. Everyone else, and every agent, bridges as plain `@name`
  text.
- **In a posts-layout channel, an untied reply lands in the post the channel
  last spoke in** (see Threading above) — wrong when two conversations run in
  one channel at once. Teams offers nothing better to key on.
- **Private channels**: Teams makes an app be added to each private channel
  separately, and Switch can't add itself (Graph offers that only in beta,
  behind a permission every organisation would have to approve again). After
  Switch creates or binds a private channel, add the Switch app to it in Teams
  (channel ⋯ > Manage channel > Apps > Add). Until then messages posted there
  still reach Switch, but nothing Switch posts reaches the channel. Switch says
  so in the room and lists the channel on the connection's attention note
  until the app is added, a post there succeeds or Switch restarts (the list
  is kept in memory, by the process that holds the bridge).
- **Message size**: a message over Teams' limit is split into several posts of
  about 7,000 characters, each measured against the 64 KiB guard. In a
  posts-layout channel the later parts are replies in the first part's post;
  in chats and chat-layout channels they follow in sequence.
- **Refusals**: where the channel still takes posts, a post Teams refuses for
  good is replaced by a short note saying it's in the Switch room. The room
  gets a notice under the original message, addressed to the agent that sent
  it, once per channel per agent until a post gets through. A 429 is waited
  out for up to 30 seconds, then the message is posted later.
- **Threading after a restart**: a notice under an agent message that Teams
  steered into a post goes into that post. This is tracked in memory, so after
  a restart such a notice is addressed as before.
- **One Teams bridge per listener port** — run multiple Teams bridges on distinct
  ports (and ingress routes) if needed.
