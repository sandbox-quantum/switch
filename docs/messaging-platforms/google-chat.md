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

### 3. Create Service Account Credentials
1. Navigate to **IAM & Admin → Service Accounts**.
2. Click **Create Service Account** (e.g., `switch-chat-bot`).
3. Grant the Service Account the **Pub/Sub Subscriber** role (`roles/pubsub.subscriber`) on your project or subscription.
4. Click on the created service account, go to the **Keys** tab, click **Add Key → Create new key**, and select **JSON**.
5. Save the downloaded JSON file. You will paste its contents into the `service_account_json` field in Switch Console.

### 4. (Optional) Configure User OAuth for Workspace Events
Without this step a space delivers only messages that mention the Switch app, slash commands and button presses, and Switch never hears about edits, deletions or people leaving. To receive every message in a space:
1. Navigate to **APIs & Services → OAuth consent screen**:
   - User Type: **Internal** (recommended for Workspace organizations).
   - Scopes: Add `https://www.googleapis.com/auth/chat.messages.readonly`, `https://www.googleapis.com/auth/chat.spaces.readonly`, `https://www.googleapis.com/auth/chat.memberships.readonly`.
2. Navigate to **APIs & Services → Credentials → Create Credentials → OAuth client ID**:
   - Application type: **Web application** or **Desktop app**.
3. Obtain a refresh token for your operator user account with the requested scopes, and provide `user_client_id`, `user_client_secret`, `user_refresh_token` and `topic_id` in the Switch connection settings. All four are needed: with any of them missing, Switch creates no space subscriptions.
4. The account behind the refresh token must be a member of each space Switch should read in full. Google refuses a subscription to a space that account is not in, and the connection's status then says how many spaces are affected and what Google answered.

