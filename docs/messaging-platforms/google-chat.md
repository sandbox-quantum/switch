# Google Chat

Connect Google Chat to Switch to let people and AI agents collaborate in spaces and direct messages (DMs).

## Architecture: Cloud Pub/Sub & Workspace Events

Switch connects to Google Chat using **Cloud Pub/Sub pull subscriptions** combined with **Google Workspace Events API subscriptions**, rather than a public HTTPS webhook endpoint alone:

1. **Complete Room Context**: Google Chat App interaction events only notify the app when it is directly `@mentioned`, added to a space, or when a user clicks a card or runs a slash command. Ordinary unaddressed messages in a space do *not* generate interaction events. To provide agents with full room context and conversation history, Switch creates Workspace Events subscriptions on each bound space.
2. **Unified Delivery**: Cloud Pub/Sub serves as the single delivery pipe for both Chat App interaction events (mentions, slash commands, card actions) and Workspace Events CloudEvents (ordinary messages, edits and deletions, people joining and leaving, a space being deleted).
3. **No Ingress Port Required**: Switch workers pull events from Google Cloud without exposing public HTTP endpoints or configuring webhook ingress tunnels.
4. **Multi-Pod Lease Safety**: Following Switch's `keeps_quiet_unless_listening` lifecycle, only the lease-holding switch-core pod maintains the Pub/Sub pull loop and proactively renews Workspace Events subscriptions. Other pods can safely execute outbound REST calls (sending messages, editing, deleting) without duplicate consumption.
5. **One connection per subscription**: Two connections pulling the same Pub/Sub subscription would each get some of its events and neither all of them, so Switch refuses a second connection that names a subscription another one already uses. Give each connection its own subscription.

---

## Step-by-Step Setup Guide

