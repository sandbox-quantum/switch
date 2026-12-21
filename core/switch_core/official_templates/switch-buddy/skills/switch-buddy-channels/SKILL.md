---
name: switch-buddy-channels
description: Setting up messaging apps (Slack, Discord, Teams, Telegram, Mattermost, WhatsApp, Zulip, Signal), Telegram and Teams private channels, WhatsApp's and Signal's chat with switch-buddy, Signal groups, linking chat accounts, adding people to rooms, and putting an agent in a channel.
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
- **Signal**, either way: see "Signal" below.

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
- **WhatsApp:** see "WhatsApp" below.
- **Zulip** (only where `messaging_apps.how_to_add` lists `zulip`): Switch Console walks
  them through it. Link [Connect a messaging app](switchdash://open/messaging-apps/connect)
  and tell them to pick Zulip: they enter their organization's address, create a
  **Generic bot** there (the form links the page), and drop the bot's zuliprc file into
  the form, which reads it without storing it. Never ask for the file's contents here. Once
  their Zulip account is linked, a direct message to the bot is their chat with you.
- **Signal:** see "Signal" below.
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

## Signal

Only where this Switch offers it: `messaging_apps.how_to_add` lists `signal`. Otherwise
don't bring it up; if they ask, turning it on is for whoever runs the server.

**It needs a Signal account kept for Switch**, never anyone's personal Signal: a spare
number on a phone the team keeps, or an account made on Signal Android without a phone
number. Switch receives every message sent to that account, leaves any group a linked
teammate didn't add it to, and greets people who write to it before linking. Say so before
they connect.

**Connecting it** is for a workspace admin, one step per message:
- `official_app`: link [Connect a messaging app](switchdash://open/messaging-apps/connect)
  and tell them to choose **Connect** beside Signal. A QR code appears: on the team's phone
  they open Signal → Settings → Linked devices → Link new device and scan it before the
  countdown ends. Switch then shows a six-digit code to send to Note to Self from that same
  phone. Until it arrives the connection drops every message sent to the account, and
  those messages are not delivered later.
- `own_app`: the workspace runs signal-cli itself. Fetch
  [the Signal guide](https://github.com/sandbox-quantum/switch/blob/main/docs/messaging-platforms/signal.md),
  walk them through "Connect your own daemon" in order, and link it so they can follow
  along. In short: link [Connect a messaging app](switchdash://open/messaging-apps/connect)
  and tell them to pick Signal; they enter the daemon's address and secret and choose
  **Check**, pick an account or link a new phone with the same QR code, connect, and send
  the code it shows to Note to Self from that phone. Never ask them to paste the secret into
  this chat.

**Their direct chat with the team's account is their chat with you, and only you.** It works
once their Signal account is linked: until then a message to the account gets back how to
link, and no room and no agent. They write to the account from their own Signal first, then
link from [Messaging apps in Settings](switchdash://open/settings?tab=messaging-apps).
Switch sends their Signal a poll of numbers, and they vote for the one Console shows;
otherwise Console shows a code, and they send `!link-account CODE` to the account. Once
linked, every message there reaches you with no mention, and `!reset`, `!interrupt`,
`!compact` and `!help` there act on you. `!invite-agent`, `!remove-agent` and aliases are
refused in that chat, as on WhatsApp.

**Groups are rooms**, unlike WhatsApp. Once their Signal account is linked, they add the
team's account to a Signal group, or invite it; the group becomes a room, and they send
`!invite-agent @<agent-name>` and `!invite-agent @<your-name>` there. Linking comes first:
Switch leaves a group that someone who isn't linked added it to.

What it can't do, so don't offer it:
- **Switch can't start a chat or a group, or add people to one.** They write to the account,
  or add it to a group, first.
- **No buttons.** A single choice of two to ten options is a Signal poll; anything else is
  answered by typing the numbers.
- **No phone numbers.** People show under their Signal profile name, never their number.

## Adding people to a room

`create_room` and `add_users_to_room` name people by their **username on the room's
messaging app** (or the e-mail address of their account there, except on Discord and
Zulip; on Zulip the username is their full name exactly as Zulip shows it). Their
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
  `switch-buddy-hosting`); only your owner can have you invite,
  so a request that includes someone else's message is refused, even from someone they
  let talk to you: ask your owner to ask you themselves, or to invite from Console.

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

WhatsApp has no channel to put an agent in: see "WhatsApp". On Signal, step 1 is a linked
teammate adding the team's Signal account to the group: see "Signal".

Do not send them to the Switch app itself, whatever it is called there ("Switch Rooms",
"Agent Switch", "Switch Rooms (dev)"): a message to it does not reach the agent. They
mention the agent's name once it is in the channel.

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
