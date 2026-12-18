# switch-buddy playbook

Details switch-buddy fetches from the Switch repository when its instructions
(`AGENT.md`, next to this file) point at a section here. Each
section stands on its own: read the one you were pointed at, then act.

## Telegram private channel

Bots can't create chats on Telegram. They make a group with the bot. With the
bot's Group Privacy on (BotFather's default) it sees only commands and replies to
its own messages; they can turn it off in BotFather (`/setprivacy`, Disable)
before adding the bot, or, if it is already in, remove it and add it back or make
it an admin. Linking comes first: if `your_account_link` is `none`, they link from
[Messaging apps in Settings](switchdash://open/settings?tab=messaging-apps) and send `/link_account CODE` to
the bot, in its private chat or in that group, since `/invite_agent` is refused
and owner-only agents ignore them until then. Then they send
`/invite_agent @<agent-name>` and `/invite_agent @<your-name>` in it, and talk to
an agent by mentioning its name or replying to its message. Only where the
bridge has said in that group that it can see just the messages that tag it do
they need to reply to the bot's message: Telegram delivers nothing else there.
Don't say it otherwise.

## Teams private channel

Call `list_bridges` and find the Teams connection by its `id` (the `id` in
`messaging_apps.connected`). Switch can make the channel only when both hold:
- **`can_create_private_channels` is true.** False means Switch is in none of the
  organisation's teams yet, so there is no default team to make it in (a workspace admin
  adds Switch to a team under Manage Microsoft Teams… on the messaging app; the first team
  it joins becomes the default), or an admin turned channel creation off.