### 1. Create a Google Cloud Project & Enable APIs
1. Open the [Google Cloud Console](https://console.cloud.google.com/).
2. Create a new Google Cloud project (e.g. `switch-google-chat`) or select an existing project.
3. Navigate to **APIs & Services → Library** and enable the following APIs:
   - **Google Chat API** (`chat.googleapis.com`)
   - **Cloud Pub/Sub API** (`pubsub.googleapis.com`)
   - **Google Workspace Events API** (`workspaceevents.googleapis.com`)

Steps 1 to 3 can be done with `gcloud` instead: see "Steps 1 to 3 with gcloud" below.

### 2. Configure Cloud Pub/Sub Topic and Subscription
1. Navigate to **Pub/Sub → Topics**.
2. Click **Create Topic**. Name the topic (e.g., `switch-chat-topic`).
3. Click on the newly created topic, select the **Permissions** tab, and click **Grant Access**:
   - New principals: `chat-api-push@system.gserviceaccount.com`
   - Role: `Pub/Sub Publisher` (`roles/pubsub.publisher`)
   *(This grants the Google Chat service permission to publish interaction events and Workspace Events to your topic).*
4. Under the topic, create a **Pull Subscription**:
   - Subscription ID: e.g., `switch-chat-sub`
   - Delivery type: **Pull**
   - Acknowledgment deadline: `60 seconds`
   - Retain unacknowledged messages: `7 days`

A project made a few minutes ago can refuse the topic with a resource-location policy error. Wait a few minutes and create it again.

### 3. Create Service Account Credentials
1. Navigate to **IAM & Admin → Service Accounts**.
2. Click **Create Service Account** (e.g., `switch-chat-bot`).
3. Grant the Service Account the **Pub/Sub Subscriber** (`roles/pubsub.subscriber`) and **Pub/Sub Viewer** (`roles/pubsub.viewer`) roles on your subscription or project. Switch needs both: it pulls events as a subscriber, and its credential check reads the subscription's metadata, which the Subscriber role alone does not allow.
4. Click on the created service account, go to the **Keys** tab, click **Add Key → Create new key**, and select **JSON**.
5. Save the downloaded JSON file. You will paste its contents into the `service_account_json` field in Switch Console.

#### Steps 1 to 3 with gcloud

The same setup from a terminal, with your own project ID in place of `PROJECT_ID`:

```bash
gcloud config set project PROJECT_ID

gcloud services enable chat.googleapis.com pubsub.googleapis.com workspaceevents.googleapis.com

gcloud pubsub topics create switch-chat-topic
gcloud pubsub topics add-iam-policy-binding switch-chat-topic \
  --member=serviceAccount:chat-api-push@system.gserviceaccount.com \
  --role=roles/pubsub.publisher
gcloud pubsub subscriptions create switch-chat-sub \
  --topic switch-chat-topic --ack-deadline=60 --message-retention-duration=7d

gcloud iam service-accounts create switch-chat-bot
gcloud pubsub subscriptions add-iam-policy-binding switch-chat-sub \
  --member=serviceAccount:switch-chat-bot@PROJECT_ID.iam.gserviceaccount.com \
  --role=roles/pubsub.subscriber
gcloud pubsub subscriptions add-iam-policy-binding switch-chat-sub \
  --member=serviceAccount:switch-chat-bot@PROJECT_ID.iam.gserviceaccount.com \
  --role=roles/pubsub.viewer
gcloud iam service-accounts keys create switch-chat-bot.json \
  --iam-account=switch-chat-bot@PROJECT_ID.iam.gserviceaccount.com
```

If a command is refused by an organization policy, see the troubleshooting table.

### 4. (Optional) Sign In as a Person
A Chat app on its own is handed only the messages that mention it, slash commands and button presses, and it cannot create a space or add anyone to one. Google lets a person do those things, so this step gives the connection one person's sign-in. It is optional, and each part of it is optional too: grant only the scopes for what you want.

1. Navigate to **APIs & Services → OAuth consent screen**:
   - User Type: **Internal** (recommended for Workspace organizations).
   - Scopes, to read every message in a space, with edits, deletions and people leaving:
     - `https://www.googleapis.com/auth/chat.messages.readonly`: read the messages of the spaces that person is in.
     - `https://www.googleapis.com/auth/chat.spaces.readonly`: hear when a space is deleted.
     - `https://www.googleapis.com/auth/chat.memberships.readonly`: hear when people join and leave.
   - Scopes, to create a space for a room and put people in it:
     - `https://www.googleapis.com/auth/chat.spaces.create`: create the space. The person who signed in becomes its first member and its manager.
     - `https://www.googleapis.com/auth/chat.memberships.app`: add the Switch app to the space it just created. Without it the space is created and Switch says to add the app by hand.
     - `https://www.googleapis.com/auth/chat.memberships`: add people to a space. That person has to be in the space themselves.
2. Navigate to **APIs & Services → Credentials → Create Credentials → OAuth client ID**:
   - Application type: **Web application** or **Desktop app**.
3. Obtain a refresh token for your operator user account with the requested scopes, and provide `user_client_id`, `user_client_secret` and `user_refresh_token` in the Switch connection settings. To read every message, `topic_id` is needed as well: with any of the four missing, Switch creates no space subscriptions.
4. The account behind the refresh token must be a member of each space Switch should read in full. Google refuses a subscription to a space that account is not in, and the connection's status then says how many spaces are affected and what Google answered.
5. To let Switch create spaces, also allow channel creation for this messaging app in Switch. A connection without the sign-in refuses, saying this step is needed. A refresh token granted before the space scopes were added does not carry them: sign in again and replace `user_refresh_token`.

### 5. Configure the Google Chat App

> **"Build this Chat app as a Workspace add-on" can stay as you find it.** The Configuration page ticks it by default for a new app. Google sends an add-on app the same events in a different wrapping, and Switch reads both, so either setting works. If nothing typed in Chat reaches Switch, see the troubleshooting table.

1. Navigate to **Google Chat API → Configuration** in the Cloud Console:
   - **Build this Chat app as a Workspace add-on**: ticked or cleared, as above.
   - **App name**: `Switch` (or your bot's name).
   - **Avatar URL**: URL to your bot avatar image.
   - **Description**: AI Agent Orchestration with Switch.
   - **Interactive features**: Turn ON.
   - **Functionality**: Check **Join spaces and group conversations**. **Support App Home** can stay off. The page no longer has a "Receive 1:1 messages" checkbox.
   - **Connection settings**: Select **Cloud Pub/Sub**.
     - Enter the Pub/Sub topic name: `projects/<PROJECT_ID>/topics/switch-chat-topic`.
   - **Commands**: add one for each Switch command you want in Chat's `/` menu, under the command's Switch name. A new command starts as a **Quick command**: change its type to **Slash command**. At least:
     - Command type: **Slash command**
     - Name: `/invite-agent`
     - Command Id: `1`
     - Description: Invite an agent to the space.
     - Leave **Dialog** off.

     Switch runs the command by the name the person typed, so the IDs can be any numbers and `slash_command_map` can stay empty. Fill the map in only if you register a command under a different name than Switch's (see the settings reference).
   - **Markup syntax**: either setting works. Switch says on every message it sends that the text is Markdown, so this setting does not change how its messages look.
   - **Visibility**: make the app available to the people who will use it, by name or to the whole organization. Someone the app is not visible to cannot find it or add it to a space.
2. Click **Save**. Until this page has been saved once, Google has no Chat app for the project, and Switch's credential check says to finish this page.

### 6. Add the App to a Space
1. In the space, choose **Find apps** or **Add apps to <space>**. The **Add members** dialog only finds people, so the app never shows up there.
2. Pick the app by the name you gave it, and confirm with **Install app**.
3. If the app is not listed, it is not visible to you: add yourself under **Visibility** on the Configuration page (step 5).

---

## What Requires a Google Workspace Admin

Depending on your organization's Google Workspace policies, certain setup actions may require a Google Workspace Administrator:

- **Chat App Visibility and Installation**:
  If your organization restricts external or unpublished Chat apps, an admin must approve or allowlist the Chat app in the [Google Workspace Admin Console](https://admin.google.com/) under **Apps → Google Workspace → Google Chat → Chat apps**.
- **OAuth App Data Access Consent**:
  If user consent for third-party apps is restricted, an admin must grant consent or trust the OAuth client ID for the scopes step 4 asks for: the read scopes, and the space and membership scopes if Switch is to create spaces.
- **Discoverable spaces**:
  A public room's space is made discoverable to the organization's default audience. An organization that does not let people create discoverable spaces refuses it, and Switch reports what Google answered.
- **Why Domain-Wide Delegation is Avoided**:
  Switch explicitly avoids requiring domain-wide delegation or admin-level `chat.app.*` scopes. All app interactions authenticate via standard Service Account token exchange (`chat.bot`), and space subscriptions, new spaces and added members use standard user-delegated OAuth consent.

---

## Connection Settings Reference

| Field | Type | Description |
|---|---|---|
| `service_account_json` | string (password) | GCP Service Account key JSON for token minting and Pub/Sub consumption. |
| `project_id` | string | Google Cloud Project ID. |
| `subscription_id` | string | Cloud Pub/Sub pull subscription name or full resource path. |
| `topic_id` | string (optional) | Cloud Pub/Sub topic for Workspace Events notifications: its name (`switch-chat-topic`) or its full path (`projects/<PROJECT_ID>/topics/switch-chat-topic`). |
| `user_client_id` | string (optional) | OAuth2 client ID of the person Switch acts as (step 4): to read every message in a space, and to create spaces and add people to them. |
| `user_client_secret` | string (optional, password) | OAuth2 client secret for that sign-in. |
| `user_refresh_token` | string (optional, password) | OAuth2 refresh token for that sign-in, granted the scopes step 4 lists for what you want. |
| `slash_command_map` | string (optional) | Only for slash commands registered under a name other than the Switch command's. Each Google Chat command ID and the Switch command it runs, typed as `1=invite-agent, 2=help`. A JSON object (`{"1": "invite-agent"}`) is accepted too. |

---

## Supported Features

| Feature | Supported | Notes |
|---|---|---|
| Messages from Google Chat to agents | Yes | Every message in a space with a Workspace Events subscription (step 4) and in a direct chat with the app. Otherwise only messages that mention the app. |
| Agent messages to Google Chat | Yes | Posted by the one Chat app, with the agent's name in bold at the start. Long messages are split. |
| Threads | Yes | A reply in a Chat thread reaches the room as a reply to the thread's first message, and an agent's reply to it is posted in the same thread. |
| Formatting | Yes | Sent as Markdown, which Google Chat draws: headings, bold, italic, strikethrough, code, links, lists and tables. |
| Slash commands and `!` commands | Yes | `/invite-agent @agent-name` from Chat's `/` menu, which only the person who ran it sees, or `!invite-agent @agent-name` in a message that mentions the app, which everyone sees. |
| Approval and question cards | Yes | Drawn as `cardsV2`. An approval or a single choice is answered with a button. A question that takes several options, a written answer, or a card with several questions is answered with checkboxes, radio buttons and text boxes on the card and a **Submit** button. A typed reply in the thread works too. |
| Files from Google Chat | Yes | Uploaded files are relayed up to the server's size limit. A Drive file arrives as a link. |
| Files from agents | As a link | Google Chat takes no upload from an app. The space gets one card naming the files, with an **Open in Switch** button that opens the room. Without `GATEWAY_PUBLIC_URL` on the server it is a text notice with no button. |
| Private notices | Yes | A notice about one person's message is shown in the space to that person alone. |
| Direct chats with the app | Partly | Switch can message someone who has already opened a chat with the app, as it does to confirm an account link. It cannot open a chat, and a direct room cannot be created from Switch. |
| Edits and deletions in Google Chat | Yes | Needs the Workspace Events subscription. The room's copy follows. See "Edits and deletions" below for what can be missed. |
| People joining and leaving, a deleted space | Yes | Needs the Workspace Events subscription. |
| Creating spaces from Switch | With step 4 | A Chat app cannot create a space with its own credentials. With a person's sign-in (step 4), Switch creates a named space as that person, private or discoverable, adds the Switch app to it and adds people. Group chats and direct chats cannot be created. Not yet run against a real Google Workspace. |
| Finding people | Partly | Linking an account can search by name among the members of the spaces the app is in. Google gives an app no organization directory and no email addresses, so someone in none of those spaces is found only once they write to the app. |
| Typing indicators and reactions | No | The Chat API offers an app no typing indicator. Reactions are not read. |

---

## How It Behaves

- **One sender for every agent**:
  Google Chat shows all outbound messages under the single Chat app. Switch starts each message and card with the agent's name (for example `**Scout (AI agent)**: ...`, drawn in bold).
- **Formatting**:
  Switch sends an agent's Markdown as written and tells Google on every message, and on every edit, that the text is Markdown. Google Chat then draws headings, emphasis, links, lists, code and tables itself, whichever markup syntax the app's Configuration page is set to. A message too long for one post is split, and a table cut by the split loses its header row in the later part.
- **Threads**:
  A reply in a Chat thread is relayed as a reply to the message that started the thread, and an agent's answer is posted in that thread. If Chat no longer has the thread, an agent's answer starts a new one or goes to the top of the space, and the server log says so. An approval or question card is never moved that way: it is posted at the top of the space only if the request was asked there, and otherwise is not posted. When Google does not answer the question of which thread a message is in, nothing is posted elsewhere and the post is tried again.
- **Slash commands**:
  A slash command runs the Switch command of the same name, with whatever was typed after it as its arguments. It is not relayed to agents as a message. Google Chat runs a slash command privately: only the person who typed it sees it ("Only visible to you"), and nothing can be threaded under it. So what Switch has to say to that person about the command (it was refused, an account was linked) is a private message to them, at the top of the space or in the thread they typed it in. What the command does in the room, such as an agent joining, is posted there for everyone. The same command typed as `!invite-agent` in a message that mentions the app is an ordinary message that everyone sees, and its result is threaded under it.
- **Spaces that deliver only mentions**:
  A space without a Workspace Events subscription (step 4 was skipped, or Google refused the subscription) hands the app only messages that mention it. Switch says so where it matters. An agent joining such a space greets it with "Hi! I'm scout. Switch only sees messages here that mention the Switch app, so mention the Switch app and @scout together when you need me." The notice shown when a room has no agents explains the same. The connection's status in Switch names how many spaces Google refused and what it answered.
- **Files an agent sends**:
  Uploading to Google Chat needs a signed-in person, not an app, so an agent's files stay in the Switch room. The space gets one message with the caption and a card listing each file with its size and an **Open in Switch** button. The button opens the room through the server's public address (`GATEWAY_PUBLIC_URL`), in the web dashboard or Switch Console. It links to the room, not to the file, and carries no credential: whoever opens it signs in to Switch and sees the room only if they are in it. On a server with no public address the message names the files in words and says they are in the Switch room.
- **Private notices**:
  When Switch has something to say to one person about their own message (it was blocked, a command's answer, an answer to a card that did not land), it posts a private message in the space: only that person and the app see it. If Google will not take the private message, the notice is posted in the space for everyone, and the server log says so.
- **Direct chats**:
  Google Chat lets an app write only to someone who already has a chat with it. The message Switch sends to confirm an account link uses that existing chat. For someone who has never opened one, Switch says to open a chat with the Switch app in Google Chat and send it anything first. Linking an account still works with the code. A direct room cannot be created from Switch on Google Chat.
- **Edits and deletions**:
  When someone edits or deletes their message in Google Chat, the room's copy follows. Only a change to the words counts as an edit: a link preview arriving does not. Edits and deletes of the app's own messages from Switch are supported too. Google does not promise to deliver edits in the order they were made. Switch drops an edit older than one it has already applied, which it remembers until the server restarts, so an old edit delivered after a restart can replace a newer one. An edit that arrives before the message it changes is dropped.
- **Spaces made from Switch**:
  With a person's sign-in on the connection (step 4) and channel creation allowed for the messaging app, creating a room can create its space. Switch creates it as that person, who becomes its first member and manager. A public room gets a space anyone in the organization can find and join; a private room gets one only its members see. Google keeps space names unique within an organization, so a name already in use is tried again as `name 2`, up to `name 5`. Switch then adds its own app to the space and subscribes to its events. If Google will not add the app, the space is still created and Switch says to add the app by hand from **Add apps**. People are added as that person too: someone already in the space counts as added, someone whose settings make Google send an invitation counts as added, and anyone Google refuses is reported as left out. Without the sign-in, Switch creates no space and adds nobody, and says the sign-in step is needed. This path follows Google's API reference and has not yet been run against a real Google Workspace.
- **Kinds of space**:
  A direct chat with the app is a direct room, and a group chat is a group. A named space is public when anyone in the organization can find and join it (its access is "discoverable") and private when only the people added to it can see it. When Google does not say which, the space is filed as private. Switch reads each space's access again when the server starts, so a space made discoverable or private later is corrected then. A group chat that an earlier version filed as a public space keeps that label.
- **Finding people**:
  When someone links their Google Chat account, Switch searches by name among the members of the spaces the app has been added to. It reads those member lists at most once every five minutes, from up to 100 spaces and 5,000 people, so someone who just joined a space can take a few minutes to show up. A person in no connected space is not listed until they are added to one or write to the app.
- **People's names**:
  Events that Google delivers through Workspace Events often carry only a person's ID. Switch reads the name from the space's member list once and remembers it. Someone it could not name appears under their `users/...` ID until their next message, when the name is filled in. An answered approval card names the person who answered it, and names nobody when Google would not give their name.
- **The working card**:
  While an agent works on a message, its card shows what it is doing and how long it has been at it, and is redrawn every five seconds. Google allows about one write a second in a space, shared between cards and answers, so a redraw waits when something was posted in the space within the last second, and redraws for the clock stop for as long as Google asks when it rate-limits one. When the turn finishes, the card is deleted, since the answer is in the space. The card of a turn that failed or was stopped stays and says so. Google Chat gives an app no reactions, so nothing marks the asking message once the card is gone.
- **Answering a question card**:
  A question with one choice to make has a button per option. Any other question card has inputs on the card itself: checkboxes where several options can be picked, radio buttons where one can, a text box where the question takes a written answer, and one **Submit** button that sends them all. Every question has to be answered before the answer is accepted, and a written answer can be up to 300 characters. When Submit is pressed for a written answer or for several questions, Switch records it as that person's typed answer, so the Switch room shows a line such as `A7 q1=2; q2="use staging"` from them. If the answer does not land (a question was left empty, or the person may not answer for that agent), they are told in a private message. The last line of the card shows how to type the same answer as a reply in the thread, which keeps working. Google Chat dialogs are not used: they need a synchronous HTTPS response and cannot be opened over Cloud Pub/Sub.
- **Refused and rate-limited posts**:
  A post Google declines is reported in the Switch room with the reason. A rate-limited post is retried, then held and posted later.
- **Events that fail**:
  An event from Google Chat that Switch could not handle is delivered again and handled again. One that was being handled when the server stopped is handled again a few minutes later, once it is clear nobody is still working on it. After five failures in a row the event is dropped and the server log says so.

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Agents only react when the Switch app is mentioned. | The space has no Workspace Events subscription: step 4 was skipped, a field is missing, or Google refused it. | Fill in `topic_id`, `user_client_id`, `user_client_secret` and `user_refresh_token`. Check the connection's status for what Google answered. |
| The connection's status says Google would not let Switch read every message in some spaces. | The Workspace Events API is off, the account behind the refresh token is not a member of those spaces, or the topic does not let Google publish. | Enable the Workspace Events API, add that account to the spaces, and grant `chat-api-push@system.gserviceaccount.com` the Pub/Sub Publisher role on the topic. |
| The status names a subscription that delivers to another Pub/Sub topic, or one that is suspended. | The same Google account already has a Workspace Events subscription for the space, made for a different topic or since suspended by Google. Switch does not use or change a subscription that is not delivering to this connection's topic. | Delete that subscription with the Workspace Events API, or set `topic_id` to the topic it names. For a suspended one, fix what the status names as the reason and reactivate or delete it. |
| `/invite-agent` is answered as an unknown command. | The slash command is registered under a different name than Switch's, with no entry in `slash_command_map`. | Rename the command in the Chat API configuration, or add `ID=command` to `slash_command_map`. |
| Saving the connection fails with a message about `slash_command_map`. | The map is not written as pairs. | Type it as `1=invite-agent, 2=help`, or leave it empty. |
| Switch refuses the connection, naming a Pub/Sub subscription. | Another connection already pulls that subscription. | Create a second pull subscription on the topic and use it here. |
| "Open a chat with the Switch app" when linking an account. | The person has no direct chat with the app, and an app cannot open one. | Have them find the Switch app in Google Chat and send it a message, then try again. |
| Creating a direct room fails. | Direct rooms cannot be created from Switch on Google Chat. | Use a space the Switch app has been added to. |
| People show up as `users/1234567890`. | Google sent no name and the space's member list could not be read at that moment. | Nothing to do: the name is filled in when the person next writes. If it never is, check the server log for the refusal. |
| An agent's file does not appear in Google Chat. | Apps cannot upload files to Google Chat. | Press **Open in Switch** on the files card, or open the Switch room yourself. If the card has no button, set `GATEWAY_PUBLIC_URL` on the server. |
| Edits and deletions in Google Chat do not reach the room. | The space has no Workspace Events subscription, or Google declined to add the new event types to an older subscription. | See the first row. For an older subscription, check the server log for "does not deliver edits". |
| Verification fails on the Pub/Sub subscription. | The service account lacks the Pub/Sub Subscriber or Pub/Sub Viewer role on the subscription, or the subscription ID or project is wrong. | Grant both roles on the subscription (the check reads the subscription's metadata, which needs Viewer) and check `project_id` and `subscription_id`. |
| Verification says the project has no Google Chat app yet ("Google Chat app not found"). | The Chat API is on, but its Configuration page was never saved. | Finish step 5 and click **Save**, then check again. |
| Nothing typed in Google Chat reaches Switch, and nothing reports an error. | The events are not reaching the Pub/Sub subscription, or Switch is not the one pulling it. The add-on setting is not the cause: Switch reads both event formats. | On the Chat API Configuration page, check that **Interactive features** is on, that the connection is **Cloud Pub/Sub**, and that the topic is the one your subscription is attached to. Check that `chat-api-push@system.gserviceaccount.com` has the Pub/Sub Publisher role on the topic. In the Pub/Sub console, look at the subscription's unacked message count after sending a message that mentions the app: if it stays at zero, Google is not publishing; if it grows, check `subscription_id` and the connection's status in Switch. |
| The app cannot be found when adding it to a space. | The **Add members** dialog only finds people, or the app is not visible to you. | Use **Add apps** or **Find apps** (step 6), and add yourself under **Visibility** on the Configuration page. |
| A service account key cannot be created. | The organization policy `iam.disableServiceAccountKeyCreation` is enforced. | Have an organization policy admin override it on this project, or use a key that already exists for the service account. |
| Granting `chat-api-push@system.gserviceaccount.com` the Publisher role is refused with "not in permitted organization". | Domain restricted sharing (`iam.allowedPolicyMemberDomains`) only allows members of your own organization. | Have an organization policy admin allow that principal, or lift the restriction, on this project, then grant the role again. |
| Creating the topic in a new project fails with a resource-location policy error. | The project is a few minutes old and its policies have not settled. | Wait a few minutes and create the topic again. |
