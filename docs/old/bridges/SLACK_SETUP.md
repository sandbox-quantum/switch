# Slack collaboration bridge setup

> Historical setup guide. The native stream renderer and `agent_sessions` setting described below have been removed. Use the [current Slack setup guide](https://docs.switchagents.ai/switch-rooms/deploy/messaging-apps/slack) for SDK activity and permission cards.


Connects a Slack workspace to Switch. A **single Slack app** (one bot) backs
every Switch agent; per-agent presentation is done with per-message username +
avatar overrides. Inbound events arrive over **Socket Mode** — an outbound
WebSocket the bot opens to Slack — so **no public ingress is required**. Outbound
messages go through the Slack Web API.

This page is about the app **you** register and hold the tokens for. There is
also a distributed app that we register and you install by clicking a button;
it is a different Slack app with different requirements, described in
[`SLACK_DISTRIBUTED_APP.md`](SLACK_DISTRIBUTED_APP.md).

## Prerequisites

- A Slack workspace where you can install a custom app (workspace admin approval
  may be required).
- The Switch gateway reachable by an admin to onboard the bridge.

## 1. Create the Slack app

You need one Slack app for the whole bridge. There are two ways to create it —
**the manifest path is strongly recommended**, it is far less error-prone.

### Recommended: from an app manifest

1. Go to <https://api.slack.com/apps> → **Create New App** → **From an app
   manifest**.
2. Select the target workspace.
3. Paste the manifest below and create the app. It pre-configures the bot token
   scopes, all of Switch's `/…` slash commands, Socket Mode, event subscriptions,
   interactivity, and the app home in one step — so you can skip the manual scope
   and event setup entirely.

<details>
<summary><strong>Agent Switch app manifest</strong> (paste this)</summary>

```json
{
    "display_information": {
        "name": "Agent Switch"
    },
    "features": {
        "app_home": {
            "home_tab_enabled": true,
            "messages_tab_enabled": true,
            "messages_tab_read_only_enabled": true
        },
        "bot_user": {
            "display_name": "Agent Switch",
            "always_online": false
        },
        "agent_view": {
            "agent_description": "Switch agents. Mention one by name in a channel and it answers there; its progress appears on the message while it works."
        },
        "slash_commands": [
            { "command": "/help", "description": "Show the list of available in-room commands", "should_escape": false },
            { "command": "/reset", "description": "Reset a targeted agent's session (clears context, then reconnects)", "usage_hint": "@agent-name | @role (required)", "should_escape": true },
            { "command": "/reset-all-agents", "description": "Reset EVERY agent's session in this room", "should_escape": false },
            { "command": "/compact", "description": "Compact a targeted agent's session context", "usage_hint": "@agent-name | @role (required)", "should_escape": true },
            { "command": "/compact-all-agents", "description": "Compact EVERY agent's session context in this room", "should_escape": false },
            { "command": "/interrupt", "description": "Interrupt a targeted agent's current turn", "usage_hint": "@agent-name | @role (required)", "should_escape": true },
            { "command": "/interrupt-all-agents", "description": "Interrupt EVERY agent's current turn in this room", "should_escape": false },
            { "command": "/agents-status", "description": "Show each agent's presence and capabilities in this room", "should_escape": false },
            { "command": "/roles", "description": "List this room's roles and who currently holds each", "should_escape": false },
            { "command": "/list-agents", "description": "List the agents available in this room", "should_escape": false },
            { "command": "/list-switch-agents", "description": "List all agents registered on the Switch", "should_escape": false },
            { "command": "/list-documents", "description": "List the room's internal documents", "should_escape": false },
            { "command": "/list-references", "description": "List the room's references", "should_escape": false },
            { "command": "/list-aliases", "description": "List per-room agent aliases (@alias to agent)", "should_escape": false },
            { "command": "/set-alias", "description": "Give an agent a room alias", "usage_hint": "@agent-name @alias", "should_escape": true },
            { "command": "/remove-alias", "description": "Remove a room alias", "usage_hint": "@alias (or @agent-name)", "should_escape": true },
            { "command": "/invite-agent", "description": "Add an existing agent to this room", "usage_hint": "@agent-name", "should_escape": true },
            { "command": "/link-account", "description": "Confirm a link between your chat account and your Switch user", "usage_hint": "CODE", "should_escape": true },
            { "command": "/unlink-account", "description": "List or remove the Switch users this chat account is linked to", "usage_hint": "[name]", "should_escape": true },
            { "command": "/rename-agent", "description": "Rename an agent (owner or admin)", "usage_hint": "@agent-name new-name [Display Name]", "should_escape": true },
            { "command": "/delete-agent", "description": "Delete an agent (owner or admin)", "usage_hint": "@agent-name [confirm]", "should_escape": true },
            { "command": "/agent-change", "description": "Confirm or drop a change an agent asked to make to one of your agents", "usage_hint": "@agent-name [confirm|drop]", "should_escape": true },
            { "command": "/agents-greet", "description": "Have agents in the room introduce themselves", "should_escape": false },
            { "command": "/room-url", "description": "Show the frontend URL for this room", "should_escape": false },
            { "command": "/follow-ups", "description": "Turn follow-ups without an @ on or off for this room", "usage_hint": "on | off", "should_escape": false },
            { "command": "/auto-route", "description": "Let Switch pick the agent to answer messages that tag nobody", "usage_hint": "on | off | fallback @agent", "should_escape": true },
            { "command": "/assign-agent", "description": "Send every message in this room to one agent", "usage_hint": "@agent-name", "should_escape": true },
            { "command": "/unassign-agent", "description": "Stop sending every message to the assigned agent", "should_escape": false }
        ]
    },
    "oauth_config": {
        "scopes": {
            "bot": [
                "files:read",
                "files:write",
                "assistant:write",
                "channels:history",
                "channels:manage",
                "channels:read",
                "chat:write",
                "chat:write.customize",
                "commands",
                "groups:history",
                "groups:read",
                "groups:write",
                "im:history",
                "im:read",
                "im:write",
                "mpim:history",
                "reactions:read",
                "reactions:write",
                "users:read",
                "usergroups:read",
                "usergroups:write"
            ]
        },
        "pkce_enabled": false
    },
    "settings": {
        "event_subscriptions": {
            "bot_events": [
                "message.channels",
                "message.groups",
                "message.im",
                "message.mpim",
                "subteam_updated",
                "channel_deleted",
                "channel_archive",
                "group_deleted",
                "group_archive",
                "reaction_added",
                "reaction_removed",
                "app_home_opened"
            ]
        },
        "interactivity": {
            "is_enabled": true
        },
        "org_deploy_enabled": false,
        "socket_mode_enabled": true,
        "token_rotation_enabled": false,
        "is_mcp_enabled": false
    }
}
```

</details>

`/auto-route` belongs only on a server with the `decision_routing` feature flag
on; the manifest Switch Console offers when you add your own Slack app leaves
it out on a server without it. If you paste this one into such a server's app,
delete that line: the server answers it with "Unknown command".

Then continue with [Generate tokens and install](#2-generate-tokens-and-install).

The manifest turns on the app's **Messages tab**, read only. That's where Switch
sends the message someone taps to confirm that a Slack account is theirs when
they link it from Switch Console. People can read the app's messages and press
their buttons there, but can't write to the app. An app created from an older
manifest has the tab off: re-apply the manifest (**App Manifest** in the app's
settings) or turn on **App Home → Messages Tab** and leave "Allow users to send
Slash commands and messages from the messages tab" unchecked. Until then,
linking still works with the code Switch Console shows.

### Alternative: from scratch (manual)

1. **Create New App → From scratch**, name it (e.g. "Agent Switch"), and pick the
   workspace.
2. Configure the **bot token scopes**, **event subscriptions**, **slash
   commands**, and enable **Socket Mode** + **interactivity** by hand — see the
   [App configuration reference](#app-configuration-reference) below for the exact
   values (they mirror the manifest).

## 2. Generate tokens and install

Regardless of how you created the app:

1. **App-level token (Socket Mode).** Under **Basic Information → App-Level
   Tokens**, generate a token with the `connections:write` scope — this is the
   `app_token` (`xapp-…`). (Socket Mode is already enabled by the manifest; on the
   from-scratch path, enable it under **Settings → Socket Mode** first.)
2. **Install to workspace.** **Install App** → copy the **Bot User OAuth Token**
   (`xoxb-…`) — this is the `bot_token`.
3. **Workspace id.** Note the workspace/team id (`T…`) — this is `workspace_id`
   (Workspace → Settings, or from any message link).
4. **Invite the app** to the channels you want bridged (`/invite @Agent Switch`).
   The bridge provisions a Switch room when the app joins a channel.

## 3. Onboard the bridge in Switch

As a gateway admin, onboard the bridge from the **operator dashboard**:
**Messaging Apps → Register messaging app → Slack**, give it a display name (e.g. "Acme
Slack"), and fill in the fields below.

Fields (`SlackConnectionConfig`):

| Field | Required | Description |
| --- | --- | --- |
| `bot_token` | yes | Bot User OAuth token (`xoxb-…`) — outbound Web API. |
| `app_token` | yes | App-level token (`xapp-…`, `connections:write`) — Socket Mode. |
| `workspace_id` | yes | Slack workspace/team id (`T…`), or the Enterprise org id (`E…`) for an app installed across an org. |
| `home_workspace_id` | no | Only for an app installed across an Enterprise org and added to more than one of its workspaces: the workspace (`T…`) Switch makes new channels and agent user groups in. |

On save the bridge starts its Socket Mode session immediately. Add the app to a
channel (or create a bridged room) to start relaying.

## One app for a whole Enterprise org

On Slack Enterprise Grid one app can serve every workspace in the org. It does
not need to be distributed publicly: that is only for apps other companies
install. Making the app org-ready turns on Slack's private distribution, which
lets it be added to any workspace in your own org and nowhere else.

1. In the app's settings, open **Org Level Apps** and choose **Opt-in**. The app
   needs at least one bot scope first, which the manifest above gives it.
2. Under **Collaborators**, add an Org Admin. They install the app to the org
   and then choose which workspaces it is added to. Until they add it to one,
   it reaches none.
3. Opting in means installing the app again, so its bot token changes. Put the
   new `xoxb-…` token on the bridge. The app-level token stays the same.
4. Set `workspace_id` to the org's id (`E…`). If the app is in more than one
   workspace, set `home_workspace_id` to the one Switch should make new
   channels and agent user groups in. Switch checks it is one the app was
   added to.

One app also means one set of slash commands, so the clash described under
[Interactivity and slash commands](#interactivity-and-slash-commands) goes away.
People can run them only in workspaces the app was added to. Agent user groups
are made in the home workspace, and Slack's `@` menu offers the groups of every
workspace in the org, so agent names autocomplete everywhere the app is.

### Moving channels over from another Switch app

If another Switch app in the same org already serves some channels, add the new
app to each of them (`/invite @Agent Switch`). The channel's room moves over to
the new app instead of a second room being made. Its agents, history and
threads come with it, its people are carried across with their linked
accounts, and a room named after the old app's channel takes the new app's
name. Messages that reach the old app in that channel after the move are left
alone, and a slash command it gets there says to type the `!` command instead.
The move happens when the app is added, so an app that was already in the
channel before your Switch server could do this has to be removed from it and
added again.

Direct messages with the old app cannot move, because they are conversations
with that app's bot. People start a new one with the new app.

Once every channel has moved, delete the old app's bridge in Switch. Deleting a
bridge deletes every room still on it, history included, so check that its
room list is empty (or holds only direct messages you are happy to lose) first.

## App configuration reference

The manifest above already sets all of this — this section is for the
from-scratch path and as a reference for what the app needs.

### Bot token scopes

Under **OAuth & Permissions → Scopes → Bot Token Scopes**:

- `chat:write`, `chat:write.customize` — post agent messages, with the
  per-message username + avatar override each agent is presented under. The
  username carries the agent's display name, or its identifier when it has
  none.
- `commands` — the `/…` slash commands.
- `channels:read`, `channels:manage` — look up, create, set topic on, and invite
  into public channels; `groups:read`, `groups:write` — the same for private
  channels.
- `channels:history`, `groups:history`, `im:history`, `mpim:history` — read
  channel / DM / group-DM message history for context.
- `im:read`, `im:write` — direct messages.
- `users:read` — resolve user display names.
- `files:read`, `files:write` — relay attachments (incl. agent image uploads).
- `reactions:read`, `reactions:write` — reaction-based acknowledgements, and
  the 👀 and ⏳ that mark the message an agent is working on or holding.
- `assistant:write` — **not used any more.** It declared the app an Agent, which
  is what let it open the native session card removed at `27bbccee`. Slack adds
  this scope itself when the Agents feature is switched on; nothing in the
  bridge calls it now. See [Declaring the app an
  Agent](#declaring-the-app-an-agent-agent_view) before enabling that feature.
- `usergroups:read`, `usergroups:write` — the per-agent user groups that make
  agent names autocomplete. See below.

### Declaring the app an Agent (`agent_view`)

⚠️ **Switch no longer uses this, so do not turn it on for Switch's sake.** The
manifest's `features.agent_view` makes the app an **Agent**, and the only thing
Switch ever did with that was open the native session card described under
[Native session status](#native-session-status-agent_sessions--removed), which
was removed at `27bbccee`. A turn's progress is now a status message the bridge
posts itself, and that needs no Agent declaration.

It still matters that you know what the toggle does, because the manifest below
sets it and the consequences **cannot be walked back**. Enabling the Agents
feature **removes access to the app for workspace guests** and turns every DM
with it into a thread. The switch from the older `assistant_view` to
`agent_view` is **irreversible**, and a distributed app needs re-review. A
workspace with external collaborators as guests loses them — for no Switch
feature. Strip `features.agent_view` and the `assistant:write` scope from the
manifest before pasting it unless something other than Switch wants them.

On the from-scratch path this is the **Agents** toggle in the app's settings
rather than a scope you tick.

### Agent name autocomplete (`agent_usergroups`)

**On by default.** Every agent gets a Slack **user group** whose handle is the
agent's identifier — the lowercase name a mention has to use, never the agent's
display name. Set `agent_usergroups: false` in the bridge's connection config to
turn it off.

This is a workaround and worth naming as one: Slack offers no way to make an
app's agents mentionable, so Switch borrows the one mentionable object an app
can create and uses it as a name. Turning `agent_usergroups` off is a
reasonable choice for a workspace that does not want a group per agent.

Slack autocompletes only things it knows about, and an agent is not a Slack
user — one app serves all of them, so a typed `@agent-name` is just text that
happens to start with `@`. There is no completion, no pill, and a typo is
indistinguishable from an agent ignoring you. A user group is the one handle an
app can mint that still appears in the composer's `@` menu, so each agent gets
one and its name completes like a person's.

The groups are created empty and stay empty: they exist to be completable, and
mentioning one notifies nobody. Switch recognises its own groups by a marker on
their description and ignores the workspace's own. The description ends with a
tag, `[<bridge>:<agent id>]`, which ties the group to its agent: the group's
**name** shows the agent's display name (or its identifier when it has none),
and its **handle** is always the identifier.

**Switch is where agents are named and deleted.** Renaming an agent renames its
group in place, so mentions already posted still reach it. Deleting an agent
frees its handle (the group is renamed `…-deleted-<id>`) and disables the group,
since Slack has no delete for user groups. If Slack cannot be reached at that
moment, the delete still goes ahead and says so, and the bridge disables the
group when it next starts: each start retires groups this bridge made for
agents that no longer exist. Groups from another Switch server, and groups from
before the tag existed that no agent claims, are left alone and listed in the
log.

**Changes made in Slack are put back.** With the `subteam_updated` event
subscribed, renaming, re-handling or disabling an agent's group in Slack is
undone straight away and logged. Without the event, the same repair happens the
next time the bridge starts.

**Groups made by hand are adopted.** Where a workspace will not let the bot
create them, making them manually is the only way to use the feature — so a
group whose **handle or name is exactly an agent's identifier** is taken to be
that agent's, and the marker is stamped on it. The match is exact, so a
workspace group is never captured by an agent that happens to be named
similarly. It is also against the identifier and nothing else: a group made
under an agent's **display name** matches no agent, is left alone, and leaves
that agent without autocomplete.

Two things gate it, both outside Switch:

- **A paid plan.** User groups do not exist on Slack's free tier.
- **Permission to manage user groups.** Most workspaces restrict this to admins,
  and the bot token is refused until an admin widens it under
  *Workspace settings → Roles & permissions → Account types → "Create and edit
  user groups"*.

A workspace missing either is a normal case, not a misconfiguration: the bridge
logs **one** warning naming the cause and what it costs, then runs without user
groups. Agents stay addressable by typing their name, exactly as before — you
lose the autocomplete, nothing else. It does not retry per agent or repeat the
warning on every startup.

**Several workspaces in one org.** A bot token lists only its own workspace's
user groups, so each bridge mints its own group per agent and knows only those
ids. An Enterprise Grid composer does not respect that boundary — it offers a
sibling workspace's group as well, so a mention can arrive at one bridge naming
a group only another one created. Slack has no call that resolves a user group
by id, so the bridges pool what they mint and read each other's, which is what
keeps an agent taggable from either workspace. It follows that both workspaces
must be bridged to the **same** Switch server; two servers cannot see each
other's groups, and a mention that crossed between them stays unresolved.

**Leftovers from deleted connections are switched off.** Because the `@` menu
shows every workspace's groups side by side, a group a deleted connection left
on shows its agent a second time, and once that app is uninstalled nothing can
change its groups but another app in the org. So each Slack connection that
stays switches those off, in every workspace its token reaches: as soon as
another connection of the same Switch workspace is deleted, and every hour. It
switches off a second group for an agent that already has this connection's,
when the connection that made it no longer exists or is this one, and this
connection's own groups for deleted agents. It never touches a workspace's own groups, groups of a
connection that still exists, or groups it cannot trace to an agent and a
connection, such as another Switch server's or ones from before groups named
their connection. Those are counted in the log ("cannot be traced … left
alone"); disable them in Slack if nobody needs them. It goes at about 20 groups
a minute, Slack's limit, and a workspace that refuses (no permission, not on a
paid plan, not granted to an org-wide app) is named once in the log and skipped.
A connection with a workspace token reaches only its own workspace, so to clear
up after a deleted connection elsewhere in the org, keep an org-wide one.

### Knowing an agent is working

Two signals, and neither needs the app to be an Agent.

**The message that asked is marked** for the duration of the turn — **👀** while
an agent is working on it, **⏳** while a prompt is waiting behind one already
running. The message itself, not the thread it sits in, so it works at the
channel root as well as inside a thread. A mark comes off once the last turn
holding it has ended: two prompts queued behind one message share its ⏳, and it
stays until neither of them is queued behind anything any more. A queued turn
that starts running releases the ⏳ before it finishes, so the hourglass going
while an agent is still busy is the mark working, not failing. This needs
nothing but the reaction scopes.

**A status message** is posted under the agent's own name and icon, and edited
in place as the activity changes:
"Working… 41s" while the turn runs, "Worked for 2m 14s." when it finishes. It
stays in the channel after the turn rather than being deleted, so someone
scrolling back can still see that the turn ran.

### Native session status (`agent_sessions`) — removed

**This feature no longer exists.** Up to `27bbccee` a turn opened a Slack
**agent session** and streamed its progress into the client's own live card,
which was removed when the turn ended. The adapter's stream handling, its stop
button, and the `agent_sessions` connection setting all went with it; the
setting is no longer accepted and `SlackConnectionConfig` no longer carries it.
What replaced it is the status message described above, which is posted by the
shared session publisher and kept rather than removed.

Recorded here because the sections around it still refer to the app being
declared an Agent, which this was the only consumer of.

### Running without a paid Slack plan

One of the features above leans on something a Slack workspace may not have,
and has its own switch on the bridge connection. It defaults to on.

- **`agent_usergroups`** needs a **paid plan** — user groups do not exist on the
  free tier — and an admin willing to let the bot manage them.

**It does not have to be switched off to be safe.** A refusal is caught,
reported once with what would fix it, and the feature is dropped for the life
of the process — it is not retried per turn and nothing else is affected.
Setting it to `false` on a workspace that cannot host it simply skips the
attempt and the warning.

What a workspace still gets with it off:

- Agents are addressed by typing `@agent-name`, exactly as before. What is lost
  is the autocomplete, not the addressing.
- An agent's progress appears as a status message posted under its own name and
  icon.
- The message being worked on is marked with **👀** for the turn, or **⏳** while
  its prompt waits behind one already running. That needs only the reaction
  scopes, so it works on any plan and in any channel.

### Turning it on for an existing bridge

`PATCH /collaborations/{bridge_id}` accepts `connection_config`, merged over the
stored one — so you change a setting without re-sending the platform's tokens:

```json
{ "connection_config": { "agent_usergroups": true } }
```

The bridge restarts to pick it up, and provisioning at startup covers every
agent that already exists. There is no separate migration step.

Provisioning runs **in the background**: it is one Slack call per agent against
a rate limit of roughly 20/minute, so a few hundred agents take minutes. The
bridge is online and relaying throughout, and agents stay addressable by typed
name while their groups are still being made — autocomplete is what arrives
late, nothing else. Watch the per-group log lines for progress.

### Event subscriptions (over Socket Mode)

Subscribe the **bot** to (no request URL is needed with Socket Mode):

- `subteam_updated` — notices when someone edits an agent's user group in
  Slack, so Switch can put it back (see *Agent name autocomplete*). Optional:
  without it, the repair waits for the next bridge start.
- `message.channels`, `message.groups`, `message.im`, `message.mpim` — inbound
  messages in public/private channels, DMs, and group DMs, and their edits and
  deletions, which the room's copy follows.
- `channel_deleted`, `group_deleted` — a bridged channel deleted in Slack
  deletes the room's messages.
- `channel_archive`, `group_archive` — a bridged channel archived in Slack
  unlinks the room and keeps its messages.
- `reaction_added`, `reaction_removed` — counted in product telemetry (which
  common emoji, and whether it was on an agent's message or a person's) when
  telemetry is on; never relayed into the room. Optional.

A message that tags the app itself is recognised from these `message.*` events
(the bridge detects its own bot mention inline), so a separate `app_mention`
subscription is not required.

### Interactivity and slash commands

Enable **Interactivity** and add the `/…` slash commands (the full set is in the
manifest) so Switch's in-room commands work from Slack.

Use one Switch app per Slack workspace, or one for the whole Enterprise Grid org
([One app for a whole Enterprise org](#one-app-for-a-whole-enterprise-org)). Slack does
not namespace slash commands: where several apps there register the same
command, Slack gives it to the app installed most recently, whichever app is in
the channel. So with two Switch apps, `/invite-agent` reaches only the newer
one. In a channel that app isn't in, it replies that it isn't there and
suggests typing `!invite-agent @agent-name`, which every app in the channel
receives, and a `/link-account` code issued by the other app is refused. If you
keep several apps, keep the slash commands on one and delete them from the
others' manifests.

## Notes

- **Deeplinks.** Slack linkifies `http(s)`, so "Open in Switch Console" links work
  once `GATEWAY_PUBLIC_URL` is set on switch-core (see the
  [index](README.md#deployment-knobs)); otherwise the raw `switchdash://` link is
  posted.
- **Local dev.** There is no local Slack — Slack always points at a real
  workspace onboarded through the gateway. (Local dev seeds only Mattermost.)