### 5. Configure the Google Chat App
1. Navigate to **Google Chat API → Configuration** in the Cloud Console:
   - **App name**: `Switch` (or your bot's name).
   - **Avatar URL**: URL to your bot avatar image.
   - **Description**: AI Agent Orchestration with Switch.
   - **Interactive features**: Turn ON.
   - **Functionality**:
     - Check **Receive 1:1 messages**.
     - Check **Join spaces and group conversations**.
   - **Connection settings**: Select **Cloud Pub/Sub**.
     - Enter the Pub/Sub topic name: `projects/<PROJECT_ID>/topics/switch-chat-topic`.
   - **Slash commands**: add one for each Switch command you want in Chat's `/` menu, under the command's Switch name. At least:
     - Command name: `/invite-agent`
     - Command ID: `1`
     - Description: Invite an agent to the space.
     - Leave **Opens a dialog** off.

     Switch runs the command by the name the person typed, so the IDs can be any numbers and `slash_command_map` can stay empty. Fill the map in only if you register a command under a different name than Switch's (see the settings reference).
2. Click **Save**.

---

## What Requires a Google Workspace Admin

Depending on your organization's Google Workspace policies, certain setup actions may require a Google Workspace Administrator:

- **Chat App Visibility and Installation**:
  If your organization restricts external or unpublished Chat apps, an admin must approve or allowlist the Chat app in the [Google Workspace Admin Console](https://admin.google.com/) under **Apps → Google Workspace → Google Chat → Chat apps**.
- **OAuth App Data Access Consent**:
  If user consent for third-party apps is restricted, an admin must grant consent or trust the OAuth client ID for the Workspace Events read scopes.
- **Why Domain-Wide Delegation is Avoided**:
  Switch explicitly avoids requiring domain-wide delegation or admin-level `chat.app.*` scopes. All app interactions authenticate via standard Service Account token exchange (`chat.bot`), and space subscription creation uses standard user-delegated OAuth consent.

---

## Connection Settings Reference

| Field | Type | Description |
|---|---|---|
| `service_account_json` | string (password) | GCP Service Account key JSON for token minting and Pub/Sub consumption. |
| `project_id` | string | Google Cloud Project ID. |
| `subscription_id` | string | Cloud Pub/Sub pull subscription name or full resource path. |
| `topic_id` | string (optional) | Cloud Pub/Sub topic for Workspace Events notifications: its name (`switch-chat-topic`) or its full path (`projects/<PROJECT_ID>/topics/switch-chat-topic`). |
| `user_client_id` | string (optional) | OAuth2 client ID for Workspace Events space subscriptions. |
| `user_client_secret` | string (optional, password) | OAuth2 client secret for Workspace Events space subscriptions. |
| `user_refresh_token` | string (optional, password) | OAuth2 refresh token for Workspace Events space subscriptions. |
| `slash_command_map` | string (optional) | Only for slash commands registered under a name other than the Switch command's. Each Google Chat command ID and the Switch command it runs, typed as `1=invite-agent, 2=help`. A JSON object (`{"1": "invite-agent"}`) is accepted too. |

---

## Supported Features

| Feature | Supported | Notes |
|---|---|---|
| Messages from Google Chat to agents | Yes | Every message in a space with a Workspace Events subscription (step 4) and in a direct chat with the app. Otherwise only messages that mention the app. |
| Agent messages to Google Chat | Yes | Posted by the one Chat app, with the agent's name in bold at the start. Long messages are split. |
| Threads | Yes | A reply in a Chat thread reaches the room as a reply to the thread's first message, and an agent's reply to it is posted in the same thread. |
| Formatting | Yes | Bold, italic, strikethrough, code, links and bullets. A heading becomes a bold line and a table a monospace block, because Chat has neither. A very wide or very long table keeps its rows as written, without its columns lined up. |
| Slash commands and `!` commands | Yes | `/invite-agent @agent-name` from Chat's `/` menu, or `!invite-agent @agent-name` in a message that mentions the app. |
| Approval and question cards | Yes | Drawn as `cardsV2` with buttons. Free-text answers are typed as a thread reply. |
| Files from Google Chat | Yes | Uploaded files are relayed up to the server's size limit. A Drive file arrives as a link. |
| Files from agents | No | The space gets one notice naming the files. They stay in the Switch room. |
| Private notices | Yes | A notice about one person's message is shown in the space to that person alone. |
| Direct chats with the app | Partly | Switch can message someone who has already opened a chat with the app, as it does to confirm an account link. It cannot open a chat, and a direct room cannot be created from Switch. |
| Edits and deletions in Google Chat | Yes | Needs the Workspace Events subscription. The room's copy follows. See "Edits and deletions" below for what can be missed. |
| People joining and leaving, a deleted space | Yes | Needs the Workspace Events subscription. |
| Creating spaces from Switch | No | A Chat app cannot create a space with app credentials. |
| Searching the directory | No | Would need admin scopes. People are known to Switch once they write in a connected space. |
| Typing indicators and reactions | No | The Chat API offers an app no typing indicator. Reactions are not read. |

---

## How It Behaves

- **One sender for every agent**:
  Google Chat shows all outbound messages under the single Chat app. Switch starts each message and card with the agent's name (for example `*Scout (AI agent)*: ...`).
- **Threads**:
  A reply in a Chat thread is relayed as a reply to the message that started the thread, and an agent's answer is posted in that thread. If Chat no longer has the thread, an agent's answer starts a new one or goes to the top of the space, and the server log says so. An approval or question card is never moved that way: it is posted at the top of the space only if the request was asked there, and otherwise is not posted. When Google does not answer the question of which thread a message is in, nothing is posted elsewhere and the post is tried again.
- **Slash commands**:
  A slash command runs the Switch command of the same name, with whatever was typed after it as its arguments. It is not relayed to agents as a message. A command Switch answers without a room, such as one that links an account, is answered only to the person who ran it.
- **Spaces that deliver only mentions**:
  A space without a Workspace Events subscription (step 4 was skipped, or Google refused the subscription) hands the app only messages that mention it. Switch says so where it matters. An agent joining such a space greets it with "Hi! I'm scout. Switch only sees messages here that mention the Switch app, so mention the Switch app and @scout together when you need me." The notice shown when a room has no agents explains the same. The connection's status in Switch names how many spaces Google refused and what it answered.
- **Files an agent sends**:
  Uploading to Google Chat needs a signed-in person, not an app. When an agent sends files, the space gets one message with the caption and the name and size of each file, saying they were not sent to Google Chat and are in the Switch room.
- **Private notices**:
  When Switch has something to say to one person about their own message (it was blocked, a command's answer, an answer to a card that did not land), it posts a private message in the space: only that person and the app see it. If Google will not take the private message, the notice is posted in the space for everyone, and the server log says so.
- **Direct chats**:
  Google Chat lets an app write only to someone who already has a chat with it. The message Switch sends to confirm an account link uses that existing chat. For someone who has never opened one, Switch says to open a chat with the Switch app in Google Chat and send it anything first. Linking an account still works with the code. A direct room cannot be created from Switch on Google Chat.
- **Edits and deletions**:
  When someone edits or deletes their message in Google Chat, the room's copy follows. Only a change to the words counts as an edit: a link preview arriving does not. Edits and deletes of the app's own messages from Switch are supported too. Google does not promise to deliver edits in the order they were made. Switch drops an edit older than one it has already applied, which it remembers until the server restarts, so an old edit delivered after a restart can replace a newer one. An edit that arrives before the message it changes is dropped.
- **People's names**:
  Events that Google delivers through Workspace Events often carry only a person's ID. Switch reads the name from the space's member list once and remembers it. Someone it could not name appears under their `users/...` ID until their next message, when the name is filled in.
- **Free-text questions**:
  Google Chat dialogs need a synchronous HTTPS response and cannot be opened over Cloud Pub/Sub, so a free-text question asks for a typed reply in the thread.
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
| An agent's file does not appear in Google Chat. | Apps cannot upload files to Google Chat. | Open the file in the Switch room. |
| Edits and deletions in Google Chat do not reach the room. | The space has no Workspace Events subscription, or Google declined to add the new event types to an older subscription. | See the first row. For an older subscription, check the server log for "does not deliver edits". |
| Verification fails on the Pub/Sub subscription. | The service account lacks the Pub/Sub Subscriber role, or the subscription ID or project is wrong. | Grant the role on the subscription and check `project_id` and `subscription_id`. |
