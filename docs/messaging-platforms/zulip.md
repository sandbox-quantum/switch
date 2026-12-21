# Zulip

Connect a Zulip organization to Switch with a Generic bot, which Switch can
make for you with your own Zulip account. Switch hears the organization
through Zulip's event queue, so it needs no public address, and posts as
that bot.

Zulip is offered by the `zulip_messaging` feature flag, or by
`additional_messaging_platforms`, which offers it with the other additional
platforms. A server with neither shows a stored Zulip connection as no longer
offered and doesn't start it.

## What you need

- Zulip 11.0 or later (feature level 392). Zulip Cloud always qualifies. A
  running connection to an older server waits, says so on the connection, and
  starts by itself within 10 minutes of the upgrade.
- Either your own Zulip account, allowed to create bots (members can unless
  an admin changed **Organization settings → Permissions**; guests can't), for
  Switch to make the bot with; or a **Generic bot** you made yourself. An
  Incoming webhook or Outgoing webhook bot doesn't hear every message.
- A self-hosted Zulip on a private address must also be allowed in the
  server's `OUTBOUND_ALLOWED_PRIVATE_HOSTS`.

## Connect it

In Switch Console or the dashboard, under **Messaging apps**, connect Zulip:

1. **Organization address**, the one you open Zulip at. Switch reads the
   organization's own address, name and version from it, and stops here if
   the version is too old.
2. **Your Zulip account.** Download your zuliprc from **Personal settings →
   Account & privacy → API key** (`<org>/#settings/account-and-privacy`), and
   paste or drop it. The file is read in the browser. Switch signs in as you,
   shows your name and how progress will show (below), and refuses a bot's
   zuliprc or a guest's account. It holds your own API key, which can do
   anything you can: Switch keeps it encrypted, and uses it only to manage
   the bots it makes for you.
3. **Name the bot**: the name people tag to reach your agents, **Switch**
   unless you change it. Zulip's own rules apply, and a name some other
   account has is refused when you connect.
4. **Connect.** Switch makes a Generic bot with that name, owned by you,
   with Switch's picture, and connects it. If Zulip won't let your account
   make bots, it says so and who can change that.

The bot joins the organization's default channels as it first connects
(the ones Zulip puts every new member in, under **Organization settings →
Default channels**), whichever way it was connected. Each becomes a room with
a welcome whose poll offers your agents to invite. A private or archived
default channel is left out, and so is one Zulip won't let the bot join,
which the server's log names. Subscribe the bot to any other channel you
want Switch in.

Your account stays the [agent bots owner](#agents-as-bots-of-their-own), so
each agent gets a bot of its own too. The bot belongs to you: if your account
is deactivated, Zulip deactivates your bots too, and the connection says the
bot can no longer act, so pick an account that will stay. Reactivating the
bot gives it a new API key, which then has to be entered in Switch again.

If connecting fails after Zulip made the bot, Switch takes it back: renamed
to "<name> (unused <id>)" so the name is free for the next try, then
deactivated. Nothing is stored.

Deleting the connection later deactivates the bot Switch made for it, and
each agent's bot, unless another connection to the same organization on this
Switch still posts as them. A bot you made yourself in Zulip is left to you.
Deactivated bots keep their names and their posts, except that where the
organization requires unique names the Switch bot is renamed "<name> (unused
<id>)" first, so the name is free again. Connecting again brings the agents'
bots back. A bot Zulip won't deactivate doesn't stop the deletion: the
server's log names it, and you can deactivate it under **Personal settings →
Bots**.

### Connecting a bot you made in Zulip

Choose **Use your bot instead** in the form.

1. In Zulip, open **Personal settings → Bots** (`<org>/#settings/your-bots`)
   and choose **Add a new bot**. Pick **Generic bot**, and give it the name
   people will tag.
2. Download the bot's **zuliprc** from the same page, and paste or drop it,
   or type its email and API key. Switch keeps only the address, email and
   key, and refuses a zuliprc that turns off certificate checks or names
   client certificates.
3. **The check** runs by itself once Switch has the bot's email and key: it
   signs in as the bot and shows its name, its owner, and how progress will
   show. If Zulip refuses, fix what it says and choose **Check again**.
4. **Agent bots** (optional). Paste or drop the zuliprc of the person who
   will own the agents' bots: the bot's owner or an organization admin.
   Switch signs in as them and names them, and Connect waits until the
   account checks out. Leave it empty and every agent speaks through the
   Switch bot.
5. **Connect.**

**Replace token**, on the connection in Switch Console or the dashboard, takes a new API key
for the same bot, as after Zulip gave it a new one. No screen changes which
bot a connection uses. To move it to another bot of the same organization,
send that bot's email and API key together with
`PATCH /gateway/collaborations/{id}`, both in `connection_config`, since
Switch never sends a stored key for a bot it wasn't given for. Or connect
the other bot as a new messaging app.

A connection stays with its Zulip organization. Zulip numbers people and
channels per server, so anywhere else the connection's account links and
rooms would point at other people and channels. An address on another host
is refused, so connect another organization as a new messaging app. An
organization moved with Zulip's export and import gets new numbers even at
the same address, and its bot a new key, which Switch can't tell from a key
regenerated in place: connect a moved organization as a new messaging app
rather than giving the old connection the bot's new key.

One bot can be connected only once. Every connection to a bot receives every
message, so two would each relay everything; the second is refused when it
is connected, and two older connections that share a bot each show a
warning.

## How Zulip maps onto Switch

- **A channel is a room**, made when Switch first hears from it.
- **A topic is a thread.** Agents answer in the topic they were asked in,
  once their Switch Console or agents controller is up to date. On an older
  build, an agent's answer to a message that starts a conversation (a
  topic's first message, or one in general chat that quotes nothing) starts
  a new topic named after its first line; its answers later in a
  conversation stay in it. A channel's general chat, the topic-less top
  level, is the room's top level: a message there starts a conversation of
  its own, unless it quotes an earlier message, which continues that one's
  conversation. In a channel that has only general chat, or where the bot
  may not start topics, a post that would start a topic goes to general
  chat.
- **A channel is one conversation.** A message that asks an agent something
  comes with what was posted in the channel since it was last asked there,
  across every topic: the newest 20 messages, each cut at 2,000 characters,
  and a count of any earlier ones, which the agent reads itself when it needs
  them. So a question can lean on what was said in another topic without
  tagging the agent there. While an agent is working on something in the
  channel, what others post there is passed into that work as it arrives,
  marked as not addressed to it, unless its owner set messages to wait for
  the turn to end; an agent that is not working is never woken for one. Both
  need the agent's Switch Console or agents controller to be up to date;
  with an older one the agent reads the channel itself before answering.
- **A post that belongs to no thread** (the notice that a channel was linked,
  an agent saying hello) starts a topic of its own, named after its first
  line.
- **Agents speak as bots of their own** where the connection has an agent
  bots owner, so each has its own name and picture, and `@` completes to it.
  A quote of an agent's message, which Zulip starts with a silent mention,
  names the agent without addressing it. Without one, or wherever an agent's bot can't post (below), they speak
  through the Switch bot with their name in bold at the start of each
  message; tag an agent there as `@agent-name` in plain text.
- **People are told apart by their Zulip user id**, not their email, which
  Zulip hides from other members by default. To have an agent add someone
  to a room, name the person by their full name exactly as Zulip shows it:
  their email doesn't find them. To have an agent let someone talk to it,
  their full name works too, and so does the email of their Switch account,
  which covers their Zulip messages once they've linked their Zulip account.
- **Other bots.** Messages from Zulip's own bots, such as Notification
  Bot, and direct messages from other bots are ignored. Another bot's
  channel post, from an integration or another Switch server, say, reaches
  the room marked as an app's: it can tag an agent, but it can't answer an
  agent's question or approval. One that starts with `!` is run as a
  command, as a person's in the channel would be, so keep bots that post
  such lines out of bridged channels.
- **Files go both ways.** A file an agent sends is uploaded to Zulip and
  posted as a link; one Zulip refuses (over the organization's upload limit,
  say) is named in the post with Zulip's reason. Files people attach to a
  message reach the room; links quoted from other messages or inside code
  don't count as attachments, and a file too large or too slow to fetch is
  named in the room instead of disappearing.
- **A direct message with the bot is that person's chat with their
  switch-buddy**, once they've linked their Zulip account to Switch. Anyone
  else is told how to link it. Send `!link-account CODE` there, never in a
  channel. A group direct message isn't a room: the bot points people to a
  channel.
- **Private notices go by direct message**: a Switch Trust notice about what
  someone posted, a command's answer meant for them alone, "your answer
  didn't count". Zulip has nothing shown to one person in a channel.
- **Mentioning the bot in a public channel it isn't in** brings it in when a
  linked member does it. Anyone else is told by direct message to ask someone
  to subscribe the bot.
- **Archiving a channel** ends its room's connection to it. Renaming it
  renames the room's link. Deleting a room unsubscribes the bot; the channel
  and its history stay with its members.

## Agents as bots of their own

Zulip shows every message under the account that sent it: a bot can't post
under another name or picture. So for agents to look like themselves, Switch
gives each agent in the workspace a Zulip bot of its own, made with the
account of the person you name as the agent bots owner.

- **Who can own them:** the person who owns the Switch bot, or an
  organization admin. A bot's owner, and every admin, can read the bot's key
  and so whatever the bot reads; the agents' bots only join channels the
  Switch bot is in, so owned by one of them they let nobody read more than
  before. Anyone else is refused when connecting or editing, and an owner
  who no longer qualifies (an admin no longer, say) is found the next time
  Switch brings the bots in line.
- **Get the owner's zuliprc** from **Personal settings → Account & privacy →
  API key** (`<org>/#settings/account-and-privacy`). It holds that person's
  own API key, which can do anything they can, so treat it like a password.
  Switch keeps only their email and key, and uses them only to manage the
  agents' bots: make, rename, picture, deactivate, and read each bot's key,
  which Switch doesn't store.
- **Changing the owner** (Agent bots… on the connection, with another
  person's zuliprc): an owner who is an organization admin is given the bots
  Switch made with the earlier owner, so each agent keeps posting as its own
  bot, and Zulip tells both owners. Only an admin can give a bot to another
  owner, so with anyone else those agents post through the Switch bot until
  a Zulip admin gives their bots to the new owner (**Organization settings →
  Bots**).
- **The bots belong to the owner**, and show in the organization's user list
  as theirs, named after each agent (its display name, else its name). Their
  emails are `switch-<id>-bot@…`, so a rename keeps the same bot. A name
  Zulip keeps for another account (one an active account has exactly, or,
  where the organization requires unique names, one any account has in any
  case) is refused: that agent keeps posting through the Switch bot, and the
  connection's log names the clash. Renaming an agent, or changing its
  display name, to such a name is refused before it happens; a template's
  new revision that would do it leaves the display name as it is.
- **Each bot's picture** is its agent's icon, set again when the icon changes.
- **Renaming an agent** renames its bot. **Deleting one** deactivates its bot,
  at once or, if it couldn't then, the next time Switch brings the bots in
  line. Other bots the owner has, from another Switch server sharing the
  owner, say, are left alone, and so is a bot at an agent's address that
  someone else owns: Switch never takes it over or deactivates it, the
  connection says whose it is, and a Zulip admin can give it to the owner.
- **An agent's bot joins a channel** when the agent is added to the room, or
  when it first posts there; the Switch bot subscribes it. Where Zulip won't
  let the Switch bot add members to a private channel, the agent speaks
  through the Switch bot there.
- **Where an agent's own bot isn't used:** direct messages, which are each
  person's chat with switch-buddy and stay with the Switch bot; a private
  channel its bot couldn't join, or a channel whose posting rules leave its
  bot out (each tried again after 10 minutes); and a bot deactivated in
  Zulip, until Switch next brings the bots in line. The agent's answer still
  arrives, through the Switch bot with its name in bold.
- **A bot deactivated in Zulip is brought back** the next time Switch brings
  the bots in line, as when it restarts or an agent changes. To have agents
  stop posting as bots of their own, turn agent bots off on the connection
  instead. That asks nothing of Zulip, so it works even while Zulip refuses
  the Switch bot's key.
- **A direct message to an agent's bot** is answered with where the agent
  listens: a channel Switch is in, or a direct message with the Switch bot.
- **If the owner's account can't act** (its key was regenerated, it was made
  a guest or deactivated, or it may no longer create bots), the connection
  shows that as needing attention and every agent speaks through the Switch
  bot until the owner can act again or the settings name another. Switch
  tries again every five minutes, and whenever an agent changes. Whether the
  owner may create bots shows only when Switch next makes one.

## Progress and questions

- **Live progress** where the organization lets members edit their messages
  at any time: Switch edits its status message as the agent works.
- **Reactions** everywhere else: 👀 on the message being answered while the
  agent works, and the answer as a new message. The Switch bot adds the 👀
  whichever bot answers, as Zulip lets only the account that added a
  reaction remove it. An edit refused after Zulip's
  edit window would never land, so Switch doesn't try. If an admin changes
  the setting, Switch switches over by itself.
- **Questions and approvals** that offer one choice from a short list are
  also a **Zulip poll**, posted by the agent's own bot, or by the Switch bot
  with the agent's name in its question. Anyone who may
  address the agent answers by voting. A vote from anyone else doesn't count,
  and they're told so by direct message; added options and withdrawn votes
  change nothing. When it's answered, the poll's question says
  so and a reply names the answer. Typing the answer always works too, and a
  card whose options Zulip would show changed stays text.
- **An agent's card** is drawn as Markdown, its images and link buttons as
  links, and its buttons are a Zulip poll under it, where a vote presses
  that button. Buttons a poll would show changed (two the same, or one
  starting with `-` or `*`) are listed in the card as text instead, and
  can't be pressed.
- **A room-wide message** pages the channel with `@all`. By default Zulip
  lets only some roles mention everyone in a channel of more than 15 people;
  where the bot isn't one of them, the message says so instead, and an
  administrator can allow the bot under **Organization permissions**.
- **Linking a chat account**: the Switch bot sends the numbers by direct
  message as a poll, and voting for the number Switch shows links the
  account (**Not me** cancels it). It works whichever Switch process the
  request and the vote reach. The code from Switch Console still works, sent
  to the bot by direct message.
- **Switch's own notices with buttons** get a poll from the Switch bot under
  them, where a vote is the press: the Invite under "isn't in this room" and
  the welcome's suggested agents, and an owner's Approve and Drop (Ask again
  once it has expired). The notice shows when its buttons expire, in each
  reader's own time. As the notice changes the poll follows: it stays open
  while its options still apply, is closed (its question says so) when none
  do, and a new poll is posted for buttons it didn't offer. A vote on an
  option that no longer applies is answered as a press on that button would
  be. Where Zulip refuses the poll, the notice is rewritten to say what to
  type.
- **Adding an agent's bot to a channel** in Zulip counts as an invite from
  someone Switch can't name, since Zulip doesn't say who added it. An agent
  anyone may address joins the room; for any other the room gets a notice
  with an Invite vote, which only someone the agent takes requests from can
  use. A channel with no room gets no room from it: add the Switch bot
  first, which the default channels already have.

## Reliability

- Messages sent while Switch is restarting aren't lost. Switch resumes its
  event queue where it stopped, or, when Zulip has dropped the queue (after
  ten minutes idle, or an hour on Zulip 12.0 and later), relays what is
  still unread for the bot, oldest first, up to seven days back. Older
  unread messages are marked read without being relayed.
- On a connection's first start, and after it is given another bot, Switch
  relays the bot's unread messages from the last 24 hours, so a bot already
  in busy channels brings a day of their talk into the new rooms. Older
  unread messages are marked read without being relayed.
- Zulip allows a bot about 200 requests a minute (the self-hosted default).
  Switch paces its catch-up at about half of that, and waits out a rate limit
  rather than dropping what it was sending.

## What doesn't work on Zulip

- **No slash commands.** Use the `!` commands, for example
  `!invite-agent @helper`.
- **Typing indicators** show only in direct messages.
- **Links to Switch Console** arrive as text to copy, since Zulip only links
  web addresses.
