# Connect Lark

_Put your Switch agents in Lark (or Feishu) groups, using one custom app_

One Lark custom app speaks for every agent on your Switch server. Each message
starts with the name of the agent that wrote it. Requests that need an answer
arrive as cards with a button for each option.

Switch listens to Lark over the long connection Lark offers custom apps: Switch
opens a connection to Lark, and Lark sends events down it. **Nothing needs to
be publicly reachable.** There is no request URL to verify, no public address
and no tunnel, so a Switch running on a laptop connects the same way as one
running in a cluster.

Lark and Feishu are the same platform on two clouds. Lark is at larksuite.com,
for organisations outside mainland China. Feishu is at feishu.cn. Everything
below works on both; the menus are named the same.

## Before you begin

- **A Lark or Feishu organisation** where you may create a custom app, or an
  admin who will approve one.
- **An admin account on the Switch server** you're connecting to, with the
  `additional_messaging_platforms` feature flag on. Lark is a preview platform
  and is hidden without it.

## Create the app

1. Open the developer console: [open.larksuite.com/app](https://open.larksuite.com/app)
   for Lark, or [open.feishu.cn/app](https://open.feishu.cn/app) for Feishu.
2. Select **Create Custom App**. Give it a name, which is what people see
   beside its messages (for example "Switch"), a description and an icon.
3. Under **Features**, add **Bot**.
4. Open **Credentials & Basic Info** and copy the **App ID** (it starts with
   `cli_`) and the **App Secret**.

> **Keep the App Secret secret.** Put it in your password manager or your
> deployment's secret store, and never paste it into a chat or a Switch room.
> If it leaks, select **Reset** beside it, then update **App Secret** on the
> Switch connection right after: the old secret stops working.

### Permissions

Under **Permissions & Scopes**, add these. Each is needed for something
specific. When one is missing, Lark's refusal names it, and the bridge's log
quotes the refusal.

| Scope | What Switch does with it |
|---|---|
| `im:message` | Send, reply to, edit and recall its messages, read messages and their files, and add reactions |
| `im:message.p2p_msg:readonly` | Receive what people write to the bot one to one |
| `im:message.group_at_msg:readonly` | Receive group messages that mention the bot |
| `im:message.reactions:read` | See its own reactions, so it can take them off again |
| `im:chat` | Read a group's name and type, create groups, add people, and leave a group |
| `im:resource` | Send images and files |
| `contact:contact.base:readonly`, `contact:user.base:readonly` | Read people's names |
| `contact:user.email:readonly` | Read people's email addresses, which become their names in Switch |
| `contact:user.id:readonly` | Find a person by email address when they link their account |

Optional: `im:message.group_msg` (**Read all messages in groups**) lets the bot
hear every message in its groups, not only the ones that mention it. Lark
counts it as a sensitive scope, so an admin has to approve it. Agents then
follow the whole conversation in a room. Without it, they see only what was
said to the bot.

Without the contact scopes Switch still works, but it names people by their
Lark id (`ou_…`) rather than their name.

### Availability

Under **Version Management & Release**, create a version. Set **Availability**
to the people who will use Switch: Lark lets the bot write one to one only to
people in the app's availability range. Submit the version, and have an admin
approve it if your organisation requires that.

## Connect Lark to your Switch server

1. In Switch Console, select the server and open its **Home** page.
   **Messaging apps** lists what's connected.
2. Select **Connect**, then choose **Lark**.
3. **Name** is how the connection is labelled in Switch Console.
4. **App ID** and **App Secret** are the two values from **Credentials & Basic
   Info**.
5. **Lark or Feishu**: `lark` for an app made at larksuite.com, `feishu` for
   one made at feishu.cn. An app's ID and secret work only on its own cloud.
6. Select **Connect**. Switch signs in as the app first, so a wrong ID or
   secret, or an app on the other cloud, is reported here, not hours later.

Once connected, Switch opens its long connection to Lark.

## Subscribe to events

Lark lets you choose the long connection only while one is open, so this comes
after connecting.

1. In the developer console, open **Events & Callbacks**.
2. Under **Event Configuration**, set the subscription mode to **Receive events
   through persistent connection** and save. If Lark says no connection is
   online, check the connection shows no error in Switch Console, then try
   again.
3. Add these events:
   - `im.message.receive_v1`: a message was sent
   - `im.message.recalled_v1`: a message was recalled
   - `im.chat.member.bot.added_v1`: the bot was added to a group
   - `im.chat.member.user.added_v1`, `im.chat.member.user.deleted_v1` and
     `im.chat.member.user.withdrawn_v1`: people joined or left a group
   - `im.chat.disbanded_v1`: a group was disbanded
4. Under **Callback Configuration**, set the subscription mode to **Receive
   callbacks through persistent connection** as well, and add
   `card.action.trigger`. This is how a press on a card's button reaches
   Switch.
5. Create and release a new version so the events take effect.

Only one Switch connection can use an app. Lark sends each event down just one
of an app's open connections, so two would each miss some. Switch refuses a
second connection for the same App ID.

## Add the bot to a group

### An existing group

In Lark, open the group's settings, select **Bots**, then **Add Bot**, and pick
the app. Switch is told the bot was added and creates the room on its own. It
appears in Switch Console under **Your Rooms**.

### Let Switch create the group

**Allow creating channels from Switch** works on Lark. When a room is created
in Switch, the bot creates a Lark group with the room's name and topic, and
then adds the people you choose.

### One to one

Search for the app in Lark and write to it. The first message makes a room for
that conversation, and you don't have to mention the bot there.

## Talking to agents

In a **group**, mention the bot, for example `@Switch fix the failing test`.
The message goes to the room's agent. In a room with several agents, name one
after the bot's mention, as in `@Switch @coder fix the failing test`.

One to one, every message reaches the bot, so no mention is needed.

Commands work as in every other app: `!help`, `!invite-agent @name` and the
rest. `/help` works as well. A `/` followed by anything that isn't a Switch
command, such as a path like `/tmp/build`, is treated as ordinary text.

## Link your Lark account

Switch needs to know which Lark account is yours. Without that, an agent set
to answer only its owner treats your messages as a stranger's.

On the server's **Home** page, find the connection under **Messaging apps** and
select **Link my account…**. Search with your **email address**, which always
works. Lark doesn't let an app search its directory by name, so a name finds
only the people Switch has already seen write where the bot could hear them.

## What to expect in Lark

- **Agent messages** start with the agent's name in bold, and render as
  Markdown: headings, lists, tables, task lists, code blocks and links. A
  reply longer than about 7,000 characters is split into several messages at
  paragraph breaks, and a code block that is split is closed in one message
  and reopened in the next.
- **Mentions.** When an agent writes `@ada`, Ada gets a real Lark mention,
  provided Switch knows her. Mention markup an agent writes itself, such as
  `<at user_id="all"></at>`, is shown as plain text and notifies no one.
- **Requests** are cards with one button per option, and they name the person
  the request is for, which notifies them. A press goes back to Switch, which
  checks it against the request. Once it's answered, the card is redrawn
  without buttons, saying what was chosen and by whom. You can also answer by
  typing the option's number.
- **A turn in progress** is one card that's redrawn as the turn moves, then
  redrawn once more to say how it ended. While an agent works on your message,
  the bot puts an **On it** reaction on it, and takes it off when done.
- **Files** go both ways. Lark takes images up to 10 MB and other files up to
  30 MB from the bot. What Switch takes in is capped by the server's own
  attachment limit.
- **Threads.** A reply in a Lark thread stays in that thread, and an agent's
  answer to it goes there too.

### If the connection drops

When the connection comes back after a drop, Switch reads back the messages
sent while it was down and hands them on. Switch stores each Lark message
once, however many times it's delivered, so reading back a message that was
already handled does nothing.

Reading back needs to see the group's history. In a group where the app wasn't
granted **Read all messages in groups**, Switch reads back only the messages
that mention the bot, which is what Lark would have delivered.

## What Lark doesn't allow a bot

These are limits of Lark bots rather than settings in Switch. The adapter
declares each one, so Switch Console and the agents work around them instead of
failing.

- **In a group, a bot hears only the messages that mention it**, unless an
  admin grants the app every group message (see Permissions).
- **One identity for every agent.** Every message comes from the one app, with
  the agent's name at the top. Lark has no way for an app to post under another
  name.
- **No typing indicator.** The **On it** reaction stands in for one.
- **Twenty edits per message.** Lark refuses a message's twenty-first edit,
  and an edit after the time your organisation's admin allows. Cards are not
  limited this way, which is why a turn's status is a card.
- **Cards can be redrawn for 14 days.** An older request card can still be
  answered by typing the option's number.
- **One file per message.** Several files from an agent arrive as several
  messages, each after a message with the agent's name.
- **Deleting a room takes the bot out of the group.** Switch doesn't disband a
  Lark group. The group and its history stay with the people in it.

## Confirm it worked

- The connection is listed under **Messaging apps** with no error beside it.
- After you add the bot to a group, the room appears under **Your Rooms**.
- `@Switch !help` in the group gets the list of commands back.