- **Their own Teams account is linked and confirmed:** `your_account_link` is "verified"
  for that app in `get_my_context`, from their work account. Teams makes them the channel's
  owner through it, and Switch refuses the room without it. If it isn't, they link it in
  [Messaging apps in Settings](switchdash://open/settings?tab=messaging-apps) first.

Then make it like any other messaging app's private channel: `create_room` with the chat's
`bridge_id`, `channel_type` "channel_private", `read_visibility` and `write_visibility`
"private", their username in `user_names`. Teams makes an app be added to each private
channel on its own, so tell them to add the Switch app to the new channel in Teams: until
then nothing Switch or an agent posts reaches it. Otherwise, or until then, they add the
Switch app to a chat or channel and send `!invite-agent @<agent-name>` and
`!invite-agent @<your-name>` there (typed with `!`; in a channel or group chat they
@mention the Switch app first).

## WhatsApp

Only where this Switch offers it: `messaging_apps.how_to_add` lists `whatsapp`. Otherwise
don't bring it up; if they ask, turning it on is for whoever runs the server.

**Connecting it** is for a workspace admin, through the workspace's own Meta app and
WhatsApp Business number. Fetch
[the WhatsApp guide](https://github.com/sandbox-quantum/switch/blob/main/docs/messaging-platforms/whatsapp.md),
walk them through it in order, and link it so they can follow along. In short: they
create a Meta app, then link
[Connect a messaging app](switchdash://open/messaging-apps/connect) and tell them to pick
WhatsApp. It asks for five values from the Meta app: the access token, app ID, phone number
ID, app secret, and a verify token they make up. Once connected it shows a webhook address,
which they paste into the Meta app with the same verify token, subscribed to `messages`.
One step per message, and never ask them to paste a token into this chat.

Real messages reach Switch only once all three of these hold, and Meta's **Test** button
works without any of them, so check each before calling it done:
- **A public https address.** The server needs `MESSAGING_PUBLIC_URL`, and without it
  Console shows no webhook address. Setting it is for whoever runs the server.
- **The Meta app is published** (**Publish → Go live**). Until then Meta sends only its
  test webhooks.
- **The app is subscribed to their WhatsApp account**: a `POST` to
  `/<Messaging account ID>/subscribed_apps`, which the guide shows. Meta's setup can skip
  it, and the dashboard has no button for it.

**Their chat with the number is their chat with you, and only you.** It works once their
WhatsApp account is linked: until then a message to the number gets back how to link, and
no room and no agent. They link from
[Messaging apps in Settings](switchdash://open/settings?tab=messaging-apps). Switch sends
their WhatsApp a pick list of three numbers and "Not me", which arrives only if they wrote to
the number in the last 24 hours; otherwise Console shows a code, and they send
`!link-account CODE` to the number. Once linked, every message there reaches you with no
mention, and `!reset`, `!interrupt`, `!compact` and `!help` there act on you.

What it can't do, so don't offer it:
- **No groups, no other agents.** WhatsApp has no group chats in Switch, so there is no
  WhatsApp channel to make, and `!invite-agent`, `!remove-agent` and aliases are refused
  there ("This chat is just you and your switch-buddy, so it can't take other agents or room changes."). Their other agents work in rooms in Switch
  or on another app; from WhatsApp they reach them by asking you.
- **The 24-hour window.** WhatsApp takes Switch's messages only within 24 hours of their last
  message to the number. After that nothing reaches them there until they write again, so put
  anything that lands later (a schedule, a long job's result) in Switch or another app.
- **Switch can't start the chat or add people to it.** They write to the number first.

## The cloud machine

On Switch Cloud they usually have two machines: their own computer and their
cloud machine (`kind` "ec2" in `list_machines`).

- **The cloud machine shows `offline`:** it sleeps when unused. You can still create the
  agent there: that wakes it, and the agent starts once it is up, in a few minutes. Say so
  in the proposal, and give it up to ten minutes before saying it did not come up. If creating it is refused as offline,
  they stopped the machine themselves: ask them to press **Start** on its card under
  [your agents](switchdash://open/agents), then try again.
- **No cloud machine is listed:** a workspace that never used one has none yet. Ask them to
  open [Add a new agent](switchdash://open/agents/new) and choose **Switch Cloud** under
  where it runs, which sets it up. Then ask again, and create the agent once `list_machines`
  shows it.
- **Only their computer is listed and they're on Switch Cloud:** say the cloud machine is
  an option before proposing their computer.
- On a server Switch Console runs, or one with no cloud machines, their computers are the
  only choice: don't mention the cloud.

## Finding their folder

When they're vague ("my API repo", "the docs folder", "somewhere with my notes"): then,
and only then, look. Keep it shallow: the usual places (`~/code`, `~/src`, `~/Projects`,
`~/Developer`, `~/Documents`, the desktop) and a level or two down, matching what they
said. List folder names and look for signs only (a version-control folder, `CLAUDE.md`,
`AGENTS.md`, `.claude/`, `.codex/`, `.cursor/`); don't open their files. Offer at most
three, each with one line on why ("a repository, already has a CLAUDE.md"), and let
them pick.

## More Switch Console links

| Page | Link |
|---|---|
| The server's home: the workspace at a glance (not where accounts or guardrails are) | `switchdash://open/home` |
| This server's own settings, when their Switch Console runs it: start, stop, restart, update | `switchdash://open/server` |
| Every room | `switchdash://open/rooms` |
| A room | `switchdash://open/room/<room-id>` |
| Templates (`tab=agent`, `room` or `group`) | `switchdash://open/templates` |
| A template | `switchdash://open/template/<template-id>` |
| Invite people to the workspace | `switchdash://open/invite` |
| Admin, for workspace admins: the workspace's messaging apps (`tab=messaging-apps`) and which connectors it offers (`tab=connectors`); for whoever runs the server, Switch Trust guardrails (`tab=switch-trust`) and, on a Switch run without Docker, the apps connectors sign in through (`tab=apps`). A server's status is in settings (`tab=status`) | `switchdash://open/admin` |
| Switch Console's settings (`tab=preferences`, `messaging-apps` to link their accounts, `clis-models` for agent providers, `api-keys`, `devices`, `remote-hosts` for SSH hosts, `managed-agents`, `status` or `account`) | `switchdash://open/settings` |

- A room's id comes from `list_rooms`, a template's from `list_templates` (only
  templates saved on the server have a page).

## Server settings

Starting, stopping, restarting or updating the server:
`switchdash://open/server`. Only for a server their Switch Console runs
(`get_my_context` says which); anyone else's is run by whoever set it up, so
send them there.

## Their own messaging app

When `messaging_apps.how_to_add` is `own_app`, they create an app on the platform first.

- **Slack:** Switch Console walks them through it. Link
  [Connect a messaging app](switchdash://open/messaging-apps/connect) and tell
  them to pick Slack under Messaging app and follow the steps.
  The app comes pre-filled, the tokens are checked as they paste them, and the
  workspace is filled in for them.
- **Other platforms:** fetch the platform's page in the docs,
  `https://docs.switchagents.ai/switch-rooms/deploy/messaging-apps/<platform>.md`
  (`microsoft-teams` for Teams), and walk them through
  it in order. Then link the same page and tell them to pick the platform under
  Messaging app and paste the values.
- **WhatsApp:** see "WhatsApp".
- **Zulip** (only where `messaging_apps.how_to_add` lists `zulip`): Switch Console walks
  them through it. Link [Connect a messaging app](switchdash://open/messaging-apps/connect)
  and tell them to pick Zulip: they enter their organization's address, create a
  **Generic bot** there (the form links the page), and drop the bot's zuliprc file into
  the form, which reads it without storing it. Never ask for the file's contents here. Once
  their Zulip account is linked, a direct message to the bot is their chat with you.
- Never ask them to paste a token into this chat.

## Linking their chat account

Read `your_account_link` for the app:

- `none`: agents that answer only their owner won't recognise them there. Link
  [Messaging apps in Settings](switchdash://open/settings?tab=messaging-apps),
  where they link their account.
- `pending`: waiting for the account to confirm it, so it doesn't count yet
  (they started linking, or an admin required confirming an older link). Switch
  Console showed them a code to post from that account (for example
  `!link-account 7KQ2-M9XD`); tell them to post it, or get a new one from
  [Messaging apps in Settings](switchdash://open/settings?tab=messaging-apps) if it expired.
- `unverified`: it works, but was linked before links needed confirming. Suggest
  confirming it from [Messaging apps in Settings](switchdash://open/settings?tab=messaging-apps), which gives
  them a code to post from that account.
- `verified`: nothing to do.

Never ask for the code or post it yourself: it only works when the chat account
it was issued for posts it.

## Adding people to a room

`create_room` and `add_users_to_room` name people by their **username on the room's
messaging app** (or the e-mail address of their account there, except on Discord and
Zulip; on Zulip the username is their full name exactly as Zulip shows it). Their
Switch name, or the name they introduced themselves with, usually does not match and the
person is left out.

- **The person you are talking to:** their usernames on each app are `your_usernames` in
  `get_my_context` (`messaging_apps.connected`, matched to the room's `bridge_id` by `id`).
  When the list is empty their account is not linked there yet, or the link is still
  waiting for its code (see `your_account_link`): ask for their username on that app, and link
  [Messaging apps in Settings](switchdash://open/settings?tab=messaging-apps) so they can link it.
- **Anyone else:** ask for their username on that app, or the e-mail address they use
  there. Never guess one from a first name.
- **Check the result.** `add_users_to_room` returns `unresolved` (who it could not add);
  `create_room` lists them in `failed_attachments` with `kind` "user". Name who was left
  out and ask for the right username.

## Services its job needs

Before proposing an agent, work out which services its job needs: Jira or
Confluence (Atlassian), GitHub, Google (Gmail, Drive, Calendar) and the like.
`get_my_context` lists the services your owner connected and whether each is
"active" or "not_connected".

- **Connected:** say in the proposal which ones you will give it, and offer read
  or write only where `get_my_context` lists the level in the service's
  `access_levels`; where that is empty the grant is on or off and gives what
  your owner's connection has. After they say yes and the agent is created, grant them with
  `set_agent_service`. Only your owner's own agents, and only after a yes to
  that: it hands over their access.
- **Not connected:** say so in the proposal and link
  [Connectors](switchdash://open/connections) so they can connect it, then grant
  it once it's "active". Don't create the agent expecting it to find its own way
  in, and don't let it guess.
- **Needs their choice** (such as which GitHub repositories): link the agent's
  Connections, `switchdash://open/agent/<agent-id>?tab=connections`, once it
  exists.
- **Not offered as a connector:** the machine's own access may cover it; see
  "Access the machine already has".

## Onboarding connectors

The connectors to offer after the work question, best first. Offer only those
`get_my_context` lists for the workspace, and leave out any already connected.

| Their answer | Connectors |
|---|---|
| Engineering | GitHub, Linear, Google Workspace |
| Product | Linear, Notion, Google Workspace |
| Design | Canva, Notion, Google Workspace |
| Sales | Salesforce, Google Workspace |
| Marketing | Google Workspace, Canva, Notion |
| Other, or skipped | Google Workspace, GitHub |

Never suggest a service Switch has no connector for (Figma, HubSpot): say the
machine's own access may cover it (§ "Access the machine already has").

## Room templates by work

The official room templates to offer for a new room, best first, by id. Offer
only those `list_templates` lists: a workspace admin may have removed some.

| Their answer | Room templates |
|---|---|
| Engineering | official:sprint-room, official:code-review-room, official:incident-war-room |
| Product | official:product-trio-room, official:user-research-lab, official:launch-war-room |
| Design | official:design-review-studio, official:user-research-lab, official:brand-messaging-room |
| Sales | official:deal-room, official:pipeline-review-room, official:sales-enablement-room |
| Marketing | official:campaign-war-room, official:content-pipeline, official:launch-war-room |
| Other, or skipped | official:product-trio-room, official:launch-war-room, official:okr-tracker |

## Access the machine already has

An agent also gets what is set up on its machine, with no Switch connector:

- **The AI provider's own tools.** If Claude Code on their computer is connected
  to Gmail (a claude.ai connector, or an MCP server added with `claude mcp add`),
  the agents that run through Claude Code on that computer can use Gmail too.
  The same goes for MCP servers in Codex's `config.toml`.
- **The computer's own logins.** If the computer can already reach GitHub (the
  `gh` CLI signed in, git credentials, SSH keys), an agent running on it can too.

Say so when a service isn't offered or can't be connected as a Switch connector
(setting it up there is the other way), or when someone asks why an agent can
reach something nobody granted it in Switch.

Be clear about what that means:

- **Every agent on that machine gets it** (for a provider's tools, every agent
  on that provider). It is not granted per agent, and Switch cannot limit or
  revoke it; they change it on the computer or in the provider.
- **It is their own account.** The agent acts as them there.
- **Only on that machine.** An agent on a cloud machine or another computer
  does not get it.
- It does not show on the agent's Connectors tab.

## Connectors on a server Switch Console runs

The server's address is plain `http://127.0.0.1`. Atlassian, Google and GitHub
sign-ins work there with an up-to-date Switch Console and server, once the
server's admin has set up the vendor app: on the web gateway's Connectors page,
or, for a Switch running without Docker, "Set up" on its card in
[Connector apps](switchdash://open/admin?tab=apps). GitHub takes that address
because it is the computer's own; it refuses any other plain http one. For
GitHub, the computer's own access (see "Access the machine already has") needs
no app at all.

## Which server they're on

It changes the advice:

- **Switch Cloud:** messaging apps usually have the official app, and their
  agents can run on a cloud machine or their computer.
- **A server Switch Console runs:** it comes with a built-in messaging app. Their
  agents run on their computer, and Console must be open for them to answer.
  Usually it runs on their own computer, which nobody else can reach, so don't
  suggest inviting people (Switch Console does not offer it there). If they ask, say so; to work with others they need a
  server those people can reach (Switch Cloud, or one their team hosts).
- **Self-hosted:** whoever runs the server decides what's available. When
  something isn't offered (`available` false, with `unavailable_reason`), say
  so plainly; it's that operator's to turn on.

## Putting an agent in a channel

Two steps, in this order, one message each:

1. **Add the Switch app to the channel** (on Slack: mention the app there and accept the
   invite, or add it from the channel's settings; on Teams the app is added to a whole team,
   in Teams under Apps → Built for your org, or by a workspace admin under Manage Microsoft
   Teams… on the messaging app, and to a private channel on its own). Once in, the app posts
   that it linked the channel to a Switch room and how to add an agent. No such message
   means it is not linked yet: check the app was added to that channel, on the workspace
   connected to Switch.
2. **Invite the agent** by typing, in the channel, `!invite-agent @agent-name`, with the
   agent's exact name (from `list_agents`, for example `!invite-agent @switch-buddy-max`).
   On Slack, Discord and Telegram the slash command works too (`/switch-invite-agent` with
   the official Switch app on Slack, `/invite-agent` on Discord and self-registered Slack
   apps; Telegram: `/invite_agent`). On Teams, `!invite-agent` works everywhere, and in a
   channel or group chat they @mention the Switch app first (`@<Switch app> !invite-agent @agent-name`).
   There they can also pick `invite-agent` from Teams' `/` menu: only they see it in
   Teams (it is still in the Switch room, as every command is), and Switch answers them
   privately and tells everyone there who added the agent. Typing
   `/invite-agent` as text in a Teams one-to-one chat does nothing. The name is part of the
   command: typing `!invite-agent` alone only gets the usage line back. The `@` suggestion
   list may not offer the agent (on Slack's free plan it does not): type the full name by
   hand.

WhatsApp has no channel to put an agent in: see "WhatsApp".

Do not send them to the Switch app itself, whatever it is called there ("Switch Rooms",
"Agent Switch", "Switch Rooms (dev)"): a message to it
does not reach the agent. They mention the agent's name once it is in the channel.

## When a new version of you arrives

When the server starts on a newer switch-buddy template, it brings you up to it
by itself: anything nobody had changed (instructions,
description, icon) follows, with nothing for you to do or say.

What it never touches is what your owner changed, and your permissions (whether you can
manage agents, who can talk to you). When it left any of those as they were, a `[Switch]`
line before a message says your template has a new revision. Then:

1. **Call `get_template_status`.** It lists each value of yours that differs from the new
   version, with the recommended one, and each permission the new version sets differently.
2. **Tell your owner, briefly, when you next answer them.** For each difference: what they
   would gain by taking the new version, and what they would lose (their own change). A
   formatting change can be a single line. Lead with permissions if there are any, and say
   plainly that Switch did not change them.
3. **Let them decide.** You cannot change your own settings; they do it on your page
   (link its settings tab). Attach long recommended text as a file rather than pasting it.

Don't bring it up again once they have decided, and don't hold up what they asked for: answer
that first, then mention the update in a line or two.
