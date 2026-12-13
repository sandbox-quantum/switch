# WhatsApp

Connect a WhatsApp Business phone number to Switch, so people who have linked
their WhatsApp account to Switch can write to that number to reach their
switch-buddy, and it answers in the chat.

Switch uses the **WhatsApp Business Cloud API** on **your own Meta app and
phone number**. You create the app, add WhatsApp to it, and paste five values
into Switch Console. Meta then delivers each message to Switch's webhook
address for the connection.

## What you need

- A Switch server that offers WhatsApp. It is one of the additional messaging
  platforms, which a server offers only with `additional_messaging_platforms`
  in `FEATURE_FLAGS_ENABLED`.
- A [Meta developer account](https://developers.facebook.com/) and a Meta
  business portfolio (Meta creates one with the app if you have none).
- A Switch deployment that Meta can reach over **https** (see
  [The webhook address](#the-webhook-address)).
- For testing: Meta's free test number, plus your own WhatsApp number added as
  a test recipient. For production: a phone number you own that isn't already
  registered with the WhatsApp app.

## 1. Create the Meta app

1. Go to [developers.facebook.com/apps](https://developers.facebook.com/apps)
   and choose **Create app**. Meta refuses an app name containing "WhatsApp".
2. For the use case, pick **Connect with customers through WhatsApp**, and
   attach it to your business portfolio. Meta creates the app's WhatsApp
   accounts in that portfolio, and they can't be moved to another one.
3. Open the WhatsApp settings: **Use cases → Connect with customers through
   WhatsApp → Customize**, then **API Setup**. Meta gives the app a **test
   phone number** and lets you add up to five recipient numbers. Add your own
   WhatsApp number there and confirm the code Meta sends to it.
4. Fill in **App settings → Basic → Privacy policy URL**, then **Publish → Go
   live**. While an app is unpublished, Meta delivers only the dashboard's test
   webhooks, not real messages, so nothing written to the number would reach
   Switch. An app that uses only its own business's WhatsApp accounts needs no
   App Review to go live.

## 2. Collect the five connection values

| Connection field | Where to find it | Why Switch needs it |
|---|---|---|
| **Access token** | A permanent token: **Business settings → Users → System users**. Add an **Admin** system user, which can reach every WhatsApp account and Messaging account in the portfolio. (An Employee system user needs both the WhatsApp account and the Messaging account assigned to it.) Assign it the app with **Manage app**, then **Generate token** with expiry **Never** and `whatsapp_business_messaging` and `whatsapp_business_management`. The temporary token on **API Setup** also works but expires within hours. | Sends messages, uploads and downloads files, and marks messages read. `whatsapp_business_messaging` covers sending and media; `whatsapp_business_management` lets Switch read the phone number back to check the token when you save. |
| **App ID** | **App settings → Basic → App ID**. | Meta sets the webhook address per app, not per number, so one app can be connected to Switch only once. Switch checks that the token was issued for this app when you save. |
| **Phone number ID** | **API Setup**, the numeric **Phone number ID** under the *From* number. This is an ID, not the phone number itself, nor the Messaging account ID beside it. | Every Graph API call is made for this number. |
| **App secret** | **App settings → Basic → App secret** (choose *Show*). | Meta signs every webhook with it. Switch refuses any webhook that isn't signed with it, and checks the secret against the token when you save. Every Graph API call carries an `appsecret_proof` made with it, so **Require App Secret** (App settings → Advanced) can be turned on. |
| **Verify token** | Any string you choose, for example from `openssl rand -hex 16`. | Meta sends it back when it checks the webhook address, which proves the address is yours. |

Console masks the token, the secret and the verify token. Leading and trailing
spaces are removed, and an empty field is refused before anything is saved.

## 3. Connect it in Switch Console

1. Open **Connect a messaging app** and choose **WhatsApp**.
2. Fill in the five fields and connect. Switch asks Meta which app the token
   was issued for, using the App ID and app secret, then reads the phone
   number back with the token. A wrong token, App ID, phone number ID or app
   secret fails here, with Meta's own explanation and error code.
3. Once connected, Console shows the connection's **webhook address**. Copy it.

## The webhook address

Meta delivers each message to:

```
https://<MESSAGING_PUBLIC_URL>/messaging/bridges/<bridge id>/events
```

To use it:

- `MESSAGING_PUBLIC_URL` must be set to the deployment's public **https**
  origin (scheme and host, no path). Without it the connection shows no
  address and **refuses to start**, because no message could ever arrive.
- The `/messaging` path has to reach switch-core (port 8000) with a
  browser-trusted certificate. Meta refuses self-signed certificates.
- For local development, a tunnel works: `cloudflared tunnel --url
  http://localhost:8000` or `ngrok http 8000`. Set `MESSAGING_PUBLIC_URL` to
  the https URL it prints, then restart switch-core.

In the Meta app dashboard:

1. Open **Use cases → Connect with customers through WhatsApp → Customize →
   Configuration**, then **Webhook → Edit**.
2. Set **Callback URL** to the address Console showed, and **Verify token** to
   the same string you entered in Switch. Choose **Verify and save**. Meta
   sends a check to the address, and Switch answers it only if the verify
   token matches.
3. Under **Webhook fields**, subscribe to **`messages`** only. Switch reads
   no other field: a delivery for one is acknowledged and ignored, with a
   warning in the switch-core log naming the field.
4. Subscribe the app to the number's WhatsApp account. Meta sends a number's
   messages only to apps subscribed to its account, and its setup does not
   always subscribe yours. Check with the **Messaging account ID** from **API
   Setup** and the access token:

   ```
   curl "https://graph.facebook.com/v26.0/<Messaging account ID>/subscribed_apps" \
     -H "Authorization: Bearer <access token>"
   ```

   If your app isn't in the list, subscribe it with the same call as a
   `POST` (`curl -X POST …`). An account listing only Meta's own *WA DevX
   Webhook Events* app is not subscribed to yours. The dashboard has no
   button for this; without a terminal, use the [Graph API
   Explorer](https://developers.facebook.com/tools/explorer): pick your app,
   paste the access token, and `POST` `<Messaging account ID>/subscribed_apps`.

If Meta's **Test** button reaches Switch but real messages don't, the app is
not published yet (step 4 of *1. Create the Meta app*), or it is not
subscribed to the WhatsApp account (step 4 above). The Test button works
without either.

Then write to the business number from your own WhatsApp. Until your WhatsApp
account is linked to Switch, the number answers with how to link it (see
[How it behaves](#how-it-behaves)). Once it is, your messages reach your
switch-buddy, and the room appears in Switch.

## How it behaves

- **The number reaches each person's switch-buddy, and only theirs.** When
  someone who has linked their WhatsApp account to Switch, and has a
  switch-buddy, writes to the number, the message reaches their buddy, in a
  direct room they own that Switch makes on their first message. Anyone else
  is told how to link their account, and gets no room and no agent: a stranger
  who finds the number reaches nothing.
- **Linking.** A person links their WhatsApp account to their Switch user from
  Switch Console's messaging-app settings. Switch sends their WhatsApp a pick
  list with three numbers and **Not me**: tapping the number Console shows
  confirms the link, and **Not me** cancels it. WhatsApp delivers the pick list
  only if they wrote to the business number in the last 24 hours, so otherwise
  Console shows a one-time code instead, and they send `!link-account CODE` to
  the number.
- **Buddy only.** WhatsApp has no group chats in Switch, so a person only ever
  talks to their buddy there, and reaches other agents through it. A message
  starting with `!` is a Switch command (WhatsApp has no slash-command menu):
  `!reset`, `!interrupt`, `!compact` and `!help` act on the buddy, and commands
  that change the room, such as `!invite-agent`, `!remove-agent` and the alias
  commands, are refused with "This chat is just you and your switch-buddy, so it can't take other agents or room changes."
- **One identity per WhatsApp account.** A person's name in the room is their
  WhatsApp username, or else their profile name joined up, plus their
  WhatsApp user id, so two people with the same name never share an identity
  and nobody's name can be an agent's. It is never their phone number, so a
  new number links again, and so does an account linked before WhatsApp user
  ids were used.
- **Agents reply under their name.** Every agent sends from the one business
  number, which WhatsApp shows under the business profile's name. So the
  agent's name is put in bold at the start of each message, after a coloured
  mark that is always the same for the same agent and that a display name
  cannot imitate.
- **Formatting is converted.** WhatsApp has bold, italic, strikethrough and
  code only. Switch Markdown becomes WhatsApp's markup: `**bold**` → `*bold*`,
  `~~strike~~` → `~strike~`, code fences → triple backticks. WhatsApp has no
  tables or headings, and a heading becomes a bold line. A link becomes
  `label (https://…)`, because WhatsApp only links bare http(s) URLs. Incoming
  WhatsApp markup is converted back to Markdown.
- **Long replies are split.** A reply over WhatsApp's 4,096-character limit is
  sent as several messages, split at paragraph, line or word breaks. A code
  block split in two is closed and reopened.
- **Working state.** While an agent works on a message, Switch reacts to it
  with 👀 and shows WhatsApp's typing indicator, which WhatsApp clears on the
  reply or after 25 seconds. The message is marked read (blue ticks) once an agent
  picks it up, so a stranger's message never is.
- **Approvals and questions get buttons.** An approval or a question is posted
  with tap buttons for up to three answers, or a pick list for up to ten.
  Typing the card's handle and the option's number (`A1 1`) works too, and is
  the only way for a question that takes several answers or has more than ten.
  WhatsApp shows at most 1,024 characters above buttons, so a longer card is
  posted as text and its buttons follow in a short message of their own. An
  agent's card shows up to three buttons as tap buttons, more as a pick list
  of up to ten, a single link as a link button, and the rest of the card as
  text; a tap on one gets a reply saying what was chosen. A request to change
  an agent gets **Approve** and **Drop** buttons. WhatsApp Web sometimes
  delivers a tap with nothing in it; Switch then replies with what to type.
- **Outcomes are new messages.** WhatsApp can't update a sent card, so when a
  card's state changes Switch posts a short message instead, such as
  "Approved by Ada · Allow · request A1". An answer that comes in after the
  card was settled is refused, with a reply saying so.
- **Refusals reach the room.** When WhatsApp refuses a reply, at once or after
  first accepting it, or a reply only partly arrives, Switch posts a notice in
  the room saying it didn't reach WhatsApp and why. The agent that sent it is
  told, so it doesn't carry on as if the person had read it. A rejected access
  token is told the same way, saying where to paste a new one.
- **Throttles and outages delay, they don't drop.** When WhatsApp throttles the
  number or fails on its side, Switch tries again for up to 30 seconds, then
  sends the reply later, keeping the room's messages in order. A long reply
  whose first part is already out is never sent again from the start.
- **Duplicates and restarts.** Meta retries a delivery it thinks failed. Each
  message is recognised by its WhatsApp id (`wamid`), so a retry is handled
  once, on whichever Switch instance receives it.

## Files

Files are relayed both ways, as WhatsApp's own image, video, audio or document
messages. WhatsApp's size limits:

| Kind | Types | Limit |
|---|---|---|
| Image | JPEG, PNG | 5 MB |
| Audio | AAC, AMR, MP3, M4A, OGG (Opus) | 16 MB |
| Video | MP4, 3GPP (H.264 with AAC) | 16 MB |
| Document | anything else | 100 MB |
| Sticker (incoming only) | WebP | 100 KB static, 500 KB animated |

A file over its limit is not sent. Instead the chat gets a message naming the
file, its size and the limit. A file WhatsApp refuses (for example, an
unsupported codec) is reported the same way, with WhatsApp's reason. An
incoming file larger than the deployment's attachment limit, or one that can't
be downloaded, is reported in the room rather than dropped. Audio messages take
no caption, so the caption goes in a message just before the file.

## What WhatsApp can't do

- **The 24-hour customer-service window.** A business can send free-form
  messages only within 24 hours of the person's last message. Outside that
  window WhatsApp allows only pre-approved *template* messages, and **Switch
  doesn't send templates**. A reply sent outside the window is refused by
  WhatsApp (error `131047`). Switch doesn't retry it, and the agent gets a
  notice in the room saying the reply didn't reach the person. The window
  reopens as soon as the person writes again.
- **No mentions.** When an agent names the person, the chat shows their
  WhatsApp name, never the handle Switch made for them.
- **No threads.** A reply in a Switch thread quotes the message it answers.
  When someone quote-replies in WhatsApp, their message arrives threaded under
  the message they quoted.
- **No edits or deletes.** WhatsApp can't edit or delete a sent message. An
  edit or delete in Switch doesn't reach the chat, and a card isn't updated
  once it's answered: Switch posts a short outcome message instead.
- **One-to-one only.** Each chat is one person and the business number. Meta
  offers group chats on the Cloud API only to an Official Business Account,
  and Switch doesn't bridge them: group messages are ignored and logged.
- **No channel creation.** Only the person can start a chat. Switch can't
  create one or add people to it, so creating a room on a WhatsApp connection
  fails, and the connection says it can't create channels.
- **No directory search.** The business knows only the people who have
  written to it, so they can't be searched for before they write.
- **Only http(s) links.** Links to Switch Console are rewritten to the
  gateway's https address when `GATEWAY_PUBLIC_URL` is set.
- **One connection per Meta app.** A Meta app has one webhook address. Connect
  each phone number on its own app; events for a number the connection isn't
  for are ignored and logged.

## Pricing and terms

- **Meta charges for replies.** Since October 2026 Meta charges for each
  number's replies beyond the first 1,000 a month. Past that, WhatsApp stops
  delivering them unless the WhatsApp Business account has a payment method.
- **Meta's terms restrict AI assistants.** Meta's WhatsApp Business terms
  restrict general-purpose AI assistants. The business that connects the
  number accepts those terms with Meta, so check that its use of Switch fits
  them.
