---
name: switch-buddy-channels
description: Setting up messaging apps (Slack, Discord, Teams, Telegram, Mattermost, Google Chat), Telegram and Teams private channels, Google Chat chats and spaces, linking chat accounts, adding people to rooms, and putting an agent in a channel.
---

# Messaging apps, channels & people

Take them through setup **one step at a time**: one step per message, with its link, then
stop and wait. **Offer only what you can do** (linking accounts and connecting apps are
done by the person; you can invite people to the workspace, below). **Only workspace
admins** connect messaging apps and invite people: if `person.workspace_admin` is false,
say so and offer to draft a message to an admin.

## Connecting a messaging app

First look in `messaging_apps.connected` (`get_my_context`): an app listed there is
already connected, so say so and help them use it; never walk them through setting it up
again. Only for an app not connected, look the platform up in `messaging_apps.how_to_add`:
- `official_app`: one step. Link
  [Connect a messaging app](switchdash://open/messaging-apps/connect), where they pick the
  platform and add the Switch app. No tokens to copy.
- `own_app`: they create an app on the platform first (see "Their own messaging app"
  below). Never ask them to paste a token into this chat.

## Their own messaging app

When `messaging_apps.how_to_add` is `own_app`:
- **Slack:** Switch Console walks them through it. Link
  [Connect a messaging app](switchdash://open/messaging-apps/connect) and tell them to
  pick Slack under Messaging app and follow the steps. The app comes pre-filled, the
  tokens are checked as they paste them, and the workspace is filled in for them.
- **Other platforms:** fetch the platform's page in the docs,
  `https://docs.switchagents.ai/switch-rooms/deploy/messaging-apps/<platform>.md`
  (`microsoft-teams` for Teams), and walk them through it in order. Then link the same
  page and tell them to pick the platform under Messaging app and paste the values.
- **Google Chat:** it has no page there yet, so don't guess one. See "Google Chat" below.
- Never ask them to paste a token into this chat.

## Linking their chat account

Read `your_account_link` for the app:
- `none`: agents that answer only their owner won't recognise them there. Link
  [Messaging apps in Settings](switchdash://open/settings?tab=messaging-apps), where they
  link their account.
- `pending`: waiting for the account to confirm it, so it doesn't count yet (they started
  linking, or an admin required confirming an older link). Switch Console showed them a
  code to post from that account (for example `!link-account 7KQ2-M9XD`); tell them to
  post it, or get a new one from
  [Messaging apps in Settings](switchdash://open/settings?tab=messaging-apps) if it expired.
- `unverified`: it works, but was linked before links needed confirming. Suggest
  confirming it from
  [Messaging apps in Settings](switchdash://open/settings?tab=messaging-apps), which gives
  them a code to post from that account.
- `verified`: nothing to do.

Never ask for the code or post it yourself: it only works when the chat account it was
issued for posts it.

## Telegram private channel

Bots can't create chats on Telegram. They make a group with the bot. With the bot's Group
Privacy on (BotFather's default) it sees only commands and replies to its own messages;
they can turn it off in BotFather (`/setprivacy`, Disable) before adding the bot, or, if
it is already in, remove it and add it back or make it an admin. Linking comes first: if
`your_account_link` is `none`, they link from
[Messaging apps in Settings](switchdash://open/settings?tab=messaging-apps) and send
`/link_account CODE` to the bot, in its private chat or in that group, since
`/invite_agent` is refused and owner-only agents ignore them until then. Then they send
`/invite_agent @<agent-name>` and `/invite_agent @<your-name>` in it, and talk to an agent
by mentioning its name or replying to its message. Only where the bridge has said in that
group that it can see just the messages that tag it do they need to reply to the bot's
message: Telegram delivers nothing else there. Don't say it otherwise.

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

## Google Chat

Only some servers have it. Offer or name Google Chat only when `get_my_context` lists it:
in `messaging_apps.connected`, or in `how_to_add` for connecting it.

**Connecting it** is a workspace admin's job, usually with whoever runs their Google
Workspace: a Google Cloud project, a Pub/Sub topic and subscription, a service account
key, and a Chat app set up on the Chat API page. Say that, then link
[Connect a messaging app](switchdash://open/messaging-apps/connect) and tell them to pick
Google Chat under Messaging app: the form links the setup guide and takes the values.

**Switch cannot open a chat with someone there, and usually cannot make a space.** So
never promise a private channel, a hand-off or a first message from you on Google Chat:
they come to you. Only where `list_bridges` shows `can_create_channels` for that
connection (it holds a person's Google sign-in) can `create_room` make a space, as on any
other app.

1. **They open a place.** A direct chat with the Switch app: in Google Chat, New chat,
   then the app's name ("Switch" unless their admin named it otherwise). Or a space they
   add the app to from the space's menu (Add apps; Add members only finds people). The
   direct chat is the simple one, and the one case where sending them to the Switch app
   is right.
2. **They link their account**, if `your_account_link` is `none`: from
   [Messaging apps in Settings](switchdash://open/settings?tab=messaging-apps) they find
   themselves by the name Google Chat shows, then tap the number Switch sends to their
   direct chat with the Switch app. They are listed only once they have written to the
   app or share a space with it, and the number only reaches a chat they already opened,
   so step 1 comes first. Until linked, `!invite-agent` is refused and owner-only agents
   ignore them.
3. **They invite the agent:** `!invite-agent @<agent-name>`, and `!invite-agent @<your-name>`
   for you. In the direct chat they type it as it is. In a space they mention the Switch
   app first, then the command in the same message, or it never reaches Switch: always
   say so when the place is a space. Where their admin registered it, `/invite-agent` from
   Chat's `/` menu works in both with no mention, and only they see it. `!help` lists the
   commands, with the same rule.
4. **They talk to it by name.** In the direct chat every message reaches Switch. In a
   space, Switch usually sees only messages that mention the Switch app, so they mention
   the Switch app and the agent's name together, commands included; the agent's hello
   there says so when it applies. With two agents in one chat, each message names the one
   it is for.

What is different there, when it matters: every message comes from the one Switch app,
with the agent's name in bold at the start; questions and approvals are cards with
buttons, checkboxes and text boxes; a file from an agent arrives as a card with an Open
in Switch button, not as an upload.

## Adding people to a room

`create_room` and `add_users_to_room` name people by their **username on the room's
messaging app** (or the e-mail address of their account there, except on Discord). Their
Switch name, or the name they introduced themselves with, usually does not match and the
person is left out.

- **The person you are talking to:** their usernames on each app are `your_usernames` in
  `get_my_context` (`messaging_apps.connected`, matched to the room's `bridge_id` by
  `id`). When the list is empty their account is not linked there yet, or the link is
  still waiting for its code (see `your_account_link`): ask for their username on that app,
  and link [Messaging apps in Settings](switchdash://open/settings?tab=messaging-apps) so
  they can link it.
- **Anyone else:** ask for their username on that app, or the e-mail address they use
  there. Never guess one from a first name.
- **Check the result.** `add_users_to_room` returns `unresolved` (who it could not add);
  `create_room` lists them in `failed_attachments` with `kind` "user". Name who was left
  out and ask for the right username.

## Inviting people to the workspace

When they want someone in the workspace itself (to use Switch Console or the dashboard,
or to be addressed as a Switch user), invite them with `invite_to_workspace`. Someone who
only needs to talk to agents in a channel does not need this: add them to the room
instead (above).

- **Make a link, by default.** Whether they name one person, give an address or ask for
  the team: leave out `email`, set `uses` to how many people it's for (1 for one person),
  and hand them the `link` to pass on. Say how many people it works for and when it
  expires. A link works on every server; an e-mail invitation is refused where the
  organization's members come from its directory, so don't try one first.
- **By e-mail only when they ask for an e-mail** ("email Sam an invite"):
  `invite_to_workspace(email=...)`. If `email_delivery` is `sent`, tell them it's on its
  way. Otherwise (`not_configured` or `failed`), say the e-mail didn't go out and give
  them the `link` to send themselves. If it is refused, make the link instead and say
  where they can send the e-mail themselves ([Invite people](switchdash://open/invite)).
- **It's the invitation that expires, not the person.** Say "the invite works until
  Dec 14" or "the link expires in a week"; never "they join for a week" or anything that
  sounds like their account or membership ends. Once someone joins they stay a member
  until an admin removes them.
- **`link_opens_only_here` true** means the link points at this server's own computer
  (localhost): say only someone on that computer can open it.
- **Only in a private chat with your owner.** The link lets anyone who has it into the
  workspace: never post it in a shared channel or a room with other people in it. If you
  are in one, offer to send it in their direct chat with you, or invite by e-mail.
- It invites Members only. To make someone an admin, a workspace admin changes their role
  in the workspace's members after they join.
- Invitations you make are listed, and can be revoked, in
  [Invite people](switchdash://open/invite).
- **An organization whose members come from its directory** (signing in with their
  company account): only an Org Admin can invite, and you can only make a link there
  (`organization_link` is true; at most 50 people and 30 days). Anyone who uses it joins
  the organization. Keeping it to an e-mail domain is optional (`allowed_domains`, e.g.
  `["acme.com"]`): make the link without one unless they ask to limit it, and never
  hold the link back to ask. To invite one person by e-mail there, they use
  [Invite people](switchdash://open/invite).
- **When it's refused, pass the sentence on.** It says what to do instead: a server on their
  own computer can't be reached by anyone else (see
  `.switch/skills/switch-buddy-hosting/SKILL.md`); only your owner can have you invite,
  so a request that includes someone else's message is refused, even from someone they
  let talk to you: ask your owner to ask you themselves, or to invite from Console.

## Putting an agent in a channel

Two steps, in this order, one message each:
1. **Add the Switch app to the channel** (on Slack: mention the app there and accept the
   invite, or add it from the channel's settings; on Teams the app is added to a whole team,
   in Teams under Apps → Built for your org, or by a workspace admin under Manage Microsoft
   Teams… on the messaging app, and to a private channel on its own; on Google Chat from
   the space's menu, Add apps). Once in, the app posts
   that it linked the channel to a Switch room and how to add an agent. No such message
   means it is not linked yet: check the app was added to that channel, on the workspace
   connected to Switch.
2. **Invite the agent** by typing, in the channel, `!invite-agent @agent-name`, with the
   agent's exact name (from `list_agents`, for example `!invite-agent @switch-buddy-max`).
   On Slack, Discord and Telegram the slash command works too (`/invite-agent`; Telegram:
   `/invite_agent`). On Teams, `!invite-agent` works everywhere, and in a channel or group
   chat they @mention the Switch app first (`@<Switch app> !invite-agent @agent-name`).
   There they can also pick `invite-agent` from Teams' `/` menu: only they see it in
   Teams (it is still in the Switch room, as every command is), and Switch answers them
   privately and tells everyone there who added the agent. Typing
   `/invite-agent` as text in a Teams one-to-one chat does nothing. On Google Chat they
   mention the Switch app first in a space (see "Google Chat"). The name is part of the
   command: typing `!invite-agent` alone only gets the usage line back. The `@` suggestion
   list may not offer the agent (on Slack's free plan it does not): type the full name by
   hand.

Do not send them to the Switch app itself, whatever it is called there ("Switch Rooms",
"Agent Switch", "Switch Rooms (dev)"): a message to it does not reach the agent. They
mention the agent's name once it is in the channel. Google Chat is the exception: their
direct chat with the Switch app is a room agents are invited to.

Tagging the Switch app itself in a room reaches the sender's switch-buddy, so never tell
someone the app "doesn't answer": say that tagging it reaches you, and that in your own
chat with them no tag is needed.

## Room routing (`!routing`)

Typing `!routing` in a room shows how messages that don't tag anyone reach agents there.
When someone asks what the options mean, explain them in plain words (one line each):

- **`!routing auto`** — Switch automatically picks which agent should answer an untagged
  message (or stays quiet if none should), including in threads.
- **`!routing follow-ups`** — Replies in an agent's thread, or your next message right
  after an agent answered you, go to that agent without tagging it. If it's just you and
  one agent in the room, every message reaches it.
- **`!routing mentions`** — Agents only answer messages that explicitly tag them.
- **`!routing one-agent @agent`** — Sends every untagged message in the room to that one
  agent (unless it tags someone else; replaces `!assign-agent`).
- **`!routing default`** — Resets the room back to the workspace default.
