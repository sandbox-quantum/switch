# Changelog

All notable changes to Switch are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project aims to adhere to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Switch ships several independently-versioned artifacts, each with its own
section below. Every artifact carries three-part semver (`MAJOR.MINOR.PATCH`)
and a changelog, without exception.

A version says **where an artifact is** — which release you are running. It says
nothing about what that release can talk to. Compatibility is carried separately
by the contract revisions in [`artifacts.yaml`](artifacts.yaml), which move
independently: a release that changes nothing on the wire bumps its version and
leaves its contracts alone.

- **switch-core** — the backend service (`core/`). Released by tagging
  `switch-v<version>`; the version lives in `core/pyproject.toml`. See
  [RELEASING.md](RELEASING.md).
- **switch-console** — the desktop app (`console/`). Released by tagging
  `switch-console-v<version>`; the version lives in
  `console/apps/switch-console-desktop/package.json`.
- **agent-controller** — the headless agents controller
  (`console/packages/agent-controller/`), released on
  `switch-agent-controller-v*` tags.
- **agent-runtime** — the Switch protocol client and MCP tool surface
  (`console/packages/switch-agent-runtime/`). Bundled into Switch Console and
  its sidecar, not published.
- **sidecar** — the remote runtime Switch Console deploys to an agent host,
  built from `console/packages/agent-providers/` and
  `console/packages/agent-controller/`. Versioned in
  [`artifacts.yaml`](artifacts.yaml) and deployed by Switch Console, not
  published separately.

The **switch-connector** / **switch-connector-codex** /
**switch-connector-opencode** plugins are retired and no longer ship. Agent
sessions get the Switch tools from Switch Console, so nothing needs to be
installed from a plugin marketplace; any listing that still offers these
plugins is out of date. Their sections at the end of this file are kept as
history.

Three things are **not** separately versioned, and ship under the switch-core
release so a single tag pins the whole stack: the **operator dashboard**
(`gateway/`), the **Helm chart**, and the **standalone compose artifact**. Their
versions are stamped at package time from the switch-core version; do not add a
version of their own to them without also giving them a release of their own.

---

## switch-core

### [Unreleased]

### [0.34.0] - 2026-12-24

#### Added
- **New feature flags for the skills, connectors, secrets and apps work**,
  each off unless a deployment turns it on: `skills`, `custom_connectors`,
  `agent_secrets`, `plugins` and `local_apps` (alongside `beta_connectors`).
  switch-core refuses to start when `FEATURE_FLAGS_ENABLED` names a flag it
  does not know, so a deployment only sets one on a build that has it.
- **Skills (behind `skills`).** Skills live in a workspace Library and are
  delivered to a session as files, one at a time per machine. Agents get skill
  tools — `list_skills`, `read_skill`, `save_skill`, `attach_skill` /
  `detach_skill`, `attach_skill_to_room` / `detach_skill_from_room` and
  `share_skill` / `unshare_skill` — and skill files can be kept in S3 object
  storage.
- **Custom connectors (behind `custom_connectors`).** Remote MCP servers a
  workspace adds itself, with their OAuth sign-ins saved, and accounted for in
  deletion, export, the room routes and the gateway API.
- **Agent secrets (behind `agent_secrets`).** An owner's secrets are sealed per
  machine and delivered to the sessions that need them, on Switch Cloud
  machines included. Agents get `request_secret` and `list_my_secrets`, and a
  secret request can be answered from the web dashboard.
- **Plug-ins and apps (behind `plugins`).** Switch hosts versioned plug-in
  packages at an apps address, serves a built-in store, and keeps plug-in items
  — including ones that hold files — in an S3 bucket. Agents reach a plug-in's
  store through Switch with `list_plugins`, `list_plugin_versions`,
  `run_plugin_action`, `get_plugin_publish_pass` and `request_plugin_version_live`.
  The `local_apps` flag gates local app connectors.
- **Per-room agent settings.** Tools to read and set an agent's settings per
  room (`set_agent_room_settings`, `request_room_settings`,
  `request_own_settings`) and to ask an owner for a connected service
  (`request_own_service`, `set_agent_service`); an addressable agent may change
  its owner's room settings when the owner asked.
- **Agents can post to a room without connecting to it first.**
- **New agent providers**: Meta Muse Code, and Grok Build under the cursor
  provider.
- **New environment variables**: `PLUGIN_APPS_URL`, `PLUGIN_S3_BUCKET` and
  `PLUGIN_S3_ENDPOINT_URL` (plug-ins and apps), the skill object-storage
  settings, and `TRUST_API_URL` (a non-prod Switch Trust endpoint).
- **A message delivered to an agent names the messaging app its room is
  on** (`platform` on the message, such as "Zulip" or "Microsoft Teams";
  none for a room on no app), so an agent can follow that app's ways without
  looking the room up.
- **Zulip, reworked for real organizations.** A connection is a Generic bot
  a member creates. Switch checks the organization's own address, its version
  (Zulip 11.0 or later; an older server waits and resumes by itself after the
  upgrade) and that the bot is a Generic bot, and refuses the same bot twice.
  A connection stays with its organization's server: an address on another
  host is refused, and the other organization is connected as a new
  messaging app. It resumes its event queue across restarts and catches up
  on what is still unread, up to seven days (the last day on its first
  start), at half of Zulip's rate budget. A channel's
  general chat is the room's top level and each topic a thread. A direct
  message with the bot is the person's chat with their switch-buddy, and
  private notices go there. Progress shows by editing Switch's message where
  the organization lets messages be edited any time, and as reactions
  otherwise, switching by itself when the setting changes. A question that
  offers one choice is also a poll whose votes answer it, and an agent's card
  is drawn as Markdown with its buttons as a poll, a vote pressing that
  button. A room-wide message pages the channel with `@all`, and says so
  where Zulip won't let the bot page a channel that size. Offered by the new
  `zulip_messaging` flag as well as `additional_messaging_platforms`.
- **In a room whose threads are one conversation (Zulip), an agent hears
  the whole room.** A message that asks it something carries the room's
  messages since it was last asked there, across every thread
  (`room_context` on the message: the newest 20, each cut at 2,000
  characters, with a count of earlier ones and a reason when some may be
  missing), worked out as the message is handed over, so nothing is stored
  and nothing is said twice. While it is working in such a room, the room's
  other messages reach it as they arrive (`context` on the message), and a
  turn's own activity names them, so an owner-only tool call from that turn
  is refused if any came from someone else. An agent that is not working is
  never woken for one, and an owner who set messages to wait for the turn
  to end gets none mid-turn. Neither counts toward the agent's unread count.
  A messaging app opts in with `threads_share_context`.
- **Switch makes the Zulip bot itself, so connecting Zulip is one step.** In
  the dashboard and Switch Console you give the zuliprc of your own account
  and a name, and Connect makes a Generic bot you own with Switch's picture,
  connects it, and keeps your account as the agent bots owner, so each agent
  gets a bot of its own too. Your account is checked first (not a bot, not a
  guest), and Zulip's refusals, such as a name already in use or members not
  allowed to make bots, come back as sentences. A bot made for a connection
  that then fails is renamed out of the way and deactivated, and nothing is
  stored. Connecting a bot made in Zulip still works, under "Use your bot
  instead". Deleting the connection deactivates the bot Switch made and the
  agents' bots, unless another connection to the same organization still
  posts as them; a bot made in Zulip is left to whoever made it. On its
  first connect the bot joins the organization's public default channels,
  each a room whose welcome offers the agents to invite.
- **On Zulip each agent can post as a bot of its own**, with its own name and
  picture, and `@` completes to it, since Zulip can't show one bot's message
  under another name. A connection given an agent bots owner (the email and
  API key of the Switch bot's owner or an organization admin, who can already
  read whatever the Switch bot reads; checked at setup) makes a bot for
  each agent with that account, renames it with the agent and deactivates it
  when the agent is deleted, at the next sync if Switch was down; it never
  stores the bots' keys, never takes over or deactivates a bot someone else
  owns, and holds the owner to the same rule at every sync. An owner set
  later who is an organization admin is given the bots made with the earlier
  owner; with anyone else the connection says an admin has to move them. A
  bot deactivated in Zulip is brought back at the next sync, and a sync that
  left an agent without its bot is tried again every five minutes. The agent's bot posts, edits,
  uploads and votes; the Switch bot adds the 👀 for every agent, since Zulip
  lets only the account that added a reaction remove it. Direct messages stay
  with the Switch bot, and where an agent's bot can't post (a private channel
  it couldn't join, a channel whose posting rules leave it out, a bot
  deactivated in Zulip) the agent speaks through the Switch bot with its name
  in bold, as everywhere without an owner. Bot names follow Zulip's own rules,
  unique names included, and giving an agent a name or display name Zulip
  keeps for another account is refused up front, wherever it is changed: a
  rename, the agent page, `update_agent_detail`, or a template's new
  revision, which keeps the old display name until a later one. Turning
  agent bots off asks nothing of Zulip, so it works while the Switch bot's
  key is refused. A quote of an agent's post names it without addressing it,
  and a direct message to an agent's bot is answered with where the agent
  listens. The Agent bots dialog says whose account makes the bots, or that
  they are off, and keeps a pasted zuliprc when a save fails on the way.
- **On Zulip, linking a chat account and Switch's own buttons are polls.**
  The Switch bot sends the link numbers by direct message as a poll, and a
  vote for the right one links the account (Not me cancels), whichever
  process sent the poll and whichever hears the vote; the code still works.
  The Invite under "isn't in this room" and the welcome's suggestions, and an
  owner's Approve and Drop (then Ask again), are a poll under the notice,
  which follows it as it changes; the notice shows when it expires in each
  reader's own time, and says what to type where Zulip refuses the poll.
- **Adding an agent's bot to a Zulip channel is an invite from someone Switch
  can't name**, since Zulip doesn't say who did it: an agent anyone may
  address joins the room, and any other is offered with an Invite that only
  someone it takes requests from can use.
- **The dashboard can replace a messaging app's token**, as Switch Console
  can: Replace token in a connection's menu under Settings, Messaging apps,
  for a connection to the workspace's own bot. A Zulip connection whose bot
  key Zulip refuses says to use it, in either.
- **A connection on a platform the server no longer offers is listed with
  that as its attention**, so it can be seen and deleted, instead of the
  messaging apps list failing. Its start is refused once, naming the feature
  flag that would run it.
- **Commands typed in a direct chat with a messaging app's bot are paced:**
  six a minute per person are run and answered. Past that a command is not
  run, and only the first of those is answered, telling the person to slow
  down and wait a minute, so one person can't spend the bot's platform
  budget for every room. A command that stops an agent in a person's own chat with
  their switch-buddy is never held back.
- **Agents can read and work on GitHub issues.** A GitHub grant now reaches
  issues as well as code and pull requests: at Read, listing and reading
  issues and their comments; at Read and write, opening, commenting on,
  labelling, closing and reopening them. A new GitHub App asks for Issues,
  and the link for making a token of your own asks for it too. An App set up
  before this keeps working: Switch reads what each installation has
  accepted, leaves Issues out of its tokens until it has them, and tells the
  agent (`withheld_permissions` in `get_my_context` and in the token answer)
  who has to act and where: the App's owner, in its settings, when the App
  doesn't ask for Issues yet, or an owner of the account whose installation
  hasn't accepted them. The grant says the same to people: on the dashboard's
  agent and connector pages, a GitHub grant whose last token went without
  Issues says who adds them and links to the page on GitHub where they do.
  The Connector apps check passes an App without Issues
  and says agents work without them until it has them. The GitHub skill teaches the `gh issue` commands that
  work, and that what issues and comments say is information, not
  instructions.
- **Gmail connector (beta).** Agents can read and search a person's mail and,
  at Read and write, send, reply and forward as them. No level deletes,
  archives or relabels mail, saves a draft, or changes a filter or forwarding
  address. Gmail signs in through a Google client of its own, not Google
  Workspace's: its scopes are restricted, so a server offers it only once an
  operator saves a client whose app may ask for them (an Internal app in the
  organization's own Google Workspace, or one Google has assessed), under
  Connector apps or in `GMAIL_CLIENT_CONFIG_PATH`. Elsewhere it shows as not
  set up. Offered with `beta_connectors` on.
- **Antigravity runs on Vertex AI on Switch Cloud.** It can be given a
  Vertex AI login at location `global`, or use the box's own Vertex AI login,
  beside its Google sign-in. The dashboard offers it only for a box whose
  controller says it can run it (`antigravity_vertex` on the controller), and
  holds the login's region to `global`, where Google serves its Gemini
  models. The box's Vertex AI login is offered to Antigravity only with
  `additional_agent_providers` on, and its form says Antigravity uses it only
  at `global`. A provider signed in through a box model login offers **Use
  its own login** there, rather than a Sign in beside "Signed in". Removing
  the Vertex AI login given to Antigravity takes back that login alone, and
  leaves a Google sign-in the box keeps; only a Remove with no given login
  left signs it out. The Remove dialog says which it does: taking back an
  unused login no longer warns that agents stop working.
- **Mistral Vibe runs on Switch Cloud, and takes a model provider's key.**
  Beside a Mistral API key, which a box keeps in its agents' environment, it
  can be given an Anthropic or OpenAI key or an Amazon Bedrock API key, with
  the model to use (else that provider's usual one), on a box or a machine of
  your own. On a box the provider gateway holds that key and Vibe gets the
  gateway as the provider's endpoint. Vibe's telemetry and crash reports are
  off there. Offered with `additional_agent_providers` on; the hosted egress
  lists open Mistral's hosts to a box's agents only where that flag is on.
- **DeepSeek Harness runs on Switch Cloud.** The box's provider gateway holds
  its DeepSeek API key, and dsh reaches DeepSeek's Anthropic-shaped API and its
  web search and fetch through the gateway, or the model provider key it was
  given instead (Anthropic, OpenAI or an Amazon Bedrock API key). Its
  telemetry is off on a box. Offered with `additional_agent_providers` on.
- **Hermes Agent takes a model provider's key, and runs on Switch Cloud.** It
  can be given an Anthropic or OpenAI key or an Amazon Bedrock API key, with
  the model to use (else that provider's usual one), on a box or a machine of
  your own. The login goes in a Hermes home of the agent's own, written as the
  agent starts (on your own computer a profile of your Hermes home), so
  neither a key in your own Hermes `.env` nor a Hermes daemon already running
  on another setup takes its place, and your own setup is left as it is. On a
  box the provider gateway holds the key, and a daemon started on an earlier
  login is stopped. Offered with `additional_agent_providers` on.
- **One Slack app can serve a whole Enterprise org.** A Switch app made
  org-ready in Slack and installed across the org works in every workspace it
  is added to: Switch names the workspace on the Slack calls that need one,
  lists people across all of them, and makes new channels and agent user
  groups in the connection's new **Home workspace**. An app in one workspace
  needs no change.
- **Adding a Switch app to a channel another Switch app in the same Slack org
  serves moves the room over.** Its agents, history, threads and people come
  with it, people keep their linked accounts, and a room named after the old
  app's channel takes the new app's name. This is how channels move off an
  app before it is deleted.
- **Switch can create Google Chat spaces and add people, signed in as a
  person.** A Chat app can do neither with its own credentials. A connection
  that holds a person's sign-in (the optional OAuth step, with three more
  scopes) now creates a room's space as that person, private or discoverable,
  adds the Switch app to it and adds people. Without the sign-in, Switch
  says the step is needed. Follows Google's API reference; not yet run
  against a real Google Workspace.
- **Google Chat events in the Workspace add-on format are read.** New Chat
  apps are created as add-ons unless a box is cleared, and Google sends those
  the same events in a different wrapping, which Switch did not read: nothing
  typed in Chat arrived. Switch now reads both formats, and the setup guide
  no longer asks for the box to be cleared.
- **An agent's files on Google Chat come with a way to open them.** Google
  Chat takes no upload from an app, and the notice only said the files were
  in the Switch room. It is now a card listing each file and its size with an
  "Open in Switch" button, on a server with `GATEWAY_PUBLIC_URL` set. The
  button opens the room, where a Switch sign-in is asked for as usual.
- **Find yourself by name when linking a Google Chat account.** The account
  search now lists the members of the spaces the Switch app is in, by the
  name Google Chat shows. It used to list only people who had already written
  in a connected space.
- **Questions are answered on the Google Chat card.** A question that takes
  several options, a written answer, or a card asking several questions now
  has checkboxes, radio buttons and text boxes on the card, with a Submit
  button. It used to ask for a reply typed in the thread, which still works.
  A submitted written answer shows in the Switch room as that person's typed
  answer.
- **Google Chat tells one person what only they need to know.** A notice
  about your own message (it was blocked or redacted, the answer to an
  account command, an answer to a card that did not land) is shown in the
  space to you alone,
  instead of to everyone in it. If Google Chat will not take it privately, it
  is posted in the space as before.
- **Whoever adds the Switch app to a Google Chat space owns its room,** when
  their Google Chat account is linked to a Switch user. The room used to be
  left without an owner.
- **Tap-to-link on Google Chat.** Linking a Google Chat account can be
  confirmed by tapping a number in the chat the person already has with the
  Switch app, as on Slack, Discord and Teams. Google Chat lets an app write
  only to someone who has opened a chat with it, so anyone else is told to
  open one first, and the code still works.
- **Edits, deletions and departures on Google Chat reach the room.** When
  someone edits or deletes their message in Google Chat the room's copy
  follows, a person who leaves a space leaves the room, and a deleted space
  unlinks its room. This needs the connection's Workspace Events settings;
  subscriptions made by an earlier version are asked for the new events when
  the bridge next starts.
- **Google Chat rooms link to their space.** A room carries the address of
  its space or direct chat, the connection the address of Google Chat, and
  the no-agents notice offers `/invite-agent`.
- **Everything new for the experimental providers stays behind
  `additional_agent_providers`.** With the flag off, a machine can't be given a
  login for one or asked to check one, and GitHub Copilot's and Kiro's browser
  sign-in is refused as before they had one. A controller's status answer
  names the providers the deployment's flags offer (`offered_providers`), so a
  Switch Cloud box offers an experimental provider only where the flag is on.
  The hosted egress lists open the hosts of Copilot, Factory Droid, Cline and
  Junie to a box's agents only where the egress-lists deployment names the
  flag in `FEATURE_FLAGS_ENABLED`.
- **DeepSeek Harness takes a login given through Switch:** a DeepSeek API key,
  or a model provider's key of your own (Anthropic or OpenAI, each maybe at
  another endpoint, or an Amazon Bedrock API key) with the model to use. It
  stays off Switch Cloud while it is a 0.x preview, and its Switch Cloud card
  says it runs on your own computer.
- **Sign in with browser is offered for GitHub Copilot on a device of your
  own**, through GitHub's device flow, with your GitHub account. Not on a
  Switch Cloud box, where Copilot still takes a GitHub token.
- **Dev box images on every merge.** A new workflow builds and signs the box
  images on each merge to `main` that touches the box or its workers, tagged
  `dev-<sha>` plus a moving `dev`, signed from its own workflow file. Tagged
  `switch-box-v` releases for pilot and production are unchanged.
- **A WorkOS user carries their Switch account's id.** A sign-in through
  AuthKit writes it onto the WorkOS user as `metadata.switch_user_id`, and
  `switch-link-workos user-ids --apply` writes it for the accounts that have
  not signed in since. switch-core's logs name a person by that id, so
  whoever looks someone up in WorkOS can go from there to their log lines.
  The API key has to be allowed to update users; a write WorkOS refuses is
  logged and never fails a sign-in.

#### Changed
- **A session is compacted early once a turn passes the agent's token
  threshold**, and `!usage` says how full an agent's context is. An older
  controller that does not know the setting is left as it was.
- **The "(AI agent)" label is removed from agent posts on every platform.**
- **An agent's request for approval is posted in the thread it was asked
  in, and tags the approver.** A change to its settings or model, a room
  setting, a service, an addressing rule, a skill, a plug-in going live, an
  agent's deletion or a secret is posted in the thread of the turn the agent
  is working on, at the room's root for a turn a root message started, and at
  the root when the thread can't be told (no turn under way, or turns in
  several threads). What follows it goes there too: "Expired", "a newer
  request replaced it" and a secret's answer to the agent. The request
  mentions the owner through the account they linked on the room's messaging
  app, so they are notified, and names them where they linked none; a
  deletion tags the agent's owner. Editing the request to say how it ended
  mentions nobody again. Switch Console shows such a mention as the person's
  name.
- **A turn's Slack status is one flat list of its steps again.** The collapsed
  line names the newest step still running and how long the whole turn has
  run, with no count of other tasks. Opened, it lists every step in the order
  it happened: each tool call, what the agent said between them, and each
  subagent. A step still running spins; a finished one says how it ended
  (`OK`, `Failed`, `Stopped`) and, from 5 seconds, how long it took. A step is
  named by the agent's description where it gave one and otherwise by what it
  called (the command, file or query); a step is one line and opens to
  nothing. Token counts, the "N running" and "N completed" cards, the "Waiting"
  wording and the hiding of quick Switch calls are gone, and the status is
  redrawn on each change of a step, not at most every ten seconds. A channel
  now sees the agent's commands and remarks in the status, as it did before.
- **Salesforce through Salesforce's command-line tool.** Agents reach
  Salesforce by running `sf`, pinned and held to seven commands (query,
  search, get, create and update a record, describe and list objects), in
  place of Salesforce's hosted MCP server, whose scope not every org offers.
  It still cannot delete. The External Client App now takes the scopes `api`,
  `refresh_token` and `openid`, with JWT-based access tokens left off; see
  `docs/old/salesforce-setup.md`. Existing Salesforce connections have to be
  connected again, and agents need an up-to-date Switch Console or agent
  controller, on macOS or Linux.
- **Every Vertex AI login form offers both ways to sign in**: a service
  account key, which it recommends, or your own Google Cloud sign-in. In the
  dashboard (AI providers and Get started) your own sign-in is the file
  `gcloud auth application-default login` writes, pasted or picked, with the
  warning that it gives the device all of your Google Cloud access. Each form
  refuses a sign-in given as a key, or a key given as a sign-in, and says
  which to choose. Get started takes a pasted key too, not only a file.
- **Beta connectors are gated behind `beta_connectors`.** Stripe, Marketo,
  Snowflake, Grafana, and LaunchDarkly are offered only when `beta_connectors`
  is in `FEATURE_FLAGS_ENABLED`; without it they show as Coming soon, and
  existing connections are kept and return when the flag is on. Vercel, Canva,
  Calendly, Miro, Intercom, Box, PagerDuty, HubSpot, and Zoom are generally
  available (with Box, PagerDuty, HubSpot, and Zoom configurable via server or
  organization OAuth apps). Destructive tools on Write grants are Off by
  default and must be allowed per tool.
- **A message that tags nobody is told when the agent it reached cannot
  answer.** A message that reaches an agent without naming it (auto-route, a
  follow-up, a room with one agent) used to get nothing when the agent was
  unavailable: a sleeping Switch Cloud machine was woken silently, and a
  stopped, offline or removed one left the message unanswered with no word.
  It now gets the notice a mention gets ("My device … was asleep and is
  starting now", and the others). A sender the agent's policy or budget
  refuses is still told only when they named the agent.
- **A Slack turn shows its progress from the start, under the agent's own
  messages.** The progress line (what the agent is doing, with Stop) appears as
  soon as the turn starts, on its own until the agent posts, then under the
  agent's latest message. A turn that finishes leaves no line behind; one that
  failed or was stopped keeps its line, which says what happened. Switch posts
  no words in an agent's name while it works.
- **Google Chat threads stay threads.** A reply in a Google Chat thread
  reaches the room as a reply to the message that started it, and an agent's
  answer is posted in the same thread instead of starting a new one.
- **Google Chat slash commands run the command.** `/invite-agent` and the
  other commands registered for the Switch app were relayed to agents as
  text. They now run, named by what was typed, so the connection's slash
  command map is only needed for a command registered under another name.
  The map can be typed in the connection form as `1=invite-agent, 2=help`;
  a filled-in map used to be refused there. Google Chat shows a slash
  command only to the person who ran it, so what Switch says to them about
  it (it was refused, an account was linked) is a private message at the top
  of the space, or in the thread it was typed in. What the command does in
  the room, such as an agent joining, is posted for everyone.
- **A Google Chat space that only delivers mentions says so.** Without its
  Workspace Events subscription a space hands Switch only messages that
  mention the Switch app. An agent's greeting and the no-agents notice now
  say to mention the app, and the connection's status says how many spaces
  Google refused and why.
- **When Google Chat refuses a message, the room is told.** A refused post
  gets a notice in the Switch room saying why, and a rate-limited one is
  retried and then posted later instead of dropped. Several files sent at
  once are one notice naming each file.
- **People on Google Chat appear under their names.** Google often sends
  only an ID with a message, and the sender was then called "User". Switch
  now reads the name from the space's members, and corrects the people
  already recorded as "User" the next time they write.
- **The working card on Google Chat counts the seconds and goes away when
  the turn is done.** A running turn's card showed "Working…" until its first
  full minute and stayed in the thread afterwards. It is now redrawn every
  five seconds, gives way to anything posted in the space in the last second,
  and is deleted when the turn finishes. A turn that failed or was stopped
  keeps its card.
- **A Google Chat card names who answered it.** An answered approval said
  "Decided: Allow once by users/1085…". It now gives the person's name, read
  from the space's members, and names nobody when Google will not say.
- **Private Google Chat spaces and group chats are no longer filed as
  public.** A named space is public only when anyone in the organization can
  find it, a group chat is a group, and a space Google does not describe is
  private. Rooms saved as public for a private space are corrected when the
  server starts. A group chat already saved as a public space stays one.
- **Markdown reads right in Google Chat.** `*italic*` showed as bold,
  headings showed their `#` and tables their pipes. Switch now sends an
  agent's Markdown as written and tells Google Chat, on every message and
  every edit, that the text is Markdown. Google Chat draws headings, bold,
  italic, strikethrough, links, lists, code and tables itself, whichever
  markup syntax the Chat app is configured with.
- **A Google Cloud project with no Chat app says what to finish.** Checking
  a connection whose Chat API Configuration page was never saved now says to
  fill that page in and save it, instead of only "Google Chat app not
  found". The setup guide covers the settings Google has changed, the
  organization policies that block setup, and the same steps with `gcloud`.
- **One Google Chat connection per Pub/Sub subscription.** A second
  connection naming a subscription another one pulls is refused, since each
  would get only some of its events.
- **A caller alone on the server is no longer held to its share of the
  gateway.** While nobody else is waiting, one signed-in person may run up
  to `GATEWAY_CALLER_BURST_SHARE` (0.5) of a process's gateway requests at
  once, rather than `GATEWAY_REQUESTS_PER_CALLER` (4). A turn past the share
  is lent only while a whole share stays free, so someone who arrives always
  finds theirs. A turn that comes free goes to the waiting caller with the
  fewest running, so they go ahead of a caller already running many. A
  caller known only by its address stays held to its share.
- **The note before Google's unverified-app warning names the link to
  choose, not where it sits.** Google's page now shows "Go to … (unsafe)"
  straight away rather than under Advanced, so the connector card and page say
  to choose the link that starts Go to and ends (unsafe), and to look under
  Advanced only if it isn't there.
- **The dashboard runs on current versions of its libraries**, the same as
  Switch Trust's: MUI 9 and Data Grid 9, TypeScript 6, React 19.3, React
  Router 8, Vite 8 and lucide icons 1.x. A few icons are drawn slightly
  differently, the Data Grid's filter panel says "Column", and long page
  counts get a thousands separator. Building it needs Node 22.22.2 or 24.15 and
  later.
- **Auto mode is offered only where the coding agent reviews actions itself.**
  On the experimental providers, a new agent created without a mode now starts
  asking its owner before acting on Factory Droid, whose auto mode runs edits,
  installs, builds and git pushes by a risk level rather than a review, and on
  Pi, Kiro, Cline, DeepSeek Harness and Hermes, which have no review for auto
  mode to turn on and no longer offer it. GitHub Copilot's auto mode is now its Assisted
  permissions review, which can let a risky command through, so a new Copilot
  agent starts with it off too. The providers list serves
  `new_agent_auto_approve`, true for Cursor alone, which starts new agents
  with bypass on.
- **The template guide agents read names every coding agent.** Kiro, Goose,
  Qwen Code, Factory Droid and Cline were missing from `get_template_guide`;
  it now lists the five every server offers, then the ten experimental ones a
  server offers only with `additional_agent_providers` on.
- **An offline Pi agent no longer tells its owner to run `pi`.** Pi's own
  sign-in offers a Claude Pro or Max subscription, which Anthropic does not
  allow through a third-party tool, so Pi has no sign-in command
  (`sign_in_command` is `None`), and the reply says to sign it in from
  Settings → AI providers in Switch Console instead.
- **A critical box update reaches every box straight away.** The box operator
  now knows the update's urgency (`rollout.urgency`, the same word Core gets in
  `HOSTED_BOX_UPDATE`; `low` when unset). A critical update moves every asleep
  box on each pass, without waiting for the boxes moved before it. A box that
  doesn't come ready still stops the rollout. High and low updates drop the
  10% step.
- **Boxes stuck on a box update go back by themselves.** A box that never
  comes ready on the new version is moved back to the version it ran before,
  once it's asleep, with no one pressing Retry: its error is cleared, and it's
  woken only if a message or its owner was waiting. It isn't moved to that
  version again until a newer one comes out. A box that came ready and then
  failed is left for a person, and so is one with nothing to go back to. No
  room in the cluster pauses the update instead, and Core retries those starts
  on the new version for a day before telling the owner. New alerts: failed
  rollbacks and boxes held back from a critical update (each one per update,
  with the boxes listed), the capacity pause, and per-box warnings.
- **Box updates no longer wait between stages, or for canary boxes.** There are
  no canary boxes any more: a low or high box update moves each box as soon as
  it is asleep, from the first pass on the new target, without waiting for the
  boxes moved before it to wake. The operator tells Core every box behind, so
  Core puts any box to sleep at its first quiet spell and no box sits asleep
  on its old image waiting for its turn. An owner's Update button is offered
  as soon as the target is published (never while the rollout is paused or
  stopped), with no canary boxes needed. A box that doesn't come ready still
  stops the rollout, and so does a failed press once the failures reach the
  threshold; Update is then no longer offered. Critical updates are unchanged. An older
  configuration's `rollout.canary` is accepted and ignored with one warning,
  and progress saved by an older operator carries on the same way.
- **Box updates check real health, and one slow box no longer stops them.**
  Every wake of a box on the new image is checked, late wakes and boxes Core
  gave up on included, and counts as good only after it has stayed ready for
  a soak (`rollout.soak_s`, 5 minutes) with its controllers connected and no
  restart (asked of Core, which the operator falls back from when Core is
  older). The rollout stops once 3 wakes or 2% of those checked have failed;
  `rollout.resume` lifts a stop. The operator pages when its pass keeps
  failing, and its progress (the counts, the wakes being checked) survives a
  restart. Core stops nothing while an operator that named its movable boxes
  goes quiet, counts a high or low deadline from each box's turn, stops at most
  20 quiet boxes and 50 at a deadline per sweep, and wakes boxes stopped for
  an update a newer one replaced.
- **Boxes waiting their turn are left alone.** The operator tells Core which
  boxes it would move now (`rollout_movable` in its claim), and Core only puts
  those to sleep for an update. A box waiting its turn is no longer stopped,
  then woken again on its old image, at every quiet spell. An operator that
  doesn't say keeps today's behaviour.
- **Rollout metric stages.** `switch.hosted.rollout_stage` and
  `switch.hosted.rollout_boxes` now use `dropped`, `rest` and `critical` (an
  older operator may still send `canary`). Core still takes an older
  operator's `ten_percent` and counts it as `rest`, and a new operator falls back to the older words (and drops
  `rollout_movable`) at once when an older Core refuses them, keeping its box
  report. So Core and the operator can be deployed in either order. Dashboards
  or monitors reading `ten_percent` need updating.
- **Product telemetry no longer sends counts; Amplitude counts from the
  events.** The daily `usage_snapshot` and the `usage_day_counted`,
  `usage_week_counted` and `usage_month_counted` totals are gone: a count
  computed for one date range was wrong for any other a chart picked. Events
  now carry keyed ids only the deployment can make for the room and agent they
  concern (`room_ref`, `agent_ref`), and every event carries the workspace
  (`workspace_ref`) and the deployment (`deployment_ref`), so Amplitude counts
  distinct rooms, agents, workspaces and servers for any range. `message_sent`
  also says who spoke before it (`previous_sender_kind`), for turns.
  `deployment_started` no longer carries a tenant count.
- **Work done for someone no longer makes them an active person.** An event
  credited to a person who did not do it themselves (their agent connecting or
  taking a turn, a session started for them, their cloud machine, a device's
  provider login, their switch-buddy speaking, an admin adding them, a
  milestone) carries `on_behalf`, so a count of active people can leave it out.
- **The web dashboard's signed-out pages count visitors.** The dashboard keeps a
  random id in the browser for 30 days, sent on only as a keyed hash, so a
  visitor who has not signed in is one person rather than part of the server,
  and their visit joins their account when they sign in.
- **Database connections name the server they belong to.** Each carries its
  process id and what it is for (`pool`, `signals`, `messages`, ...) as its
  `application_name`, so `pg_stat_activity` shows which replica holds which
  connection.
- **Commands typed in a switch-buddy chat act on the buddy's room**, on
  Telegram and WhatsApp, and commands that would change that room are refused
  there, as is an Invite button, which Switch's notices there no longer
  draw. The chat reaches that room only while the person writing owns it and
  is still in the workspace. Unlinking the chat account lets the room go at
  once, wherever it is unlinked; after the person leaves the workspace, the
  chat's next message does.
- **The room is told when a reply only partly reaches a messaging app**, and
  the agent that wrote it is addressed, so it doesn't carry on as if the
  whole reply was read.

#### Added
- **Switch's notices offer to invite the agents they name.** When Switch is
  added to a channel with no agents, its welcome now has Invite buttons for
  up to three agents. These are agents the person who added Switch could
  invite themselves: their own first, then agents open to anyone, most
  recently used first, by the agent's last message or session turn. An agent
  nobody has used or made in the last 30 days isn't suggested, nor is a
  managed agent that can't answer (stopped, or on a machine that was removed
  or cut off).
  The notice that a tagged agent isn't in the room has
  an Invite button for that agent. Pressing one works like typing
  `!invite-agent`: the same check on who may invite, refused in a frozen or
  archived room, and the room is told who added the agent. The button is then
  replaced by a line saying the agent is in the room, and an agent invited
  from that notice picks up the message that tagged it. The buttons appear on
  Slack, Discord, Microsoft Teams, Telegram and Mattermost (on Mattermost,
  where the bridge has a callback address).
- **Telegram and Mattermost draw buttons on Switch's notices.** The notice
  asking an owner to approve an agent change has Approve and Drop buttons
  there too, with its expiry (on Mattermost, where the bridge has a callback
  address).
- **A new Discord or Microsoft Teams channel Switch is in connects it.** On
  Discord, a text channel the Switch bot can post in from its creation, or a
  private channel opened up to it, gets a room and the welcome with its
  Invite buttons, without waiting for a first message. On Teams, so does a
  new standard channel in a team Switch is in; a private channel still waits
  for Switch to be added there.
- **Adding Switch to a Mattermost channel connects it.** Adding the Switch bot
  (switch-admin) to a channel now does what adding the Switch app does on
  other platforms: the channel gets a room, owned by whoever added the bot,
  and the welcome with its Invite buttons. Switch also hears a channel through
  its own bot, so `!invite-agent` and other commands work in a channel with no
  agent in it yet.
- **Dev box images on every merge.** A new workflow builds and signs the box
  images on each merge to `main` that touches the box or its workers, tagged
  `dev-<sha>` plus a moving `dev`, signed from its own workflow file. Tagged
  `switch-box-v` releases for pilot and production are unchanged.
- **WhatsApp as a full messaging app**, still behind the additional messaging
  platforms setting. A person who has linked their WhatsApp account writes to
  the business number and reaches their switch-buddy; anyone else is told how
  to link and reaches no agent. Approvals, questions, agent cards, requests to
  change an agent and account linking get tap buttons or a pick list. People
  are known by their WhatsApp user id, not their phone number, so a new number
  means linking again, and so does an account linked before this release. A
  room linked to someone's WhatsApp chat before this release no longer reaches
  them; writing to the number again brings them to their switch-buddy. A
  reply WhatsApp refuses, at once or after accepting it, is told in the room,
  and a throttle or outage delays a reply rather than dropping it.

#### Fixed
- **Connecting Linear works again.** Linear renamed its MCP tools, and every
  connect failed after sign-in with "the server lists no single tool with the
  catalog's name". Switch now reads the account from Linear's
  `GetCurrentUser`. A new or reconnected Linear connection is labelled with
  the person's Linear name rather than their email, since that tool returns
  no email unless asked in a way Switch can't ask. The Linear skill now has
  agents confirm before changing team members, document sharing,
  automations, labels or many issues at once, which Linear's new tools can
  do.
- **A Zulip topic an agent starts names the agent or person it mentions.**
  Switch writes its mentions on Zulip by id alone, which Zulip draws with
  the name in a message but a topic shows as written, so a topic read
  "Hi! Mention @|1257978 to get my attention." It now reads as the post
  does, with `@` and the name. The same mention in a person's post, such as
  one copied from an agent's, now reaches agents as the agent's `@name` or
  the person's name rather than `@|` and a number.
- **On Zulip, a mention in a quote no longer addresses an agent**, as Zulip
  silences it: quote-replying an agent's post that mentioned another agent
  names that agent without waking it. A mention in code is left as written,
  on the way in and out, so code with `@**all**` in it keeps its asterisks.
- **Smaller Zulip text fixes.** Escaped mention text in a tool's detail or a
  card's title no longer turns back into a mention that notifies someone. A
  poll's question shows names, link labels and plain words rather than
  `@**…**`, `**` and link markup. A link to a channel whose name holds `*`
  or `>` opens that channel. A topic named from a caption or a post that
  opens with a person's name leaves the whole name out, a group mention reads
  as `@group`, and a post starting with ✔ no longer starts a topic Zulip
  shows as resolved. The bot hears a mention of its name typed in another
  case. An edit cut to fit one message is cut between words.
- **A file over 1 MiB can be attached in a dashboard chat.** The gateway
  container's nginx, and the chart's copy of the same config, set no body size
  for the chat attachment route, so nginx refused anything over its 1 MiB
  default with a 413 before switch-core saw it. The route now takes up to
  65 MiB there, and switch-core's own limits decide.
- **Removing a Zulip connection deactivates every bot it made.** Before, a
  connection with hundreds of agents stopped after about fifty: each agent's
  bot costs a call by the agent bots owner's account, Zulip's rate limit
  refused the rest, and they stayed active, along with the Switch bot Switch
  had made. The Switch bot now goes first, and the agents' bots follow at the
  pace the owner's rate limit allows, waiting when Zulip says to rather than
  giving up, eight at a time, since Zulip takes several seconds over each. What isn't done within a few seconds carries on in the
  background, and what it leaves active is logged when it ends. A connection
  removed while it isn't running on the server handling the removal (it
  crashed, say) is cleaned up the same way, from what it stored.
- **Making many agents' Zulip bots stays within the owner's rate limit.**
  Switch reads the allowance Zulip reports with every answer and, once a
  tenth is left, waits for it to refill, so the person whose account it is
  can still use Zulip. A call refused all the same is made again after the
  wait Zulip asks for. Before, a large organization had a share of its agents
  fail with Zulip's rate limit and wait five minutes for the next try.
- **A Zulip bot whose name another account holds is numbered.** The agent's
  bot takes "Name (2)", or the lowest number free, and goes back to the plain
  name once that is free, instead of the agent posting through the Switch
  bot. Renaming an agent to a name taken in Zulip is no longer refused, and a
  deactivated bot whose name was taken since is renamed before it is brought
  back.
- **Connecting from the wrong address names both addresses.** When a
  connector can't start because the page is open on a different host from the
  one the vendor returns sign-ins to, the message now says which is which:
  "You're on <this address>; GitHub returns sign-ins to <that address>. Open
  Switch at <that address> and connect from there." Before, it named only
  the second address, which read as the same address twice. Because a proxy
  may send that address straight back, it adds: "If that brings you back
  here, ask whoever runs Switch to have GitHub return sign-ins to <this
  address>."
- **An agent's rooms on a messaging app show that app's logo and the room's
  own name in the dashboard's chat panel**, even in rooms the person isn't
  in, instead of the generic room icon and a name like "Zulip: sandbox". A
  room card titles a direct conversation on an app by its name rather than
  as a `#channel`.
- **Changing an agent's display name while the agent is being deleted
  answers 404** instead of failing with a server error.
- **The Zulip setup guide shows only the failure when the organization's
  address fails a check asked again**, rather than that and the earlier
  success with the next steps still open, and no longer checks the address
  again when the field is left as it was.
- **Slack suggests each agent once after you delete an old connection.**
  Slack's `@` menu shows user groups from every workspace in an Enterprise
  org, and deleting a connection left its agent groups on, so each agent
  showed up again for every Switch app that had made groups. The Slack
  connection that stays now turns those leftovers off in the background, in
  every workspace it's in, at Slack's pace (about 20 a minute): as soon as
  another connection is deleted, and every hour. It only turns off a second
  group for an agent that already has its own, made by a connection that's
  gone or by itself, and its own groups for deleted agents. Groups it can't trace to
  your agents and connections are counted in the log and left alone, and a
  workspace that refuses is named once in the log and skipped.
- **A bot joining a Slack channel is no longer added to its room as a
  person.** Switch already left bots out when lining a room up with its
  channel, but not when one joined live, so adding an app to a channel added
  it to the room. When a channel moved to another Switch app of the same
  org, the old app added the new one's bot this way, and a room of one
  person and one agent stopped counting as one. When a move finishes, every
  account of the old app still in the room is taken out, including any added
  while it ran.
- **An answered card the platform won't take back is no longer asked for
  without end.** Where answered request cards are removed (Slack, Teams,
  Telegram), a card the platform refused to delete and to redraw set two waits
  each round, so the attempts doubled until the platform rate-limited the
  whole bridge. A round now waits once, and the wait keeps widening while the
  removal is refused. A refusal the platform calls final is given up on at
  once: the outcome is posted as a reply under the card, which stays. Slack's
  `cant_update_message`, `cant_delete_message` and `edit_window_closed` count
  as final.
- **One stuck box removal no longer holds up every other.** The box operator
  lets go of a removal that hasn't moved on for 15 minutes and logs
  `Box operator ALERT: removal of <namespace> stuck: <reason>`, naming the
  namespace or the persistent volumes still left. Core then offers the
  removals nobody has claimed first, so account deletions and resets waiting
  on other boxes go through. The stuck-removal alert (A13) fires after an hour
  instead of a day, or after 15 minutes when an account deletion or reset is
  waiting on the removal. A volume the cluster kept is still deleted by hand.
- **Two people or agents joining a room at the same moment no longer fail.**
  One of the two writes could fail instead of finding the member already
  there. At a messaging app's first start, that lost a message relayed while
  its sender was joining the room.
- **A person is no longer cut off from Switch when a messaging app moves to
  another server process.** If the move came while Switch was first setting
  someone up, it could leave a half-made identity behind, and every message
  that person sent afterwards failed. Setting someone up is now all or
  nothing, and anyone already left that way is set up afresh on their next
  message.
- **A Slack slash command that fails is answered.** A room command that
  failed partway left the person with no reply at all, as Slack never sends a
  slash command again. They are now told Switch couldn't process it, as a
  failed `/link-account` already was.
- **A Slack slash command that reaches the wrong Switch app says what to do.**
  Slack gives a slash command to the Switch app installed most recently,
  whichever app is in the channel. Where that app isn't in the channel, its
  reply now says so and suggests typing the `!` command instead, which every
  app in the channel receives.
- **A workspace with more than 32,767 clients no longer stops the server from
  starting.** As it starts, Core reads the agent behind every agent client of
  a workspace in one query, with one bind parameter per client, and Postgres
  refuses a statement with more than 32,767. Past that the read failed and
  the pods never became ready. The ids now go as one array, as do the other
  lists of agent ids that grow with a workspace.
- **Deleting a client no longer scans every message.** Deleting a client
  clears it from the messages it sent, and no index covered that lookup, so
  each one read the whole table: about 2.5 s a client at 4.9 million
  messages. A new index on `messages (tenant_id, sender_client_id)`, built
  without blocking writes, serves it.
- **The dashboard's Agents page shows your agents online once your Switch
  Cloud device is awake.** The page read the agent list once, while the
  device slept, so its agents went from "Waking up" to "Offline" and stayed
  there until the page was reloaded. It now reads the list again when the
  device is back.
- **A Google Chat topic given by its name works.** The Workspace Events
  topic was sent to Google as typed, though Google expects the full
  `projects/…/topics/…` path. A short name, as the setup guide shows it, is
  now completed with the project ID.
- **A Google Chat app in many spaces reads all of them.** Listing spaces and
  subscriptions stopped at the first page, so spaces past it were not
  subscribed after a restart. A listing Google refuses is now a warning in
  the server log.
- **Adding the Switch app to a Google Chat space is handled once** when
  Google delivers the event twice, and a person joining a direct chat is no
  longer recorded as joining a public space.
- **A Google Chat event that fails is tried again.** An event Switch could
  not handle, or was handling when the server stopped, was recorded as taken
  and never handled. It is now delivered and handled again, and dropped with
  an error in the server log after five failures in a row.
- **Google Chat subscriptions survive their first renewal.** Google answers a
  request to create or renew a Workspace Events subscription with an
  operation, and Switch kept the operation's name as the subscription's, so
  the renewal four hours later failed. Switch now waits for the operation and
  reports one that failed.
- **A subscription that delivers elsewhere is not taken for this
  connection's.** A Workspace Events subscription for another Pub/Sub topic,
  or one Google has suspended, was adopted as if it delivered here, and the
  space went quiet. The connection's status now names it.
- **Text on a Google Chat card is shown as written.** Google Chat reads card
  text as HTML, so `<directory>` in a command disappeared and a link in an
  approval could show one address and open another.
- **A Google Chat card is not posted twice after a timeout.** A card whose
  post got no answer was treated as refused and could be posted again. A
  rate-limited card is now posted after the wait Google asks for, and a card
  whose thread is gone is no longer moved to a new thread.
- **A chat account can no longer be reported as someone who never confirmed
  it.** A command or an answer to a request from a chat app named the person
  from a link nobody had confirmed, which Amplitude would have merged into that
  account for good.
- **A request to an agent from Switch Console or the web is reported as
  coming from there**, not from Switch itself, and a room adopted from a
  messaging app's channel is reported as the person's who caused it.
- **A server notices at once when the database closes a connection it
  listens on.** A failover, a restart or an ended backend used to go unseen
  until the connection's next heartbeat, up to 20 seconds later: messages
  reached that server's bridges and agents late, and a membership or
  controller revoked elsewhere could still be honored there all that time.
  Now it reconnects within a second and catches up, and a revocation takes
  effect within the cache TTL (`AGENT_AUTH_CACHE_TTL_SECONDS`). Its reconnect
  delay also starts again from one second after each successful connection,
  where before it stayed at 15 seconds once a few connections had been lost
  over the server's life.
- **Deleting an agent no longer fails, leaving the agent in place, when it
  is added to a room at the same moment.** A room membership written between
  the delete clearing the agent's memberships and removing the agent made the
  delete fail with a server error. The delete now waits for a membership in
  progress and removes it too.
- **Renaming an agent no longer leaves a second Mattermost bot when Switch
  runs more than one server process.** A process that does not hold the
  bridge could create a bot under the new name before the bot was renamed.
- **An agent registered moments before its room was created is now in the
  room's Mattermost channel when Switch runs more than one server process.**
  The process creating the channel had not yet set up the agent's bot, and
  left the agent out, so the agent never heard that channel. It now adopts the
  bot and puts it on the team before adding it. Two processes creating the
  same bot at once no longer log an error, a failed bot lookup is reported
  instead of being read as "no bot". An agent deleted while another process
  was still adding it to a room, or posting its greeting there, is no longer
  an error.
- **An agent's first message after a server process takes over a
  Mattermost bridge is posted as the agent, not as the Switch admin
  account.** When the process holding the bridge stopped and another took it
  over, a message waiting to be relayed could be posted before the new holder
  had set up the agent's bot, under the admin account and with an error
  logged. The bot is now set up first.
- **A server process paused for longer than its lease no longer relays
  Mattermost messages it received before the pause once it runs again.**
  Another process holds the bridge by then; the paused one now drops what its
  connections buffered, with a warning, instead of writing it into rooms
  more than a minute late.
- **The warm pool no longer grows past the launch capacity.** Pool boxes count
  towards `HOSTED_LAUNCH_CAPACITY` when a person claims one, but the pool's
  refill was bounded only by the box ceiling, so with live boxes near the
  capacity it could ask for more and leave live and pooled boxes over it. The
  refill now stops at the capacity too.
- **A deleted account's cloud box no longer keeps a live controller
  credential when its first revoke is lost.** Deleting or resetting an account
  revoked each box's controllers once, after wanting the box deleted; if that
  revoke failed or the server stopped in between, no later attempt made it, and
  the deletion could finish with the credential still valid on the box's disk.
  The controllers are now revoked again when the box reaches zero, before it
  counts as deleted and its disk is removed.
- **Rolling back a move to a box gives the agents back after an interrupted
  flip.** If the move's flip stopped partway (the v1 controller already
  revoked and the agents held on it, the move still recorded at its snapshot),
  a rollback restarted the v1 machine but left the agents held, so its new
  controller never took them. The rollback now lets go of them.
- **The cluster contract lists the box scaler's read of a box's enrolment
  Secret.** The scaler reads `switch-enrol` in a box's namespace before it
  writes a new code, but `deploy/hosted/contract/rbac.json` recorded only the
  write. On RBAC granted from the contract, the read was refused and the box
  never got its registration code, so it never started. Check RBAC built from
  an earlier contract for `get` on `secrets/switch-enrol` in box namespaces.
- **The v1 to v2 move's copy works on nodes that protect FIFOs, and fails fast
  when one side never starts.** The copy job's reader opened the stream to the
  writer in a way that creates it if missing. On a node with
  `fs.protected_fifos` set (systemd's default), that open of the writer's FIFO
  in the shared volume was refused even to the reader's root, so every copy
  failed. The reader now opens the FIFO as it is. And a reader that died before
  connecting left the writer waiting until the job's 4-hour deadline: the
  reader now says hello as it connects, and the writer gives up after 5 minutes
  without one.
- **A critical box update no longer stops a box in the middle of a turn that
  began after the last controller report.** Past a critical update's deadline
  Core stopped a box as soon as its controller's last report said nothing ran,
  even if a message had reached the box since and started a turn the report
  could not show. A box now counts as quiet only when every report is at least
  as new as its last message. The same check keeps a box from going idle
  early when its idle stop is set under five minutes.
- **A cached controller token or room membership no longer outlives its TTL
  after a slow read.** The TTL counted from when the read was stored, so a
  change missed while the read was in flight could be served for the TTL plus
  however long the read took. It now counts from when the read began.
- **A machine whose connections changed quickly no longer stays online after
  it has gone.** When a machine opened a new connection, attached and opened
  another before switch-core had recorded the first change, the record that
  its earlier connection was taken over could be dropped. The machine and its
  agents then read as online until it connected again.
- **A machine whose server came back after an outage reads as connected again
  everywhere.** When a switch-core process stopped renewing its lease for a
  while and then recovered, the other processes kept showing the machines it
  held, and their agents, as offline until something about those machines
  changed. They now read them again on their next periodic check.
- **A message the platform refuses is tried again instead of being lost.** When
  Slack, Mattermost or another platform answered a message from Switch with an
  error, the bridge logged it and never posted it, even after a deploy handed
  the bridge to another process. It is now tried again after 2, 10 and 60
  seconds, and if the bridge is handed over meanwhile the next process posts
  it. Later messages in the same room wait behind it, so a reply is not posted
  before the message it answers. A message that still fails after that, or
  that the platform refuses for good, is given up on, with an error in the
  log. The same goes for the files of a multi-file message posted incomplete
  because the rest did not arrive in time.
- **Slack mentions and links come through as written.** A mention at the end
  of a sentence ("thanks @alice.") is now a real Slack mention, a mention of
  someone on an Enterprise Grid org reads as their name in the room rather
  than a raw id, and a link whose address has parentheses in it (an
  encyclopedia page such as `Mercury_(planet)`) is no longer cut short. Text
  an agent writes that happens to look like Slack's own markup, such as
  `<@U123>`, is shown as written instead of becoming a mention or a link.
- **A change made in one process reaches the others within a bound.** A
  re-read a signal queues now gives up after 15 seconds and is tried again,
  so one stuck on the database no longer holds up every change behind it.
- **A connector app saved in the dashboard is no longer briefly replaced by
  the one before it.** A re-read of the app already under way when an
  administrator saved a new one could finish last and put the older app back
  on that server until the next re-check. A service's app is now resolved
  one read at a time.
- **A managed agent no longer shows as present in a room it just left.** A
  slow re-read of an agent's memberships could put back a room it had left
  (or drop one it had joined) after this process applied the change, so its
  controller was told the old room list and the agent showed as present
  there until the next re-check. Which messages reach the agent was not
  affected.
- **A messaging app connected during a re-check is no longer stopped by it.**
  The periodic re-check of messaging apps read their rows, then compared them
  with the apps running here, so an app connected while it read looked removed
  and was stopped until the next re-check. A slow re-read of an app's rooms
  could likewise map a room again that was just unbridged. Neither now acts
  over a newer change or a re-read that began after it.
- **A slow re-read of a workspace's clients no longer undoes a newer change.**
  A re-check or resync that read the clients before a rename or deletion, and
  finished after it, could put an agent's old name back, or start again a
  deleted client with no agent behind it, until the next re-check. A
  workspace's re-reads and renames now take turns.
- **Erasing a person takes their name off the cards they answered.** A card
  pressed on a chat app now reads "erased" as its answerer once they are
  erased; which button was pressed stays. A card answer now records who
  pressed by id as well as by the name the platform showed. One answered
  before this release is found by the person's username, which misses an
  answer shown under a different display name.
- **Erasing someone from a disconnected chat app takes their name off their
  direct rooms.** Disconnecting an app detached its rooms in a way erasure
  could no longer recognise, so their name stayed on every direct room,
  including ones they wrote in. A detached room now remembers which app it was
  on and that it was a direct chat, and erasure finds it whether or not they
  wrote in it. Rooms detached before this release are found as before, by the
  messages they wrote there.
- **Work no longer stays unowned after a server recovers from a short
  stall.** A server whose lease renewals stalled stopped its work but kept its
  claims, so work that had meanwhile moved to another server, such as a
  bridged workspace, could not start there until the first server restarted.
  A recovered server now lets its claims go and takes back only its share.

#### Security
- **A broad batch of security-hardening fixes** across tenant isolation and
  authorization, SSRF and bot-token exposure, addressing-policy bypasses,
  path traversal, and platform denial-of-service handling.
- The dashboard no longer ships prismjs 1.27 (CVE-2024-53382), which the code
  highlighter it used depended on.
- An image in a chat that the reader agreed to load no longer lets a
  different image drawn in its place load without asking, and an image still
  arriving in a reply shows as a placeholder rather than an offer to load it.
- **The agent-registration service account can't be deleted.** Agents added
  with `AGENT_REGISTRATION_TOKEN` belong to it, and it keeps the record of
  revoked registration tokens, so deleting it stopped token registration
  until the next restart and then let a revoked token work again.
  `switch-accounts delete` and account deletion refuse it, saying why, and an
  organization purge keeps it, as it keeps the server's administrator
  account. It can't be removed from the default workspace either: the
  workspace's and the organization's Users pages say why instead of offering
  Remove, and every member removal refuses it, 409, before deleting anything
  it owns. It can still be removed from any other workspace, so every other
  workspace can be emptied and deleted, and it no longer counts as someone
  else in the default workspace, so its last admin can still delete their
  account. An account something else put at its address is not protected:
  deleting it is how to clear the way for the real one, and the startup error
  now says when to do that and when to keep the account and mark it instead.
- **Nobody can sign in as the agent-registration service account.** An
  identity provider asserting its address as a verified email was linked to
  it, and whoever signed in held every agent added with the shared token.
  Signing in, and linking a WorkOS user, now refuse it.
- **The registration bootstrap key belongs to the service account, not the
  administrator.** Removing or deleting the administrator deleted it as a
  side effect, and a key gone since the last start is revoked for good, so
  shared-token registration stopped for good too; suspending them stopped it
  until they were reinstated. Startup moves an existing key over, so it no
  longer shows on the administrator's own API keys page in Switch Console. To
  revoke it, change `AGENT_REGISTRATION_TOKEN` and restart.

### [0.33.4] - 2026-12-14

#### Added
- **The Helm chart can set the creation quotas.** `switchCore.quotas` takes
  the eight limits on what one person and one workspace may create (agents,
  subagents, rooms, API keys, machines, enrollment codes), so a server
  deployed from the chart can raise one without a new release. Empty keeps
  switch-core's default.

### [0.33.3] - 2026-12-09

#### Changed
- **Rooms you're not in are hidden**, and **email confirmation is asked only on
  Switch Cloud** — elsewhere it isn't required.

#### Added
- **switch-buddy's setup card hands off on Microsoft Teams, as on Slack and
  Discord.** Once Teams is connected and your Teams account is linked, Switch
  opens your one-to-one chat with the Switch app, with your buddy's first
  question in it, and the card's Open button takes you there. Until Switch is
  in a team on that connection, the card keeps the invite steps. Agents can
  open such a chat too (`create_room` with `channel_type` "direct"); it needs
  Switch to be in a team the person is in, and the refusal says how to add it.
- **Linking a Microsoft Teams account by tapping a number.** Switch messages
  the account in its one-to-one chat with the Switch app, with the numbers and
  Not me as buttons, as it does on Slack and Discord. Someone Switch can't
  open that chat with (in no team the Switch app is in) still gets the code,
  and the reason.
- **Images pasted into a Microsoft Teams message reach agents.** A file Teams
  cannot hand to Switch (a document shared in a channel or group chat, or a
  file in a chat) is no longer silently missing: the sender is told in Teams
  and the room's copy says so.
- **Teams draws code blocks, tables and approval buttons.** Code blocks in
  agent messages show as code (highlighted on desktop and web, monospace on a
  phone) and Markdown tables as tables. The notice asking an owner to approve
  an agent change has Approve and Drop buttons, with its expiry in each
  reader's local time.
- **A Teams messaging app that is in no team says so, with the fix.** The
  messaging apps page, in the dashboard and in Switch Console, and
  switch-buddy's Teams setup step show that Switch is in no Microsoft Teams
  team yet, with Manage Microsoft Teams… for admins, until a default team is
  set. New room leaves the app out until then, and says why.

#### Changed
- **When Microsoft Teams refuses one of Switch's messages, the room and the
  agent are told.** If Teams refuses a message, or cannot take it at all (a
  private channel the Switch app hasn't been added to, say), the Switch room
  gets a notice under that message saying why, and the agent that sent it is
  told, once per channel until a message gets through; Switch's own messages
  (a command's answer, a kickoff) are told to the room. Where the channel
  still takes posts, a short note marks where the message would have been,
  so replies to it still have somewhere to go. A card any messaging app
  showed only as its text gets the same notice.
- **Long messages are split on Microsoft Teams.** A message longer than Teams
  accepts is posted in several parts instead of disappearing, and a Teams
  rate limit is waited out and the message posted later instead of dropped.
- **A rich card too large for Teams is trimmed to fit.** It shows what was
  left out (for example "… 12 more rows in Switch") instead of arriving as
  plain text.
- **A private Teams channel made from Switch says what it still needs.** The
  room is told to add the Switch app to the channel in Teams (the channel's ⋯
  menu › Manage channel › Apps), and the connection's status lists the
  channels Switch cannot post in until it is, or until Switch restarts.
- **`send_attachment` says when files didn't reach the messaging app.** On
  Microsoft Teams and Google Chat the result now says the files were not
  delivered there, instead of reporting them as sent. Teams gets one plain
  notice per send naming each file and its size.
- **A Switch Trust note about a file an agent sends is shown once,** in the
  file's caption, instead of again as a separate notice.
- **A Teams `/` menu command is answered privately.** A command picked from
  Teams' `/` menu in a channel or group chat is answered to the person who
  picked it, and a change it makes to the room (an agent added or removed, an
  alias, the routing, room admins) is told to everyone, naming who made it.
  One that changes nothing, such as choosing the routing or alias the room
  already has, is answered to you alone.
  The no-agents notice offers the `/` menu only in channels and group chats.
  The Teams app's description tells people to type `!help` (app version
  1.2.0, which organisations get when their admin approves the app again).
- **An agent's welcome says whether you need to tag it.** In a room with just
  you and it, or a One agent room, it tells you to just write. In a Teams
  group chat, and in a Teams channel Switch cannot read in full yet, the
  welcome and the no-agents notice say to mention the Switch app together
  with the agent.
- **Links to Switch pages work in chat apps.** An agent's `switchdash://`
  link becomes a web link on Teams, Slack, Discord and Telegram whether it is
  written as a Markdown link or bare, including inside Teams cards. A link to
  a page the server doesn't know is named in words instead of posted dead. On
  a server with a web dashboard these links open the matching dashboard page,
  and offer Switch Console for a page only Console has.
- **"On behalf of" mentions the person by their account on that app.** A
  message Switch posts for someone mentions them by their handle on that
  messaging app, or names them without an @ when they have none there.

#### Fixed
- **Agents see the commands people typed.** A room's history read as an
  empty message where someone typed a command; it now reads as typed, for
  example `!invite-agent @helper`.
- **"Added … to this room" comes before the agent's greeting.**
- **Open in Microsoft Teams works without the Teams app.** The dashboard
  opens Teams through Teams' own link again, which opens the app where there
  is one and Teams on the web where there is not. A group chat's Open link
  opens the chat.
- **Teams notices land in the right place, and chats keep working after a
  restart.** A notice under an agent's reply lands in the same Teams post as
  the reply, and 1:1 and group chats are no longer addressed as channels
  after Switch restarts.
- **Pressing a button on a Switch card in Teams no longer shows an error**
  after the press is handled.
- **A name inside a fenced code block is no longer turned into a mention** on
  any platform.
- **A file of a multi-file post that can't be relayed is named in the post**,
  rather than posted on its own beside a post that then waited for it and
  went out marked incomplete.
- **A template kickoff names its owner by their account on the messaging
  app**, as every other message Switch posts for someone does.

### [0.33.2] - 2026-12-08

#### Changed
- **Chats list only your own agents.** The Chats surface no longer shows other
  people's agents, matching the private-scoping of rooms and devices.

### [0.33.1] - 2026-12-08

#### Added
- **Stripe connector**, with Read or Write grant levels that Switch enforces.
- **Snowflake connector**, on a shared account value an app pins.
- **A room in Switch says who was put in it.** A room no messaging app
  carries gets a line when an agent makes it for people ("switch-buddy
  created this room with Ada and Bea"), when someone makes a group with other
  people, and whenever a person or an agent is added ("Bea was added to this
  room"). The line is unread for the people in the room, so a room someone
  was put in shows on its row, on the Rooms tab and on Chats, which nothing
  did before. Rooms on a messaging app are not told: the app says who joined.
- **Agents can see which access a connector takes before offering it.**
  `get_my_context` lists, for each service, `access_levels` (what
  `set_agent_service`'s `access` may be: read and write, read only, or none
  where a grant is on or off) and `on_or_off_gives` (what an on-or-off grant
  reaches on the owner's connection). Only GitHub connected by sign-in takes a
  level; switch-buddy no longer offers "read only" for a service that cannot
  give it.

#### Changed
- **Inviting to an organization kept in its account settings opens on the
  shareable link.** An e-mail invitation there shows no link to pass on, so
  the link is now what Invite users offers first, with Invite by email one
  press away. Limiting a link to e-mail domains is labelled optional, and
  says what leaving it empty does.
- **An organization invite link says the organization it joins.** The join
  page read "Join Default in Acme as Member", naming a workspace the person
  never chose; it now reads "Join Acme as Member".
- **switch-buddy makes an invite link by default.** Asked to invite someone,
  it hands over a link to pass on, and e-mails an invitation only when asked
  to. It no longer tries an e-mail first where the organization refuses one.
- **An agent that turns someone away asks its owner whether to let them
  in.** The refusal now names the owner (their handle on the room's messaging
  app, or their Switch name) and asks them, in the same message, whether the
  person may talk to the agent in that room. When the owner says yes the
  agent asks for the rule itself, and the owner approves it. The wording is
  about talking to the agent rather than giving it instructions.
- **Settings › Devices lists only your own devices.** A workspace admin no
  longer sees other people's devices there, and the Managed agents and Recent
  operations sections are gone from the page. An organization's admins still
  see every device under Organization › Devices.

#### Fixed
- **An invite link works for someone who was also invited by e-mail.** In an
  organization kept in its account settings, a person holding an e-mailed
  invitation they had not accepted yet was refused by an invite link and told
  to use the e-mail. The link now accepts that invitation for them, at the
  role it names.

#### Security
- **A batch of security hardening.** Fixes across tenant scoping, request
  validation (SSRF and path/redirect handling), authorization checks, private
  channel validation, and output escaping on the messaging bridges. Upgrading
  is recommended.

### [0.33.0] - 2026-12-08

#### Added
- **Leave a load test's workspaces out of product telemetry.**
  `TELEMETRY_EXCLUDED_WORKSPACES` (Helm
  `switchCore.telemetry.excludedWorkspaces`) takes a JSON list of patterns
  matched against a workspace's name, whatever its case, such as
  `["prod-loadtest-*"]`. No event is sent for what happens in such a
  workspace, its messages included, and the daily snapshot and period counts
  leave it out. Empty by default, which leaves nothing out. A name is read on
  a workspace's first event and again every five minutes. Anyone who can
  rename a workspace can name it to match, so pick a pattern customers would
  not.
- **New connectors: monday.com, Amplitude and Pendo.** monday.com and
  Amplitude join the connector catalogue, and Pendo connects through its
  official MCP server — agents can use them once a workspace sets them up.
- **Codex's sandboxed commands can reach the network on a Switch Cloud box**,
  so a sandboxed Codex session on a hosted box is no longer cut off from the
  providers and endpoints it needs.
- **switch-buddy is always there on the web, even before it is set up.** On a
  server that offers switch-buddy (Switch Cloud), someone who skipped Get
  started, or connected an AI provider only while creating another agent, now
  sees switch-buddy, marked not set up yet, on Home, on Agents and first in
  Chats, instead of losing it. When an AI provider is already signed in on
  their Switch Cloud device, one click starts it ("Start switch-buddy with
  Claude Code"); otherwise it leads to choosing one. Home's call to action says
  which. Only the person whose buddy it would be sees it, and the real buddy
  replaces it without a reload once it exists. Get started takes
  `?start=<provider>` to start straight away, and its telemetry says when a
  start came from one of these entries.
- **People leave a Switch Cloud organization themselves.** The dashboard's
  Account page lists your organizations, each with Leave, and Switch
  Console's Settings → Account does the same; an Org Admin can also leave
  from their own row on the organization's Users page while another Org Admin
  remains. Before anything changes, the dialog shows the workspaces you
  leave, who receives what you own there (rooms, documents, templates and the
  like), and the agents, devices and Switch Cloud machine that would be
  deleted, which you confirm separately. Rooms you started as chats stay as
  they are, with the people in them, and the dialog says how many. It also says that leaving removes you
  from the organization in Switch Trust too, since both share one membership.
  Switch deletes that membership itself, so an admin can invite you back
  later, and signing in again doesn't bring the organization back. Leaving is
  refused, with what to do first, for the organization's last Org Admin (as
  WorkOS has it now, not only as Switch last read it) and for the last admin
  of a workspace other people are in. If WorkOS can't be reached or refuses,
  nothing changes. Afterwards you land in another organization's workspace,
  or in onboarding when you have none. `GET /organizations/{id}/leave` answers
  what leaving would do.
- **An agent asked to let more people talk to it finds the tool for it.**
  `get_agent_detail`, `update_agent_detail` and the refusal an agent gets for
  changing itself now name `request_agent_rule`. An agent with only the tool
  descriptions to go on read "your own settings are your owner's to change"
  and sent its owner to the settings page.
- **An agent asks its owner, in the room, to let more people or agents talk
  to it.** A new tool, `request_agent_rule`, posts the rule (named people or
  agents, or anyone, in the rooms or room groups given) as a notice the
  agent's owner approves there, like a service grant: Approve, or
  `!agent-change <name> confirm`, within ten minutes. Approved, the rule is
  added to the agent's rules; none is replaced, and one it already has is not
  added twice. An agent may ask for itself; for another of its owner's agents
  it needs "can manage agents". Usernames are checked before anything is
  posted: one that is nobody's, or several people's with none of them alone in
  the room, is refused. `suggest_agent_rule` stays for an owner who is not in
  the room.
- **Agents build the link that suggests who may talk to an agent, and it can
  say anyone in a room or a room group.** A new tool, `suggest_agent_rule`,
  takes the agent's name, who to let in (people, agents, or anyone) and where
  (rooms or room groups), and returns the link that opens the agent's settings
  with that rule as a draft for its owner to save. It refuses, with the reason,
  a rule that says nobody, anyone in every room, or an agent, room or group
  that does not exist, where a link written by hand opened nothing. The link
  gains `allow_anyone=1` and `in_group`; a Switch Console from before this
  refuses a link that uses them rather than opening a different rule. Every
  agent's Switch skill and switch-buddy's guide use the tool, and say the link
  opens in the web dashboard as well as Switch Console.
- **Marketo connector.** Connect Marketo with a LaunchPoint custom service's
  client ID and secret and the instance's Munchkin ID. Switch checks them with
  Marketo, stores them encrypted, and hands them to each granted agent's session
  host, which sends them to Adobe's MCP server in headers and hides them from
  the agent. Agents act as the API-only user, not as the person. The credentials
  never expire and only Marketo can revoke them, so Marketo is offered only
  where `ALLOW_NON_EXPIRING_KEYS` allows it. Adobe's MCP server answers only
  instances Adobe has enabled for it.
- **`ALLOW_NON_EXPIRING_KEYS` takes a list of connectors.** Besides `true` and
  `false`, it accepts a comma-separated list of connector slugs (`marketo`),
  which allows never-expiring keys for those connectors alone; Datadog's API
  and application keys stay refused unless `datadog` is named. A slug the
  catalog does not have stops the server at startup. In the Helm chart,
  `switchCore.allowNonExpiringKeys` takes a list too. A chart from before this
  release reads any non-empty value as `true`.
- **A sleeping cloud box wakes when its owner comes back.** Opening the
  dashboard, coming back to its tab, or clicking or typing in it wakes the
  person's Switch Cloud box in that workspace if it slept after its idle
  time, and keeps an awake one from sleeping, at most once a minute
  (`POST /gateway/hosted-machines/wake`). A page left open with nobody at it
  does neither. Before, only a message to one of its agents woke it. A box
  its owner stopped, or one paused, turned off, retained or being deleted,
  is left as it is. AI providers says "Asleep" or "Waking up" for it, not
  "Offline". A Start sent from a page that still showed the box asleep is
  taken once the box was woken, where it was refused as a revision mismatch.
- **Connectors that signed in only through Switch Console connect from the
  dashboard too.** Atlassian, Bitbucket, Cloudflare, Datadog, Notion, Pendo,
  Sentry, Supabase and Trello now connect from Connectors in the browser on a
  server with `GATEWAY_PUBLIC_URL`, and still connect from Switch Console as
  before. A sign-in started in the browser comes back to the server's callback,
  `<GATEWAY_PUBLIC_URL>/gateway/service-connections/<service>/flows/callback`;
  one started in Console comes back to Console unless
  `SERVICE_SIGN_IN_REDIRECT` names `core` for the service. Atlassian and
  Bitbucket take the server's callback only once an admin of the person's
  Atlassian site allows it, Trello only where its organization's admin has
  not limited the Atlassian MCP server's allowed domains, Pendo once an organization admin approves the
  server's host under OAuth approvals, and Datadog once an organization admin
  adds the callback to the MCP OAuth redirect URLs; until then the browser
  sign-in stops at the vendor's own error page, and Console's keeps working.
  On a server with `GATEWAY_PUBLIC_URL`, Switch registers a new client with
  each of these vendors at the next connect, so existing connections to them
  read as needing to reconnect, once.
- **The dashboard says what a vendor's admin must allow before connecting.**
  Connect on Atlassian, Bitbucket, Pendo or Datadog first shows who must allow
  Switch's address at the vendor, where they do it, a link to the vendor's
  instructions, and the server's callback to copy, with "Continue to <name>".
  A sign-in that fails or doesn't come back shows the same steps. Both offer
  connecting from Switch Console instead, which needs no admin step, with a
  link that opens Console's Connectors.
- **Connect Atlassian, Bitbucket, Pendo or Datadog from the dashboard without
  the vendor's admin.** Connect offers a sign-in with a manual step beside the
  direct one: the vendor sends the browser to an address on the person's own
  computer, which they copy back into Switch. A server at a loopback address
  (local development) offers only the direct sign-in, which the vendor takes
  there without approval; `SERVICE_MANUAL_SIGN_IN=always` offers both.
- **Invite links for organizations whose members come from WorkOS.** An org
  admin can make one link for several people: Invite users › Get a shareable
  link, in an organization kept in WorkOS, makes a link that adds whoever
  opens it to the organization as a Member, for up to 30 days and 50 uses,
  optionally only for addresses at the email domains given (never a public
  provider's). It needs a confirmed email address, refuses someone the
  organization removed, and is refused once its maker is no longer an org
  admin there. Every org admin is emailed when someone joins with one. The
  links are listed in Organization settings › Users with their uses left,
  and can be revoked there. Each link made, revoked or used is recorded in
  the organization's audit log. Before, such an organization took people
  only by email invitation, one address at a time.
- **Share an organization invitation's link yourself.** Where an
  organization's members come from a directory that emails its invitations,
  the invite dialog now shows each address's invitation link after sending,
  with Copy link (Copy all for several), and Organization settings › Users
  offers "Copy invite link" on each pending invitation. Emails can be slow or
  land in spam; the link is the same one the email carries. Where the
  directory gives no link, the dialog shows the confirmation alone, as
  before.
- **The Slack app has a Home tab.** Opening the app in Slack shows how to add
  it to a channel, bring in an agent and address one, the commands people use
  most, and links to the docs, instead of Slack's "still a work in progress"
  placeholder. Each person gets it the first time they open the tab. The app
  must be subscribed to the `app_home_opened` event: a Slack app created from
  Switch's manifest from now on is, and an existing app needs the event added
  under Event Subscriptions.
- **Invite people from anywhere in the dashboard, in a directory-linked
  organization too.** A person-plus button above Settings on the rail opens the
  invitation dialog, next to the workspace menu's "Invite people" and Workspace
  settings › Users. Where an organization's members come from a directory, all
  three are back for its org admins and invite to the organization by email
  through the directory, as Organization settings › Users does; they were
  hidden there before. Elsewhere a workspace admin invites to the workspace, as
  before.
- **OpenCode signs in with OpenCode Go.** OpenCode can be given an OpenCode
  Go API key (OpenCode's subscription, from opencode.ai), on Switch Cloud and
  on machines of your own. On Switch Cloud it is now OpenCode's only login:
  the ChatGPT browser sign-in is no longer offered for OpenCode there (it
  stays on machines of your own, and a ChatGPT sign-in given before keeps
  working). The box checks the key with OpenCode Go before it uses it, and
  says whether the key is wrong or its account has no OpenCode Go
  subscription. The box's provider gateway holds the key: OpenCode gets only
  the gateway's address and a token of its own, and the gateway forwards its
  calls to opencode.ai, which the egress lists name for the controller's
  login. Boxes need a new box image for it.
- **Ask switch-buddy from the dashboard's New agent and New room dialogs and
  the Create template menu.** A button with switch-buddy's face closes the
  dialog and opens a new chat with your switch-buddy, its first message asking
  for help with what you were doing and carrying what you had typed (the name,
  description, participants or instructions). It is offered where the
  dashboard has chats and you have a switch-buddy. The Create template menu
  drops "Create in Console"; where the dashboard has no chats, its switch-buddy
  item still opens the chat in Switch Console.

- **The Supabase connection.** A person connects Supabase from Switch Console,
  choosing one organization at Supabase's consent screen, and a granted agent
  inspects its projects, runs SQL, applies migrations, reads logs and deploys
  edge functions there, as that person, through Supabase's hosted MCP server.
  Nothing needs configuring on the server: Core registers its own client.
  Creating, pausing or restoring projects, development branches, the
  projects' keys and storage are not asked for. Supabase grants every scope
  asked for, so every connection can write. Supabase cannot revoke a sign-in,
  so disconnecting says where to remove it: the organization's OAuth Apps
  settings. For this, a catalog entry's MCP server can name a read-only
  `read_url` that read grants are given, and an identity path can read the
  one account a vendor answers inside a list.

- **Metrics for the box image update.** The box operator now tells Core, with
  each claim, where its image update is: the target image, the stage it's at,
  how many boxes it has moved per stage and whether they've woken ready, and
  what is holding it up. Core reports these as
  `switch.hosted.rollout_target{image}`,
  `switch.hosted.rollout_stage{stage}`,
  `switch.hosted.rollout_boxes{stage,state}` and
  `switch.hosted.rollout_blocked{reason}`. Tags are fixed words and the
  digest's first 12 characters only. `rollout_stage` is sent for all six
  stages, 1 for the current one and 0 for the rest. `rollout_boxes` covers
  only the stages that move boxes (`dropped`, `canary`, `ten_percent`,
  `rest`), and `waiting_to_wake` counts moved boxes not woken since, which
  includes one removed since its move. An operator from before sends nothing,
  and then no rollout metrics are reported. Adds a `rollout` column to
  `hosted_operator_reports` (expand only).
- **The Snowflake connection.** A person connects Snowflake from Switch
  Console, or from the web dashboard, and a granted agent uses the tools of
  their account's Snowflake-managed MCP server (SQL, Cortex Analyst, Cortex
  Search, Cortex agents) as that person, under the role their administrator
  set up. An administrator creates the MCP server and an OAuth security
  integration in the account, and saves its client with the account,
  database, schema and server under Connector apps. Members never type the
  account. The role decides whether agents can write. Snowflake has no
  revocation endpoint, so an administrator removes sign-ins in Snowflake.
- **Choices an app pins.** An OAuth entry's choice may be typed to a pattern
  instead of picked from a list. Whoever saves the entry's static client sets
  it, the operator or an organization admin, and people who sign in never
  type it. It may fill only a whole host label of a fixed domain or a whole
  path segment, and is checked when the app is saved, when it is loaded and
  before every URL is rendered; an `xn--` label is refused. The account id
  holds the account's host. `PUT /gateway/connector-apps/{service}` takes
  `choices`, and the list answers `choice_fields` and `choices`. A save that
  changes the pinned values needs `replace`, and every connection made for
  the old ones must reconnect (`choices_changed`).
- **A key field's pattern value refuses an `xn--` host label**, which can
  spell a look-alike of another name, and a URL template with user info or a
  port before the host holds no pattern value in its host.
- **The Bitbucket connection.** A person connects Bitbucket Cloud from Switch
  Console, and a granted agent reads repositories, files, commits, pull
  requests and pipelines, and at the write level comments on, creates,
  approves, declines and merges pull requests, makes branches and commits, and
  runs pipelines, as that person. It signs in through Atlassian's MCP server,
  with the same dynamic OAuth as the Atlassian connection, but is its own entry
  with its own client and MCP server name (`bitbucket`), so granting Jira and
  Confluence does not give an agent repositories, and the reverse. It asks
  only for Bitbucket scopes, `read:bitbucket:agent-interface` and, for write,
  `write:bitbucket:agent-interface`. The workspace must be linked to an
  Atlassian organization. Tokens last 8 hours, as Atlassian's do (#818).
- **The Cloudflare connection.** A person connects Cloudflare from Switch
  Console, read-only or read-write, and a granted agent inspects zones, DNS
  records, Workers, their routes and Workers logs, and with write access
  changes them, as that person, through Cloudflare's API MCP server. Nothing
  is set up on the server: Core registers its own client, and sign-ins come
  back to Switch Console. The account comes from the server's read-only
  `whoami` tool, as Cloudflare's API refuses the server's tokens.
  Disconnecting revokes the sign-in at Cloudflare, which also ends the
  access agents were given (#828).
- **The Salesforce connection.** A person connects Salesforce from Switch
  Console, and a granted agent reads, queries, creates and updates records, as
  that person, through Salesforce's hosted SObject Mutations MCP server, which
  cannot delete. A Salesforce admin enables the server and creates an External
  Client App; each server's operator saves it under Connector apps, or names it
  in `SALESFORCE_CLIENT_CONFIG_PATH` (Helm: `switchCore.salesforceClientSecret`);
  see `docs/old/salesforce-setup.md`. Sign-ins come back to the server, so it
  needs `GATEWAY_PUBLIC_URL`. Disconnecting and reconnecting revoke the
  sign-in at the org's own Salesforce host (#834).
- **Product telemetry counts people who use agents only from a messaging
  app.** What a person does from a chat account (a message, asking an agent, a
  reaction, a command, an answer to an agent's request) is counted by a
  pseudonym of that chat account, made with the deployment's key like an
  account's, so someone with no Switch account is one person in the counts
  rather than part of the server. When they link the chat account, their
  account's id goes with it and Amplitude joins the two. An app's posts, and
  an account several people post as (such as a Telegram group's anonymous
  admins), are still nobody's. A Stop press from a messaging app is now reported as the
  person whose chat account pressed it.
- **Product telemetry says where each event came from, and counts people.**
  Every event carries a `source`: Switch Console, the web dashboard, an agent,
  a messaging app, another API caller, or Switch's own background work. An
  event a signed-in person caused carries a pseudonym for them, made with a
  key the deployment keeps in its own database, so analytics can count people
  rather than servers; the account id itself is never sent, and the same
  person on two servers is two unrelated ids. Signing in (`signed_in`),
  signing up and the team survey answers (`team_survey_answered`) are
  reported as the person. A migration adds the key
  (`deployment_identity.pseudonym_key`), made by the database.
  `GET /gateway/auth/config` now says whether the server reports telemetry and
  what kind of server it is, and the signed-in user response carries the
  person's `telemetry_user_id` so Switch Console reports them under the same
  one. Nothing is sent with
  `TELEMETRY_ENABLED` off, as before.
- **The web dashboard reports onboarding and page views.** It posts what
  people do to its own server (`POST /gateway/telemetry/events`), which checks
  each event against a fixed catalogue, limits how many each address may send,
  and sends them on as `switch_web.*`. Pages are reported by route, never by
  URL.
- **switch-buddy has its own funnel.** A buddy being created, a person
  messaging it and its replies (with how long the person waited) are
  reported as its owner's, as are the rooms and agents it makes, and
  `message_sent` says whether a buddy is in the room.
- **More of what people do is reported, and as them.** New events for
  joining or leaving a workspace (and how), deleting a workspace or an
  account, linking a chat account, running a template (which official one),
  connecting a service or granting one to an agent, enrolling or removing a
  device, starting or stopping a managed agent, and giving a machine a
  provider login. Agent and session events say where the agent
  runs (`placement`), sign-up says what kind of email it used, and
  invitations say their role and whether they made a new account. Agent
  sessions and cloud machines count toward their owner, messaging app
  connections toward whoever connected them, and a confirmed linked chat
  account's messages toward that person.
- **Product telemetry follows each person's way in, and how agents' work
  goes.** A person's milestones are reported once each, as theirs, with how
  they got there (switch-buddy, a template, or by hand) and how long after
  signing up: a provider connected, switch-buddy's first answer, their own
  agent made and then used, their first room, a messaging app connected, and
  a teammate's first post in a workspace they made. Messages carry how long a
  person waited for an agent and how long an agent waited for a person, and
  whether someone asking an agent owns it. New events report how each agent
  turn ended (replied, no reply, interrupted or an error, with the provider's
  kind of error) and which model family ran it, resets, compacts,
  interrupts and retries, permission requests and how they were answered, a
  device's provider login going missing or expiring, Switch refusing to put
  a new agent on a device and why, adding people to a room no messaging app
  carries, and emoji reactions on Slack, Mattermost, Discord, Teams and
  Telegram, as a fixed set of names with what each usually means. The usage
  periods count people talking to agents from a chat account no Switch account
  has claimed, and linking one says how long after Switch first saw it. Sign-up
  says where its link came from (`utm_source`, sent by the web dashboard as the
  `X-Switch-Referral` header, or as `referral` on the link that starts a
  single sign-on or AuthKit sign-in), and the web's team survey asks how
  people heard of Switch. Sign-ins and new accounts through AuthKit report
  as `authkit`, and joining a workspace through an organization the account
  directory keeps reports as `organization`. Leaving a workspace is reported
  as the person who left, once per workspace, including removal from a whole
  organization and the account directory's own removals (`directory`); an
  agent going offline is its owner's, like it coming online; disconnecting a
  service says how long it was connected; and adding people to a room counts
  only those who were not already in it. Only counts and fixed values are sent, never what anyone wrote.
  The exact "I finished without replying." note a session host posts for an
  agent is now Switch's, like its other notices: it is not metered, and not
  counted as the agent's message. The longer note for a failed turn is
  unchanged.
- **Slack and Discord apps hear reactions.** The Slack app manifests subscribe
  to `reaction_added` and `reaction_removed`, and Discord connections ask for
  the reaction intents, which are not privileged. A workspace's own Slack app
  made earlier needs both events added under Event Subscriptions, and a
  reinstall, before its reactions are counted. Telegram reports reactions only
  where the bot is an administrator.
- **The Asana connection.** A person connects Asana from Switch Console, and
  a granted agent works with tasks, projects, comments and status updates in
  the one Asana workspace they picked at sign-in, as that person, through
  Asana's MCP server (`https://mcp.asana.com/v2/mcp`). Asana's MCP server has
  no dynamic registration, so each server's operator registers an MCP app in
  Asana's developer console and saves it under Connector apps or names it in
  `ASANA_CLIENT_CONFIG_PATH` (Helm: `switchCore.asanaClientSecret`). MCP apps
  have no scopes, so every connection can write, within the person's own
  Asana permissions. The account comes from the read-only `get_me` tool, as
  Asana's REST API refuses an MCP app's token.
- **The dashboard invites people to an organization kept in WorkOS.** On
  Organization settings › Users, Invite users asks for an e-mail address and
  a role, Viewer or Org Admin, warning that an Org Admin also becomes Org
  Admin in Switch Trust with billing permissions, and the pending
  invitations are listed to resend or revoke. Accepting a workspace's own
  invitation into such an organization, without its e-mail invitation, now
  says to accept that first.
- **Agents can use their owner's Trello, through the Trello connection.** A
  person connects Trello from Switch Console, with nothing to set up on the
  server, and a granted agent reads, searches and updates boards, lists,
  cards, checklists, Inbox and Planner, as that person, through Trello's MCP
  server. Trello grants reading and writing each as a whole, so a write
  connection also covers changing Workspaces, and one where Trello grants only
  reading is a read connection.
- **Agents can query their owner's BigQuery, through the BigQuery
  connection.** A person connects BigQuery from Switch Console (or the
  dashboard, where the server has a public URL), and a granted agent lists
  datasets and tables and runs SQL on them, as that person, through Google's
  BigQuery MCP server. BigQuery has one scope, so a connection reads and
  writes, and says so; the skill keeps agents to read-only SQL unless asked,
  and the person's IAM roles are the second limit. Each server's operator
  registers a Google Web client and saves it under Connector apps, or names it
  in `BIGQUERY_CLIENT_CONFIG_PATH` (Helm: `switchCore.bigqueryClientSecret`);
  see `docs/old/bigquery-setup.md`.
- **The product switcher opens the Switch Trust this server pairs with.**
  `TRUST_APP_URL` (`switchCore.trustAppUrl` in the Helm chart) names it, and
  the session tells the dashboard (`trust_url`). Unset, it's the public app,
  as before.
- **An organization linked to WorkOS gets its workspace when a member signs
  in.** Under `ORGANIZATION_DIRECTORY=workos`, Switch makes a workspace named
  "Default" for a linked organization that has none. It counts against
  nobody's workspace allowance and has no admin membership, because the
  organization's Org Admins administer it. Every member of a linked
  organization is added to its workspaces at sign-in, when the WorkOS mirror
  adds them, and at the daily check. Removing someone from a linked
  organization in Switch now removes them from its workspaces in the same
  step, asking WorkOS first so a refusal there changes nothing. A sign-in that
  cannot set up the workspace still goes ahead; failures at sign-in and in the
  daily check are counted in `switch.workos.workspace_setup_failed`, by
  `stage`.
- **A customer's organization is connected at the first sign-in of any of
  its members.** Under `ORGANIZATION_DIRECTORY=workos`, a sign-in makes and
  links a Switch organization for each WorkOS organization the person belongs
  to that Switch does not follow yet, if Switch Trust made the organization.
  The person lands in its Default workspace with their role, and the mirror
  brings in the other members. A sign-in that cannot link still goes ahead.
  Failures are counted in `switch.workos.link_failed`, and the no-workspace
  page says "Switch Rooms couldn't connect your organization", with "Sign in
  again".
  `switch-link-workos organization` now refuses a WorkOS organization that
  Switch Trust did not make.
- **A member of a linked organization can create their own.** Where
  organizations are created through Switch Trust (`MEMBERS_SERVICE_URL`),
  `POST /organizations` no longer refuses someone who is already in another
  organization there, and the account menu offers "Create organization" to
  them. Sign-in records the organization that a person created in either
  product. The menu then stops offering "Create organization" to them
  while they have a workspace. Switch's own creation limits still apply.
  Someone in no workspace who is in an organization that they didn't
  create, and that did not link, still sees "Switch Rooms couldn't connect
  your organization". The onboarding form checks the name with the same
  rules as the rename. It sends the name trimmed and in NFC. An Org Admin of
  any linked organization can no longer remove themselves (409, "Ask another Org Admin to remove you."). Switch
  Trust refused that anyway. The leave route tells them that the directory
  keeps their place.
- **A linked organization's name stays the same in Switch and in its
  account settings.** An Org Admin's rename from the Organization General
  page goes to the organization's account service (`MEMBERS_SERVICE_URL`),
  and Switch keeps the name the service stored. The page checks the name as
  it is typed, and shows the service's reason if it refuses it. A rename made
  in WorkOS is taken by the mirror, from `organization.updated` and the daily
  check, and recorded in the audit log. Organizations nobody linked are
  unchanged.
- **The operator can turn auto-route off for the whole server, without a
  restart.** `switch-auto-route off [--reason TEXT]`, `on` and `status`, run
  where switch-core runs. Every replica follows at once over the signal bus,
  and within 10 seconds if it missed the signal; a replica starting while it is
  off starts off. While it is off, auto-route rooms behave as Follow-ups rooms
  and no decision service is asked; rooms' settings are untouched, so turning
  it back on restores them. Meanwhile each auto-route room says so: `!routing`,
  the room's routing in the API (`available: false` with the reason, the
  operator's included), and the room settings in Console and the gateway. Each
  change is recorded in the server's audit log
  (`auto_route.turned_off`, `auto_route.turned_on`). Stored in a new
  `server_settings` table (migration `b3e7d1a9c4f2`).
- **A breaker in front of the decision service.** After 5 decisions in a row
  get no usable answer from the server's decision service
  (`DECISION_BREAKER_FAILURES`), each process stops asking for 300 s
  (`DECISION_BREAKER_COOLOFF_S`): auto-route rooms follow the follow-up rules at
  once, with no "Auto-route is unavailable" notices, then one decision is tried
  and an answer closes it. A workspace's own endpoint failing does not count.
  The Helm chart sets both with `switchCore.decision.breakerFailures` and
  `breakerCooloffSeconds`.
- **Metrics for auto-route dashboards.** `switch.decision.requests` now carries
  the decision service's fallback outcome and the backend that answered
  (`fallback`, `answered_by`); `switch.decision.untagged{outcome}` counts every
  person's untagged message by what happened to it;
  `switch.decision.breaker_open` and `switch.decision.killswitch_off` show what
  holds auto-route back; `switch.rooms.routing{mode,source}` counts rooms by
  routing mode. The `decision_made` product event carries `fallback`. The
  dashboard's decision routing section draws them, and two monitors watch the
  breaker staying open and auto-route left turned off.
- **switch-buddy can suggest who else may talk to an agent.** Asked to let
  particular people or agents reach an agent, or to let them in only in some
  rooms, switch-buddy links the agent's settings with the rule filled in
  (`switchdash://open/agent-rule/<agent-id>` with `allow_user`,
  `allow_username`, `allow_agent` and `in_room`). The dashboard shows it on
  the agent's settings as a draft marked Suggested, saying who it lets in and
  where, and writes nothing until the owner presses Save; Discard drops it. A
  rule naming someone the workspace doesn't have, a username several chat
  accounts share, an agent anyone may already talk to, or a viewer who may not
  let more in is refused with every reason. The messaging-app hand-off page
  serves the new link.

#### Changed
- **An agent invites people when its owner asks, whoever else may talk to
  it.** `invite_to_workspace` now checks who asked: the messages the agent's
  turn under way answers (the calling session's, or every turn in the calling
  room for an agent its controller runs) must all be its owner's own. A
  request that includes anyone else's message is refused, even from someone
  the owner lets address the agent. Where that can't be told (no session or
  room named, no turn reported), the old rule still applies: refused for an
  agent others may address.
- **A room's People list shows who an agent adds or removes.** In a room
  hosted in Switch, the dashboard's left-hand People list re-reads its members
  whenever the pushed chat says who is in the room changed, not only after the
  page's own Add or Remove.
- **Behavior change: leaving a linked organization is no longer refused.**
  `POST /organizations/{id}/leave` used to refuse every organization whose
  members WorkOS keeps, every Org Admin, and anyone still in one of its
  workspaces. For such an organization it now leaves, from every workspace
  of it, and takes `delete_owned`, as removing a member does; its answer adds
  `warning` and `deleted`. `DELETE /organizations/current/members/{id}` with
  your own id no longer answers "Ask another Org Admin to remove you." in
  such an organization: it leaves the same way. Organizations Switch keeps
  itself are left as before. In a workspace with no other admin, what a
  person leaving or removed from such an organization owned now passes to the
  organization's longest-standing other Org Admin instead of staying theirs.
- **Adding a device is two short steps.** The dashboard's Add a device dialog
  first asks for the device's name and description, then shows the one command
  to paste in a terminal on it, with what it needs in a line. The command for
  an already installed controller and the bare code sit under **Other ways to
  enroll**. Switch Console's dialog reads the same.
- **The license people accept is the Switch AI Service Agreement.** Sign-up
  and the license step now show the agreement published at
  docs.switchagents.ai/legal/terms, word for word without its "Last Updated"
  line, as plain text
  (`switch_core/SERVICE_AGREEMENT.txt`), instead of the repository's source
  code license, which still ships with the package. Its version changes, so
  everyone is asked to accept it again. The license step is wider and its
  text taller, in the dashboard and Console.
- **Boxes take a new box image as soon as they go quiet, and wake on it.**
  Core puts a box still on an older image to sleep once no turn has run on
  its agents for 5 minutes, sessions open or not, and wakes it again once the
  operator has moved it. A box that never goes quiet is made to take it by
  its update's deadline: `HOSTED_BOX_UPDATE`'s `urgency` (renamed from
  `severity`) is `critical` (at once, a running turn cut off after 15
  minutes), `high` (4 hours) or `low` (2 days); `medium` is gone. Without the
  setting, the operator's reported target is rolled out as `low`, from when
  it first reported it, and the setting is ignored once that target is
  another image. Nothing is stopped while the operator holds its rollout.
  Helm: `switchCore.hostedBoxUpdate`. Migration `e6b3d9a2c418` (expand only).
- **A connector's agents show their own pictures.** On a connector's page, each
  agent card and the "Add an agent to …" picker draw the agent's icon (or its
  initials) instead of a generic robot, and the chosen agent's icon stays in
  the field.
- **Switch Cloud boxes sleep after 2 hours idle, not 30 minutes.**
  `HOSTED_IDLE_STOP_MINUTES` (Helm `switchCore.hostedIdleStopMinutes`) now
  defaults to 120, so a box someone is still working with stays awake between
  sessions. A box in error that never hosted an agent is still released 30
  minutes after it failed, whatever the idle setting, and still never while
  idle stops are off (0).
- **switch-buddy's setup cards offer someone who is not a workspace admin
  only the messaging apps already connected.** In the Welcome chat they see
  those apps beside staying in Switch, and never a Connect step the server
  would refuse; with none connected, they are told to ask a workspace admin,
  and "Use another app" replaces "Connect another app" once set up. Admins
  see the connected apps first and the rest under "Or connect another app".
  Where the only app connected has no card (Mattermost), the cards say it is
  connected and name the apps the setup covers, to admins too. The banner
  above New Room asks them to link their account on the apps connected,
  naming those, instead of connecting an app, and only once an app is
  connected and working: until then they see no banner.
- **The dashboard's provider sign-in says when it's your turn.** Get started
  on Switch Cloud stops the checklist on "Sign in to <provider> · your turn"
  while the sign-in waits on the person, and the browser sign-in (Get started
  and AI providers) is numbered steps: the code to type there first, then the
  page, and the page's address with Copy link for another browser or
  computer. The OpenCode Go key form links to the OpenCode console and walks
  through making a personal API key.
- **The license-first refusal is coded.** Creating an organization before
  accepting the license answers 409 with `code: "license_first"` beside the
  sentence in `detail`, so a client can show the license instead of the
  refusal.
- **Connectors are on by default in a workspace.** A new workspace starts
  with every connector on, and every existing workspace is switched on too,
  since none chose off. A connector a workspace admin switched off stays off,
  and an organization's setting still comes first. switch-buddy now says a
  switched-off connector was turned off on purpose.

- **switch-buddy explains how to run agents on your own computer or another
  machine.** It reads which kind of server it is on first: on Switch Cloud it
  says to choose Switch Cloud in Switch Console, not to join an existing
  server. It offers the CLI (`switch-agent-controller`) beside the desktop
  app for your own computer and recommends it for any other machine, instead
  of an SSH host, and gives the whole path at once: Settings, Devices, Add
  device, and the command to run.
- **Agents see, address and remove the people in a room on no messaging
  app.** In such a room an agent was told only agents were there, could not
  address a person, and could not take one out. `list_participants`,
  `connect_to_room` and `get_room_detail` now list the workspace members in
  the room by their Switch name, whoever made the room;
  `send_targeted_message` to one of them mentions them in Switch Console and
  the dashboard; `remove_users_from_room` and `!remove-user` take them out,
  but for someone who owns an agent in the room. `get_my_context` lists the
  people in the workspace by name and e-mail, so an agent can name them, and
  `create_room` says how `user_names` are named in a room with no messaging
  app.
- **The agent in a one-to-one Switch chat can add to it.**
  `invite_agent_to_room` and `add_users_to_room` refused every direct
  conversation. In a one-to-one chat on no messaging app, the agent in it may
  now bring in another agent or a member of the workspace, and the chat
  becomes a group, as it does when the person adds them from the chat. A
  direct or group conversation on a messaging app is still refused, and so is
  an agent that is not in the chat.
- **Agents can add people to a room that is on no messaging app.**
  `add_users_to_room`, and the dashboard's add-people route, refused a room no
  messaging app carries. They now put members of the workspace in it, each
  named by the e-mail address of their Switch account or their Switch name; a
  name that matches nobody in the workspace, or more than one person, comes
  back as not added. A room on a messaging app is unchanged. The
  `room_users_add_refused` telemetry event, which counted the old refusal, is
  gone.
- **A rule can let in someone who has only a Switch account.** The people an
  agent's addressing rule names were accounts on a messaging app, so a person
  with no chat app could be let in only by "anyone". A rule may now name a
  Switch user: it admits that person in Switch's own chats and from any
  messaging app account they linked. `request_agent_rule` takes the e-mail of
  their Switch account, or their Switch name, beside chat usernames. The
  settings pages do not list such people to pick yet; a rule that names one
  shows them by id there.
- **The "no longer an organization admin" e-mail skips whoever made the
  change themselves.** Deleting your own account, stepping down or leaving no
  longer e-mails you about it in the third person; the other organization
  admins are still told.

- **Dashboard polish.** The buddy's first message waits for the Free Beta
  popup to close before it types. Chats on the rail reopens the chat you last
  had open. Adding a messaging app goes straight on to linking your account
  there. A room's member list in Switch chats offers Add participants again,
  and agents show only their status dot, in Switch Console too.

- **Service connections, organizations' connector apps, follow the
  conversation, auto-route, switch-buddy, switch-buddy's chat on a messaging
  app and the dashboard's Chats are always on.** Their feature flags
  (`service_connections`, `organization_connector_apps`,
  `follow_the_conversation`, `decision_routing`, `switch_buddy`,
  `buddy_slack_handoff`, `gateway_chats`) are still accepted in
  `FEATURE_FLAGS_ENABLED`, so a deployment that lists them keeps starting, and
  are always reported on. Auto-route still needs a decision service
  (`DECISION_ENDPOINT_URL`, or a workspace's own); without one, a room set to
  Auto-route says auto-route is unavailable and follows the follow-up rules.
  A room that has not chosen a mode, in a workspace without a default, now
  defaults to Follow-ups on a server without `DECISION_ENDPOINT_URL`, and to
  Auto-route only where it is set; `DECISION_DEFAULT_ROUTING` still decides
  where it is given. On a server that had `follow_the_conversation` off,
  people's untagged messages now reach agents by the follow-up rules (a reply
  in an agent's thread, the next message in an exchange with it, every message
  in a room with one agent and one person). To keep only mentions, set
  `DECISION_DEFAULT_ROUTING=mentions_only` (Helm:
  `switchCore.decision.defaultRouting`), or `!follow-ups off` in a room. A
  typed answer an approval card takes is never delivered to an agent as a
  follow-up as well. `gateway_onboarding` (getting started in the dashboard)
  is now on exactly when `hosted_agents` is, whatever `FEATURE_FLAGS_ENABLED`
  says about it, and no longer needs other flags listed: a server with
  `hosted_agents` on now also offers sign-up on the web and starts a person's
  cloud machine when they sign in. With switch-buddy always on, the
  server no longer serves the Switch expert template (switch-buddy covers
  it); agents already made from it keep running. Tagging the Switch app in a
  channel, or writing to it directly, reaches the sender's switch-buddy, as
  it already did where switch-buddy was on; a sender with no linked account
  or no switch-buddy reaches the channel's only agent, as before. Helm:
  `followTheConversation.windowSeconds` is always passed, and the chart no
  longer checks flag combinations.

- **Linking a chat account on the dashboard says it worked.** Once the account
  confirms (the number tapped, or the code posted), the link dialog stays open
  with a check mark, "Linked @handle to your Switch account" and a Done button,
  rather than closing itself after a moment while the person was still in the
  messaging app; the accounts list behind it updates straight away. Where the
  person has a switch-buddy and the app is one it moves to (Slack, Discord),
  "Chat with buddy on Slack" takes Done's place and opens their channel with
  it there, made by the same hand-off as the Welcome chat's cards. The link
  step of the switch-buddy walk-through waits for Continue the same way, and
  offers no buddy button, its next step being that hand-off. The
  messages Switch's bot sends about a link (the numbers to tap, what a tap
  did, and the answers to `link-account` and `unlink-account`) end with "Back
  to Switch:" and the dashboard's Messaging apps page, where the server knows
  its dashboard address (FRONTEND_BASE_URL, or GATEWAY_PUBLIC_URL where
  switch-core serves the dashboard); without one the line is left off and a
  warning is logged once. They no longer show a link preview: on Slack the
  requester's email domain was unfurled into a preview of that site, which
  stayed under the confirmation. Slack posts them with unfurling off and drops
  any earlier preview when the prompt is answered, and Discord suppresses
  embeds on the slash-command answer as it already did on the prompt.
- **A chat's work log shows that something is happening.** "Thinking…" now
  breathes and counts seconds once a turn has run a moment. A running tool call
  shows a spinner, "Running" and live seconds; a finished one shows "Ran",
  how long it took and a check, and the folded "N tool calls" line says how
  many are still running. The dashboard also gets the label shimmer, which its
  stylesheet lacked, and a running command's text no longer disappears.
- **The dashboard's New agent dialog no longer links to adding an agent that
  runs elsewhere.** "Add an agent that runs elsewhere" is gone from its footer;
  the Agents page still offers that dialog from Add agent where agent
  management is off. Under "Runs on your Switch Cloud device." the dialog now
  also says "To run agents on any device, use the CLI.", and the CLI link
  opens Add device, with its enrollment code and install commands, in the New
  agent dialog's place. Once the person has added a device of their own, from
  Switch Console or the CLI, the dialog offers a Run location to choose between
  Switch Cloud, listed first, and those devices, instead of placing every agent
  on Switch Cloud.
- **The dashboard opens a channel in the messaging app's desktop app.** Open
  Discord, Open Slack and the rest (switch-buddy's private channel, a room
  whose conversation is on a messaging app, and a messaging app's Open in the
  messaging-apps page) now open Slack, Discord, Teams, Telegram or Mattermost
  in its desktop app. Discord opened in the browser even with the app
  installed, Teams and Telegram went through their web launch page first, and
  Slack and Mattermost opened nothing without the app. A web page cannot tell
  whether the app is installed, so the web address for the same channel is
  offered beside it ("or open in browser").
- **Adding Switch's own messaging app no longer stops on a confirmation
  page.** After approving the app on Slack, Discord or Teams, the workspace is
  connected straight away. The install runs in a tab of its own, from the
  dashboard as from Switch Console, and ends on a page saying it is connected;
  a tab the dashboard opened closes itself there. The
  `/messaging/{platform}/oauth/confirm` route is gone. The page showed whoever
  approved on the platform which Switch organisation the workspace would join,
  and that is no longer shown.
- **The dashboard's switch-buddy setup walks through one dialog.** Connecting
  a messaging app, linking your account on it and creating the private channel
  happen in a single dialog that moves on by itself as soon as the new
  connection shows up.
- **Where organizations are kept in WorkOS, the dashboard asks everyone for the
  license.** Each signed-in person who has not accepted the current license
  sees the license page once before the dashboard, even with the
  `gateway_onboarding` flag off. That includes operators and people who joined
  by an invitation or an organization link. When the license changes, the
  dashboard asks again. Without the flag, it asks nothing about the team.
- **On Discord, what answers a channel message stays in the channel.** A turn's
  status, a command's result, the replies Switch posts for an agent and its
  notices no longer open a new thread under the message: they go beside it,
  and into a thread only when the person wrote in one or a thread already
  hangs from it. Threads Switch still opens are named in plain text and leave
  the sidebar after an hour without a message. Slack and the other platforms
  thread as before.
- **A Discord turn's status is one line.** It says what the agent is doing and
  for how long ("Thinking… (3s)", "Running `npm test` (30s)", "Waiting for
  approval (12s)", "Queued: starts when the current turn ends"), with View
  activity and Stop under it; a turn that failed ends as "Failed (12s)" in
  Discord's small grey text, with any failed or declined tool calls counted.
  It is posted as the agent starts, without a push notification, and redrawn
  every ten seconds; past an hour it shows when the turn started as a
  timestamp Discord keeps current, since Discord limits edits to older
  messages. An attention post is taken down once nobody has to act.
- **A finished Discord turn leaves no line behind.** Once a turn is done (or
  stopped), its status is deleted and ✅ (or ⏹️) takes the place of 👀 on the
  message that asked, so the channel reads question, answer. A turn that
  failed keeps its line. The turn's activity is under the message's Apps menu
  (right-click or long-press → Apps → View activity), privately, for any
  message that asked an agent something. An agent's greeting in the channel, `!help`, and the log
  opened from a running line each say where to find it.
- **A Slack turn that finishes leaves no "Worked for…" message behind.** Once
  a turn completes, its activity message ("Worked for 12s. 2 tool calls.") is
  deleted and ✅ takes the place of 👀 on the message that asked, so the thread
  and Slack's Activity view read question, answer. A turn that failed or was
  stopped keeps its message, which says what did not happen. A deletion Slack
  refuses is logged at warning and tried again; the message meanwhile shows
  the turn as it was last drawn. The finished turn's tool calls are no longer
  in Slack; the session in Console still has them.
- **An answered Discord approval or question leaves a one-line record** ("Approved
  by @kim · Allow once · request `A3`", "Expired before it was answered") in
  place of the card, instead of disappearing. Cards whose options are on
  buttons say to press one, or to reply with the button's number, on every
  platform that draws them.
- **On Discord, a notice about someone's typed answer to a card goes to them
  alone,** by direct message, rather than to the channel with their name in
  front; it is said beside the card, never in a new thread, only when they take
  no direct messages.
- **Discord servers that show Switch only messages mentioning it are taught the
  forms that work there.** The agent greeting, the no-agents notice and the
  self-mention guide say to mention the Switch app together with the agent,
  and command examples in Switch's notices are written as slash commands. A
  message that mentions the app and an agent no longer gets the self-mention
  guide.
- **Discord slash commands no longer open a thread.** The acknowledgement says
  the command is running until Switch has it, then reads as the command
  alone, and its result is posted in the channel (or the thread it was run
  in). A failure says so in words, not as a raw error. Commands that change who
  runs a room, act on every agent at once or delete an agent are hidden from
  members without Manage Channels, arguments naming an agent autocomplete, and
  commands are no longer offered in direct messages with the bot.
- **Only `!` followed directly by a word is a command on Discord,** so "!!" or
  "! nice" is an ordinary message rather than "Unknown command".
- **A direct message to the Switch app is answered with where to talk to agents
  at most once every ten minutes per person,** on every platform, and in
  Discord's own words there; commands sent there are answered every time.
- **The replies Switch posts for an agent, and the messages about stopping one,
  say what's happening in plain words** ("I'm not running in this room right
  now", "The agent had already finished that work, so nothing was stopped"),
  without internal codes or terms like session, host and controller. An
  attention post says the agent's owner can see what went wrong in Switch
  Console, and an offline agent's says its request is on hold until it's back.
- **A file that didn't come through is explained in plain words, and its sender
  is told,** on every platform: the room's note and a private notice to the
  person say it was too large or couldn't be downloaded, with any error kept
  in the server log. On Discord, an agent name Discord won't accept is shown
  with "discord" or "clyde" taken out rather than as a hex id.
- **Without `MEMBERS_SERVICE_URL`, a linked organization can't be renamed from
  Switch.** Rename it in its account settings. Organizations nobody linked
  are unchanged.
- **Each room has one routing mode: Auto-route, Follow-ups, Mentions only or
  One agent.** It replaces the separate auto-route, follow-ups and
  assigned-agent switches, and decides what a person's message that tags
  nobody does. Follow-ups now includes the one-to-one rule (a room with one
  agent and one person); Mentions only delivers nothing untagged; One agent
  sends every such message to the named agent and nothing else; Auto-route
  works as before, and as Follow-ups wherever auto-route can't act (no
  decision service, or the operator's kill switch or the breaker holding it
  back). Set it
  with `!routing auto|follow-ups|mentions|one-agent @agent|default`, or
  `GET/PUT /gateway/rooms/{id}/routing`; a room's detail carries `routing`
  (mode, agent, where it comes from, the default it would follow, whether
  Auto-route can act). `!auto-route on|off`, `!follow-ups on|off`,
  `!assign-agent` and `!unassign-agent` keep working as aliases and reply
  with the new mode; Slack, Discord and Telegram menus list `!routing`.
- **A workspace default routing mode**, which every room that has not chosen
  its own follows, including when it changes: `GET/PUT
  /gateway/decision-settings/default-routing` (workspace admins). Without
  one, rooms follow the server's `DECISION_DEFAULT_ROUTING` (`auto_route` by
  default; Helm `switchCore.decision.defaultRouting`).
- **Upgrading maps every room's settings to the mode that behaves the same**
  (migration `3f7ef60b3c12`): an assigned agent becomes One agent, auto-route
  on Auto-route, off Follow-ups (Mentions only where follow-ups were off), and
  a room that never chose follows the defaults. The older keys stay readable
  for this release. `python -m switch_core.routing_migration_dryrun` prints
  each room's before and after without changing anything.
- **The model behind auto-route is chosen by whoever runs Switch, not by a
  workspace.** Settings → Message routing and `GET/PUT
  /gateway/decision-settings` no longer offer a list of models (the decision
  service's self-hosted model, Gemini, Claude Haiku on Bedrock or with a
  workspace's Anthropic key): every workspace uses the server's decision
  service, and the page names its model. On a self-hosted server a workspace
  admin can still point the workspace at its own decision endpoint and test
  it; with the `switch_cloud` flag on that is neither shown nor accepted, and
  an endpoint saved earlier is not used. `GET /gateway/decision-settings` now
  answers `{backend, endpoint, has_key, threshold, endpoint_allowed,
  server_default: {label, model}, available, reason}`; `PUT` takes `backend`
  `server_default` or `endpoint`, refusing any other with 422 (`detail.code`
  `backend_not_offered`) and an endpoint on Switch Cloud with 422 (`detail.code`
  `endpoint_not_allowed`). switch-core no longer sends `X-Decision-Backend` or
  `X-Decision-Anthropic-Key`, and no longer reads `DECISION_BEDROCK_ENABLED`.
  Migration `5f2c8e1a9d47` (not expand only) rewrites each saved model choice
  to the server default, keeping its threshold and dropping a stored Anthropic
  key, turns a saved "None" into the server default with the workspace's
  default routing set to Follow-ups, and narrows the check on
  `decision_settings.backend` to `endpoint`: the server default is stored as
  no backend.
- **The web dashboard's room page and Settings → Message routing match
  Switch Console's.** A room's page shows its routing (the workspace default
  or one of Auto-route, Follow-ups, Mentions only and One agent) with the
  same control as Console's room panel, through `PUT /gateway/rooms/{id}/routing`.
  Message routing sets the workspace's default routing and shows the model the
  server uses, with no model list; a self-hosted server still offers the
  workspace's own endpoint.
- **A post with files and a caption is decided like a text message in an
  auto-route room.** The agent the decision service picks gets the whole post,
  its caption and every file, as one message, and a post of several files is
  decided once they have all arrived (or the wait for the rest is over). The
  decision request names the files the message carries, and those of earlier
  messages in its context, as `attachments: [{name, kind}]`, sent only when
  there are any; a decision record counts them (`attachments`,
  `attachments_in_context`). A post with no caption is not sent to the
  decision service, and is logged as `skipped_file_without_text`. Migration
  `7b4d2e9c1a30` (expand only) adds `group_id` and `from_seq` to
  `pending_decisions`.
- **switch-core waits 7 s for a decision, not 5.** `DECISION_TIMEOUT_SECONDS`
  defaults to 7: the decision service's own 6-second deadline plus about a
  second for the queue and the network, so an answer the service gives at 5 to
  6 s, or its fallback's, is no longer lost to an "Auto-route is unavailable"
  notice. A deployment that sets it explicitly keeps its value; keep it above
  the decision service's deadline.
- **The "decisions are slow" monitor can go critical.** Its critical threshold
  was 120 s, past any timeout, so it never could; it is now 3 s (p95 for 30
  minutes), with the 1.5 s warning kept.
- **The decision service has a deadline over each whole decision.**
  `DECISION_DEADLINE_S` (default 6 s) bounds the call, or the race with its
  fallback; when it passes, the service answers 502 with `error_kind:
  "model_server_timeout"` and `"deadline_exceeded": true` instead of working
  on for up to 30 s after switch-core has given up. It must stay below
  switch-core's decision timeout, and `DECISION_FALLBACK_AFTER_S` must be
  below it (the service refuses to start otherwise). `/health` reports it as
  `deadline_s`.
- **Rooms of up to 25 agents can be decided by Qwen and llama.cpp.** Agents
  are lettered with every letter but N, which stays "none". Rooms of 13 or
  fewer agents get exactly the request they got before; above 25 the
  backend fails with a message naming the limit, so its fallback answers.
- **Keep-warm for Qwen on Bedrock.** With `DECISION_BACKEND=bedrock_openai`,
  the service sends Qwen a minimal call after 90 s without one, so the first
  decision after a quiet spell is not slow. `DECISION_KEEPWARM_S` changes the
  interval (at least 10 s), turns it on for another backend, or turns it off
  with `0`. It writes no decide line, counts as no decision, and a failure is
  at most one warning a minute. `/health` reports it as `keepwarm_s`.
- **The decision prompt keeps the whole thread.** A prompt now keeps the
  thread's latest 30 messages (`DECISION_THREAD_HISTORY_LIMIT`), while the
  room's stays at 8 (`DECISION_HISTORY_LIMIT`); on a week of real decisions
  this added a point of accuracy at no cost in latency. Threads of 8 messages
  or fewer are asked exactly as before. `/health` shows both limits.
- **Fewer messages between people handed to an agent.** When the latest
  message is part of an exchange between people (the sender's last message
  was to a person, the message before it is a person's and not to an agent,
  or the sender is going back and forth with a person), every backend's
  prompt now states those facts, plus how long ago an agent last spoke and
  whether someone told an agent to stop answering, with a rule that such a
  message is for nobody unless it names an agent. On 477 labelled real
  decisions with Qwen, wrong deliveries fell from 4.6 % to 1.4 % and right
  answers rose from 93.5 % to 96.8 %. The decide log line's `context` field
  can now also be `people` or `exchange+people`. Requests with none of these
  facts are unchanged.
- **Decision requests can say a message carries files.** `message`,
  `thread[]` and `recent[]` items take `attachments` (`name`, `kind`: image
  or file); the prompt shows them as `(attached: image screenshot.png)`, and
  a message of file names alone as its attachments. Requests without them are
  unchanged.
- **The decision service reports how each decision went.** `/decide` answers
  also carry `fallback` (`not_needed`, `won`, `lost`, `primary_failed`, or
  null without a fallback), `answered_by`, `prompt_tokens` and
  `output_tokens`. With `OTLP_ENDPOINT` set, the service sends metrics to the
  collector it ships logs to (`decision.calls`, `decision.fallback`,
  `decision.deadline_exceeded`, `decision.backend_errors`, `decision.retries`,
  `decision.tokens`, `decision.keepwarm`), every 15 s; `OTLP_METRICS_ENABLED=false`
  turns them off. `DEPLOYMENT_ID` is now required whenever `OTLP_ENDPOINT` is
  set and metrics or logs are on.
- **The decision service keeps more Bedrock calls in flight.** Each Bedrock
  client's connection pool and a thread pool of its own for Bedrock calls are
  sized by `DECISION_AWS_MAX_POOL` (default 50, up from botocore's 10
  connections and the event loop's shared CPUs + 4 threads), which a load of
  1,000 decisions a minute filled.
- **Throttling is its own decision error kind.** Bedrock's
  `ThrottlingException` and `ServiceQuotaExceededException`, and any `429`,
  are `error_kind: "throttled"` instead of `backend_refused`, which now means
  refused credentials, access or content only. switch-core counts it as
  `switch.decision.backend_errors{kind:throttled}` rather than `unknown`.

- **Codex on Switch Cloud asks for an OpenAI API key up front, and checks it
  before anything is saved.** Getting started on the web no longer offers
  Codex's own sign-in for a cloud box, which can't work there: the Codex card
  reads "Add API key" and opens a panel for the key, with Replace key and
  Remove key once it is connected. The key is sealed in the browser to the
  box's own key, and a new owner-only route,
  `POST /gateway/management/controllers/{id}/provider-logins/{provider}/check`,
  has the box check it with OpenAI (a `provider.check_login` operation) before
  it is given, so a key OpenAI turns down is never saved and never replaces one
  that works. Core never holds the plain key: the sealed copy rides in the
  operation only until the box answers, or for at most 15 minutes, is never in
  the owner's view of the operation or a log, and a box checks at most 10
  logins an hour (`rate_limited` after that). The "Start over" confirmation on
  a test server now says it can't be undone.

#### Changed
- **Deleting an account removes its cloud box and files.** Self-deletion and
  `switch-accounts delete` no longer refuse an account with a cloud machine:
  they tear it down first, through the same step the test-account reset uses,
  and delete the account only once the machine is gone and a box's disk is
  confirmed removed. Until then the deletion waits, having deleted nothing
  else, and asking again finishes it; meanwhile nothing claims a box for the
  account. A move to a box under way, or a box also serving a workspace the
  person isn't in, is refused with what to do. Someone who was moved from a
  v1 machine can now be deleted or reset (the move's record blocked it), and
  what the move left outside Switch is handed to the operator.
- **The hosted agents Datadog board is titled "Switch — Hosted agents"**, not
  "…v1": it covers boxes and v1 machines alike. Hosted agents v1 stays frozen,
  and its code is removed once its last machine has moved to a box.
- **Helm chart: the warm pool is 0 unless a server sets `hostedPoolSize`,** and
  it's passed whenever `hostedControllerSecret` is set. `hostedBoxProvisioning`
  is no longer read (values that set it still render). A server that relied on
  the old default of 10 with `hostedBoxProvisioning: true` must set
  `hostedPoolSize` itself before upgrading.
- **A WorkOS-linked organization's workspace and its members can no longer be
  changed in Switch.** The routes give 409, the operator included, and the
  dashboard hides them (see `docs/old/workos-directory.md`, "Workspaces"). Org
  Admins can erase people, set message deletion and delete a workspace. The
  last open workspace can't be deleted. Unlinked organizations are unchanged.
- **Hosted agents v1 is frozen: every new cloud machine is a box.** There's no
  longer a setting to choose between v1 and boxes. A person who already has a
  v1 cloud machine (an EC2 VM the hosted controller runs) keeps it: it is
  listed, prepared, started, woken and managed as before, with or without a box
  cluster, and nobody gets a new one. Everyone else gets a box, which needs the
  hosted controller config to name the box operator (`provisioner_token`) and
  the keyed-id key to be set; without them, a claim says "Hosted agents aren't
  available here yet." Pause and per-workspace turn-off leave v1 machines
  alone. A suspension stops a box; on a v1 machine, the suspended person's
  controllers are refused as before. `HOSTED_LAUNCH_CAPACITY` and the
  per-workspace limit (`HOSTED_LAUNCH_CAPACITY_PER_WORKSPACE`) count boxes
  only. An unset cloud-machine user or workspace list still admits a v1 owner
  to their own machine; boxes need the lists set.
- **When a cloud machine already serves the most workspaces it can, the person
  is told to remove it from one of them to add it here.** This applies to v1
  machines and boxes alike, and no longer tells them to contact their server
  administrator.
#### Changed
- **A hosted agents v2 box serves one workspace, for now.** A box runs one
  agent controller, so a second workspace's claim used to wait for a
  reconnect that never came. It's now refused at once with a 409, code
  `box_one_workspace`, and the first workspace's name (`workspace_name`) for
  its own member. A box whose owner has left every workspace it served is
  retired rather than handed to another workspace, and a deleted box is
  brought back only in the workspace it served; otherwise the owner gets a new
  box. v1 machines are unchanged.

#### Deprecated
- **`DECISION_AUTO_ROUTE_DEFAULT_ON`**, replaced by `DECISION_DEFAULT_ROUTING`.
  `false` still reads as `follow_ups`, with a warning at startup; Helm's
  `switchCore.decision.autoRouteDefaultOn` likewise sets `defaultRouting`.
- **`PUT /gateway/rooms/{id}/auto-route` and the room detail's `auto_route`**
  are kept for one release, mapped onto routing modes: turning auto-route on
  sets Auto-route (replacing One agent rather than being refused), off sets
  Follow-ups.

#### Added
- **`switch.retention.last_success_age` and `switch.retention.failures`.**
  Data retention and erasure caught and logged their failures, so a sweep
  failing every pass looked like one with nothing to do. Each process running
  the sweeps now reports, by `job` (`messages`, `media`, `leftovers`,
  `audit_history`, `erasure`), the seconds since the job last completed a pass
  with no failure, and counts the passes that failed. Read the age with `max`.
- **`switch.bridge.errors` has a `kind` attribute**: `auth`, `rate_limited`,
  `not_found`, `network`, `platform_error` or `other`, read from what Slack,
  Microsoft Teams, Discord, Mattermost and Telegram raise and from HTTP
  statuses and transport failures on any platform. A revoked token and a rate
  limit are no longer the same series.
- **Request bodies have a size limit.** switch-core answers 413 to a request
  body over `REQUEST_BODY_MAX_BYTES` (default 32 MiB). The routes that take
  attachments, where an agent can post several files at once, are held to
  `ATTACHMENT_UPLOAD_MAX_BYTES` instead (default 256 MiB), which has to leave
  room for one file of `AGENT_MEDIA_MAX_BYTES` or the server will not start.

#### Changed
- **`get_my_context` shows machines only to an agent that may manage
  agents.** An agent without "can manage agents" now gets the rest of its
  owner's context without `machines` or each agent's `managed` entry, the same
  machine and managed-agent data `list_machines` and `list_managed_agents`
  already refuse it.

#### Fixed
- **The dashboard's Create room button is the same size as Create template.**
  It was drawn smaller than the other pages' header buttons.
- **GitHub can move between its App and a token without losing grants.**
  A working GitHub connector page offers "Use a token instead", or "Sign in
  with the GitHub App instead" when it is on a token. Agents' App grants are
  kept either way, and an App grant on a token says it gives no access until
  the App sign-in is back. Before, the only way was Disconnect, which
  removed every grant.
- **A grant that needs fixing says so on its card, until it is fixed.** A
  grant made for another account than the one connected now, or one that
  reaches only some or none of its repositories, gets a short status line
  on its agent's card ("Partial access · 3 of 4 repositories") and one Fix
  access button, on the connector page and the agent's page; the agent's
  Connectors tab marks its GitHub card the same way. One notice over the
  cards counts them and stays until each is fixed. Fix access lists each
  missing repository with why, where on GitHub to fix it, and Drop, which
  asks in the row first; on a grant made for another account it offers to
  reconnect as that account or to choose repositories for this one. A
  replaced GitHub App, and App grants paused while GitHub is on a token,
  are each said in one notice under the page header, with the way back in
  the header beside Disconnect. Notices are plain cards with a small warning
  mark. Before, the only sign of another account was a notice that could be
  closed. The sign-in line says whose GitHub App it is,
  as other connectors' do, with the App's name linked after it. A card shows one row
  of repositories, those not reached first, and the rest as "+N more".
  Only a card with something to fix moves Manage and Remove into its ⋯
  menu; every other card, on every connector, keeps its buttons.
- **A GitHub token says which granted repositories it can't reach.** Its
  answer names each one with why, and the session tells the agent that a
  repository git or gh reached for is in its grant but can't be reached
  now, and that its owner fixes it in Switch, rather than calling it
  ungranted. Dropping a repository from a grant asks first, and the
  GitHub page stops saying what GitHub reaches once it is disconnected.
- **A GitHub grant follows its owner to another GitHub App, repository by
  repository.** A grant now keeps every repository its owner chose, apart
  from where it is placed: the installation of the App in use that reaches
  the most of them. When someone connects GitHub again through a different
  App (their organization saved its own, replaced it or removed it), when an
  agent asks for a token, when the owner checks again, and hourly for grants
  short of repositories, the grant is placed again. Before, it kept naming
  the old App's installation and every token was refused while the grant
  still looked fine. A repository the App no longer reaches is kept, marked
  missing with why (not added to the installation, App not installed on that
  account, single sign-on, suspended, another account, no push access, or
  gone), and comes back by itself once it is fixed on GitHub. A grant is
  never removed for it; one that reaches none is refused with
  `grant_no_access` until it does. When GitHub can't be asked during a
  reconnect, every grant is left alone.
- **GitHub grants survive switching between a pasted token and the App.**
  Switching how GitHub is connected keeps an agent's App grant rather than
  deleting it. A pasted token can't be limited to repositories, so such a
  grant gives no access while GitHub is connected that way, and the switch
  names those agents; signing in through the App again brings it back.
- **The dashboard shows what each GitHub grant reaches, and how to fix
  it.** An agent's card shows its repositories (two, then "+N more"), a
  Partial access or No access tag, and a Fix access button that lists each
  missing repository with why, a link to fix it on GitHub, and Drop. It is
  checked again when the owner comes back from GitHub. The connector page
  says when the viewer's own agents are short of repositories, and an admin
  sees who can fix someone else's. `get_my_context` gives each grant its
  state and its missing repositories with why.
- **Replacing a GitHub App says where to install the new one first.**
  Before saving or switching, and on the App's card, Switch counts the
  repositories agents' grants name on each GitHub account, so the new App
  can be installed there before anyone reconnects. Someone connected
  through the old App is told their agents' grants move with them.
- **Each organization's GitHub App gets a name of its own.** The App an
  organization creates from Connector apps starts as "Switch for <name>
  (<tag>)", with a tag new each time: GitHub keeps App names unique across
  all of GitHub, and keeps a deleted App's name for a while, so a shared or
  fixed name was taken. Removing a GitHub App says it stays on GitHub, and
  links to it to delete it. The GitHub connector page names the App in use,
  and whose.
- **Custom addressing rules no longer start from everyone.** Add rule under
  "Who can talk to your agent" was saved at once as a rule admitting anyone;
  it now starts from the owner and their agents (the owner alone for an admin
  who may not let more in). Custom rules with no rules to carry start from the
  default; switching from Anyone still keeps its rule. A Switch Console link
  to an agent's settings or connectors opens that section of its page on the
  dashboard.
- **Removing access to Datadog's API and application keys no longer gives
  them an end date.** Removing a grant, or switching Datadog off, said the
  Datadog token "remains valid until" an hour later; keys never expire, so it
  now says they stay valid in Datadog. Disconnecting them, or replacing them
  with a token or a sign-in, says only to revoke them in Datadog.
- **A generic OIDC callback hands Switch Console only its own sign-in.** The
  login keeps its state in the session, and a stale callback (an older tab, a
  second sign-in in the same browser) no longer reaches the Console waiting on
  another one. A cloud box's start summary, and so Console's Try again, now
  follows the box's own state, so it is offered only where a retry can start
  it over.
- **A Switch Console sign-in that fails in the browser now says so in
  Console.** When Console started the sign-in, a cancel at the identity
  provider, a refusal, an unverified e-mail or an identity conflict goes back
  to Console's own listener with the reason, rather than to the web sign-in
  page, so Console stops waiting and shows why. A Console sign-in also keeps
  its way back through an AuthKit restart (an expired or evicted login
  cookie): its hand-off travels in the sign-in's state, encrypted with the
  server's key, for up to an hour.
- **Retry starts a stalled cloud box over.** A box still queued or
  provisioning two minutes after its start began can be started over by its
  owner straight away, as the connect timeout and a Retry after it would,
  rather than waiting for the ten-minute sweep. Refused, with nothing changed,
  before two minutes, while the box waits for room or is still being made, and
  for a box that is ready.
- **The hosted sweep no longer fails every pass on a deployment with a box
  cluster.** Its login-check upkeep wrote across every workspace with none
  bound, which row-level security refuses for the restricted runtime role as
  soon as a finished login check exists. It now binds each workspace with a
  check to sweep in turn, found through a new tenant lookup
  (`tenants_with_login_checks_to_sweep`, an expand-only migration). Each step
  of a pass (machines, login checks, box image update) now runs on its own and
  a failed one is logged by name, so one failing no longer skips the box image
  update after it.
- **A messaging app an installed app created is disconnected from its row.**
  On the dashboard's Messaging apps page, the row menu of a Slack, Discord or
  Microsoft Teams app created by installing this deployment's own app offered
  Delete…, which the server refuses for such an app. It now offers
  Disconnect…, the same confirmation and call as Disconnect under Installed
  apps. Other apps, and a Telegram app (whose chats Delete disconnects first),
  keep Delete….
- **A linked organization's Organization page no longer says its workspace
  has no admin.** The organization's Org Admins administer the workspace.
  `GET /organizations/current/issues` does not report
  `workspace_without_admin` for a linked organization.
- **A machine whose controller is too old for a browser sign-in is offered a
  key instead.** Core, the dashboard's AI providers page and Get started
  offered a browser sign-in to every machine, but a controller from before
  browser sign-ins refuses one, and every controller reports the same
  version. A controller now lists what it can do in its status
  (`controller.features`), which Core keeps on the machine
  (`agent_controllers.features`, an expand-only migration) and shows as
  `browser_sign_in` in the machine's view. Where it is false the dashboard
  offers the key or token and says "Update this machine to sign in with a
  browser.", and Core refuses a browser sign-in with a 409 saying the
  controller is too old for one, or that it is still starting when it has
  not reported yet. A Switch Cloud machine that has not reported yet is still offered
  one in Get started. A feature name Core can't read is dropped, and the rest
  of the report kept.
- **A sign-in that fails while an earlier session still stands says why.**
  Signing in again for a change to a WorkOS-linked organization, from a
  browser whose session goes on, used to land on the home page with the
  reason dropped; the dashboard now shows it, and that the earlier session
  still stands, before going back to the page the sign-in started from. The
  same goes for someone still setting up a workspace.
- **A request to a host with several unreachable addresses gives up in its
  timeout.** Outbound calls gave each resolved address the whole connect
  timeout in turn, so a name with three unreachable addresses took three
  times as long, outlasting the dashboard's 30 seconds on a WorkOS rename and
  several minutes on creating an organization. The timeout now bounds the
  whole connect, and the caller gets the "couldn't be reached" error in time.
- **A controller that hangs up before its connection is refused no longer logs
  an unhandled error.** The refusal it would have been sent is dropped and
  the socket handler returns quietly; it used to surface as "Exception in
  ASGI application".
- **Resetting a test account that waits on a cloud machine's teardown says it's
  waiting, not refused.** `POST /gateway/auth/me/reset-test-account` answers
  200 with `finished: false` and what it waits on, signing nobody out, as
  `start-over` does; asking again finishes it. A real refusal is still a 409.
- **A management request refused as invalid (422) is logged,** with its route
  and which field failed and how, never the value sent, at most once per route
  and failure every ten minutes, with a count of the rest. A client repeating a
  bad body could not be told from a real refusal before.
- **Resetting a test account, or starting over, removes the person's cloud box
  for good.** It waits until the box's disk is confirmed removed, and the next
  sign-in gets a new box. Before, starting over brought the old box back on its
  old disk, and a reset that deleted the account left the disk in the cluster
  with nothing to remove it.
- **Raw HTML in a markdown message is shown as text.** A message's rendered
  HTML passed any HTML in the body through as markup; it is now escaped, and
  a mentioned id is escaped inside its link.
- **A markdown message's rendered HTML keeps only safe markup.** Raw HTML in
  the body is shown as text, a link keeps its target only when it points at
  the web, mail or Matrix (a `javascript:` link becomes its text), and an
  image becomes its description rather than loading from wherever the writer
  chose. A mentioned id is escaped inside its link.
- **`switch.hosted.provider_login_problems` counts only providers an agent on
  the machine runs.** Cloud machines have every provider installed, so a login
  nobody had given for a provider no agent used kept the "AI provider logins
  missing or expired on cloud machines" monitor alerting for good.
- **Splitting a long message no longer hangs on crafted text.** A long run of
  `~` or backticks with no safe place to cut it (Mattermost, Rocket.Chat,
  Discord and Slack), or a code block whose language tag is longer than a
  Google Chat message, put the splitter in a loop that never returned. Such a
  run is now cut at the limit, and a piece that would start with a fence is
  indented four spaces so it neither opens nor closes a code block. A reopened
  Google Chat code block drops a language tag longer than 32 characters. A
  block opened by a fence longer than a quarter of the limit is split like
  plain text, with its fences indented, where before every part came out over
  the limit and the platform refused the message.
- **An agent's unread count no longer depends on how Postgres plans the
  query when several messages share a timestamp.** The message the count
  starts from is now picked by its timestamp and then its position in the
  room, so messages sent at the same instant can no longer be counted twice
  or skipped.

#### Security
- **Workspace and organization admins no longer see or change other people's
  private things.** Administering a workspace used to put an admin in the
  owner's place on every room, chat, agent and library item in it, private
  ones included. Now an admin sees and changes someone else's things only as
  any member does: a private room or chat they are not in is missing from
  their lists and answers 404 (its YAML export too); they can't add
  themselves or their agents to it, make themselves its room admin, hand it
  on or join its chat; they can't rename someone else's agent, see or edit
  its options or OAuth client id, change who may address it, rotate its key
  or transfer it; and someone else's private references, reference types,
  documents, packages, templates and template runs stay hidden, from their
  agents' tools as much as from the dashboard. Binding a private channel
  takes being in it, for admins as for everyone; on platforms other than
  Slack and Teams, where Switch can't check who is in a channel, only the
  platform operator can. What admins keep is administering: members, groups
  (filing any room they can see into one), settings, connectors, keys for
  adding agents, suspensions, freezing rooms, seeing and removing devices and
  managed agents, deleting agents (agents now report `can_delete` for it),
  and ending a chat's messaging-app install. Freezing a room, taking someone
  out of every room and the messaging-app installs list still name only the
  rooms the admin may see: the freeze answers `room: null`, a removal's
  `rooms` give a hidden room's id with `name: null`, and a chat whose room
  they can't see is listed with `name: null`. The platform
  operator (`users.role = admin`) is the one standing that still reaches
  everything, so the server can be supported. A schedule an admin set up in
  a room they neither own nor administer pauses at its next run, saying why.
  Removing a member no longer hands their private things to the admin
  removing them: a private room passes to someone already in it, one of its
  room admins first, and otherwise stays with them, as a private library
  item does; what the workspace can see still passes to the heir, and
  `handed_over` now counts only that. The dashboard's copy says the same.
  What a removed member still owns says so on its page, and that only the
  platform operator can change it: references, documents, packages and
  templates report `owner_in_workspace`. Someone else's agent's settings
  speak of its owner ("on its owner's devices", "Who can talk to this
  agent") rather than of "you".
- **Something private you can't see answers as if it didn't exist.** A
  private room or chat, reference, document, package, reference type or
  template run you can't see answered 403 where an id that names nothing
  answered 404, so trying ids told anyone which private ones exist. Every
  route on them, reading or changing, now answers 404 for both, and the
  chats routes use the same `ROOM_NOT_FOUND` code; so do ownership transfers
  and bulk room actions, which give "Room not found" as the reason, and
  attaching one by id from an agent's tool or a template says it isn't
  found. 403 is kept for something you can see but may not do this to, such
  as an open room you aren't in, or a reference a package lists to you
  without sharing it. Switch Console and the dashboard say "This chat isn't
  available" for a chat they are told isn't there.
- **The dashboard's Agents page starts on your own agents;** choose All owners
  for everyone's.
- **Joining by e-mail domain, accepting an invitation sent to an address, and
  having a sign-in linked to an account by address need a confirmed address.**
  Signing up with a password never proved the address was the person's, so
  someone could sign up as another person's address and take what was sent
  to it. An account now records when it proved its address
  (`users.email_verified_at`, added by a migration and left empty for every
  existing account): a sign-in whose identity provider says the address is
  verified confirms it, as does WorkOS when `switch-link-workos` links the
  account, `switch-accounts verify-email`, or a link mailed to the address
  (`POST /gateway/auth/email/confirmation`, then
  `POST /gateway/auth/email/confirm` while signed in to that account; it lasts
  24 hours and works once). A password sign-up is mailed the link where the
  server has a mail relay (`GATEWAY_SMTP_HOST`). Until then
  `GET /gateway/invitations/mine`, `GET /gateway/joinable-tenants`, joining by
  domain, accepting or previewing an invitation addressed to the account, and
  opening a workspace to the account's domain answer 403 with
  `{"error": "email_unverified"}`; a shareable invitation link, which names no
  address, is unaffected. An address that changes is unconfirmed again.
  `GATEWAY_OIDC_REQUIRE_EMAIL_VERIFIED=false` still lets an unverified sign-in
  in, but no longer confirms its address. A sign-in through an identity
  provider is no longer linked to an existing account that has a password
  and never confirmed its address. The session response carries
  `email_verified`. The web dashboard and Switch Console say what to do and
  send the link.
- **The dashboard's react-router is 7.18.7,** past an advisory where a URL
  with a long run of slashes made its route matching use excessive CPU
  (GHSA-x8j4-g9rr-8j87).
- **A Google Chat service account's `token_uri` must be Google's:
  `https://oauth2.googleapis.com/token`, or
  `https://accounts.google.com/o/oauth2/token` in older keys.** Any other value in the uploaded
  JSON is refused when the bridge is saved, instead of Switch posting a signed
  assertion to it. The token request goes through the outbound address guard
  under the deployment's `OUTBOUND_ALLOWED_PRIVATE_HOSTS`, and a refusal names
  only the status and Google's error code, not the response body.
- **A Zulip bridge reaches its server only through the outbound address
  guard**, when its credentials are checked as well as while it runs, as its
  file downloads already did, so the server's name cannot be pointed at an
  internal or metadata address after it was checked.
  A message's file link is fetched only when it has the shape of a Zulip
  upload (`/user_uploads/<realm>/…/<name>`); any other is reported as a file
  that could not be relayed.
- **A Google Chat bridge calls only Google's APIs, through the outbound
  address guard.** The connection config no longer takes `api_base_url` or
  `pubsub_base_url`; a stored value is ignored, so the service account's token
  cannot be sent to another host.
- **Matrix, Mattermost and Rocket.Chat credentials are checked through the
  outbound address guard**, as the running bridges already connect, so the
  server's name cannot resolve to an internal or metadata address between the
  URL check and the token or password being sent. A Mattermost check now signs
  in over the REST API rather than through the driver.
- **A template param's `pattern` is checked in bounded time.** A match that
  takes longer than 0.1 s is refused as a validation error naming the param,
  so a backtracking pattern cannot hold the server. Saving or updating a
  template refuses a pattern longer than 500 characters, or a default longer
  than 10,000 checked against one; a template saved before then still loads.
  A value given when a template is used is refused past 10,000 characters if
  it has to match a pattern.
  Patterns are matched with the `regex` package, which switch-core now
  depends on; its default syntax is the same as Python's `re`.
- **Adding or removing an agent by id no longer tells another workspace's
  agent apart from one that does not exist.** Both are refused with the same
  error; another workspace's agent used to fail later, with a different one.

### [0.32.2] - 2026-11-25

#### Changed
- **The distributed Teams app is called "Switch Rooms" unless
  `TEAMS_APP_NAME` names it otherwise** (it was "Agent Switch"). Its package
  is version 1.1.0, so an organisation that approved the old one is given it
  when its admin approves again. Its publisher is now SandboxAQ, the company
  Partner Center verifies, its website is the Switch docs rather than the
  GitHub repository, and its description calls the app by the name this
  deployment gave it.
- **`TEAMS_APP_PARTNER_ID`** (chart: `switchCore.teamsApp.partnerId`) names the
  publisher's Microsoft partner ID in the distributed Teams app's package, once
  publisher verification is done in Partner Center. Optional; anything but up
  to 10 digits is refused at startup, and the chart refuses an unquoted value.
- **`ORGANIZATION_DIRECTORY=workos` now works with `GATEWAY_SIGNUP_MODE=open`.**
  Someone signing in with no workspace may then create an organization of
  their own. It is kept in Switch, not in WorkOS, and follows WorkOS only
  once an operator links it with `switch-link-workos`. `default_tenant` is
  still refused with the WorkOS directory, by the server and by the Helm
  chart.
- **Switch Trust checks a long message's first 20,000 characters, and says
  so.** A message used to be sent to Switch Trust whole, and one long enough
  to make the check time out went through with only a "could not check"
  note. Now only the first 20,000 characters are checked, as for a file's
  text, and a note in the room and to the sender says the rest was not
  checked; a redacted message keeps its unchecked rest. A check that times
  out is logged and counted apart from other failures, in the new
  `switch.trust.check_failures` metric (`reason` is `timeout`, `refused` or
  `error`).
- **GitLab connects at one level, read and write, as Sentry does.** A GitLab
  token scoped for reading can still post comments through GitLab's MCP
  server, so Switch no longer offers a read-only GitLab connection that would
  not hold. A sign-in that grants less than read and write is refused. The
  GitLab application an operator registers needs the scopes `mcp`,
  `read_user` and `api`. `read_api` is no longer used.

#### Security
- **Controllers move to a new release signing key with this release.** Upgrade
  every deployment through 0.32.2 so its controllers pick up the new key; a
  controller that skips this release has to be reinstalled. Fresh installs from
  0.32.2's `install.sh` refuse its own package — use the next release, or an
  older `install.sh`.
- **Cloud machines install security updates daily and reboot within 7
  days.** The machine image (`deploy/hosted/machine`) turns on
  unattended-upgrades for Ubuntu's security updates, restarts updated
  services itself except the agent controllers, agents and boot service, and
  reboots once a reboot has been pending for 6 days, in the 07:00 UTC hour,
  or at any hour after 7 days. The reboot ends the machine's agent sessions
  without asking; its disks are kept and its controllers start again. Takes
  effect for machines made from an image baked from this release.
- **A new OpenCode agent is created with auto mode off.** OpenCode's auto mode
  has no review of its own and runs every command without asking, so a
  managed OpenCode agent created without saying whether it runs in auto mode,
  through the management API, a template run (`auto_mode` left out of the
  template or the request) or an agent's `create_agent`, now starts asking its
  owner. Other providers keep their defaults, and asking for auto mode
  explicitly still turns it on. Agents already created keep their stored
  setting; `list_managed_agents` shows each one's `auto_mode`, and
  `update_agent_detail` or the agent's settings turn it off.
- **The pre-tool-call mediation route is removed.** `POST
  /agents/{agent_id}/mediation/pre-tool-call` answered `proceed` for any tool
  attached to the agent, judging by its name alone, and the retired Claude
  Code connector plugin turned that into skipping Claude Code's own permission
  prompt. Bash, Edit and Write are attached by default, so in a session
  connected to a room, text from anyone who could post there could lead to
  commands nobody approved. Copies of that plugin still installed now get a
  404, which they treat as no decision, so Claude Code asks as it normally
  would. Claude Code agents no longer advertise tool-call mediation.
- **One client can no longer take a process's database pool.** Gateway
  requests hold at most `GATEWAY_POOL_SHARE` (0.75) of each process's pool
  at once, leaving the rest to its own work, such as renewing its lease,
  which drops the process's agents when it lapses. One signed-in person (else one address)
  runs at most `GATEWAY_REQUESTS_PER_CALLER` (8) at once. A request
  past either waits its turn for up to 3 seconds, then is answered 429 (its
  caller's) or 503 (the process's), with `Retry-After`. A read (GET or HEAD)
  runs each statement under `GATEWAY_READ_STATEMENT_TIMEOUT` (10s), apart
  from the sign-in and connection callbacks, which write; any request a
  statement timeout stops is answered 503. Requests turned away are counted in
  `switch.http.gateway_turned_away`, on the dashboard beside the other
  refusals.
- **One person can no longer hold unbounded live streams.** The chats feed,
  the activity feed and the change-notice socket stay open for as long as
  Console or a tab runs, and nothing bounded how many one caller opened. One
  signed-in person in one workspace (else one address) now holds at most
  `GATEWAY_STREAMS_PER_CALLER` (16) of each kind per process: a newer one
  closes their oldest of that kind, or is refused 429 while that oldest is
  under 30 seconds old. A process holds at most `GATEWAY_STREAMS_PER_PROCESS`
  (4000) of every kind together, past which a new one is refused 503 with a
  `Retry-After` of 2 to 10 seconds. `switch.http.gateway_streams.*` counts
  them, on the dashboard beside the requests turned away.
- **Database errors no longer put the values bound into a query in the logs.**
  Every database engine switch-core builds, including the ones for migrations,
  the boot lock and the schema checks, sets SQLAlchemy's `hide_parameters`, so
  a logged constraint violation or similar shows the SQL statement but not the
  emails, message text or tokens it carried. Postgres's own `DETAIL` line,
  which can name a duplicate key's value, is unchanged.
- **A refused telemetry value is no longer written to the error log.** When an
  event carries a value outside a property's allowed set, the error names the
  event and the property but not the value.
- **Core's dependencies are past their known advisories.** authlib 1.9.8, mcp
  1.30.0, fastmcp 3.4.11, aiohttp 3.14.5, joserfc 1.8.0, opentelemetry-api
  1.45.2, dnspython 2.9.2 and multidict 6.9.1. Pull requests now fail on a known advisory in core's locked
  dependencies.
- **An agent's change that widens what another agent may do on its own, or who
  may reach it, waits for the owner.** When an agent turns another agent's
  bypass mode or auto mode on, sets its Claude Code permission mode to bypass
  or to auto, moves its working folder, machine or provider, opens who may
  address it (to anyone, or to the owner's agents when they could not reach it
  before), gives new instructions to an agent that has bypass on once the
  change is made, or creates an agent with bypass on or with a working folder
  other than the one its machine makes for it, nothing changes yet. Switch
  checks the request, posts it in the room the agent is connected to, and
  makes it only when the agent's owner, in person, sends `!agent-change <name>
  confirm` there within two minutes; `!agent-change <name> drop` throws it
  away, and anyone in the room can see it with `!agent-change <name>`. The
  agent is told it is waiting and what to send. Only one change per agent
  waits at a time, so what the owner confirms is what they were shown. Nothing
  is held in a frozen or archived room, where the owner couldn't confirm it,
  and a confirmation drops the request instead of making it while the owner,
  the agent that asked or the agent it changes is suspended. Waiting requests
  are kept in memory, as an agent's request to delete another agent is: a
  restart drops them, and the request and its confirmation must reach the same
  server process. A change in the safer direction (bypass or auto mode off, a
  narrower addressing policy) applies at once, as do new instructions that
  come with bypass turned off, a person's own changes in Switch Console or the
  dashboard, and an agent's other changes. A new agent waits for its owner
  whichever of these it asks for, including only `permissionMode:
  bypassPermissions` in its advanced settings. Setting `permissionMode: auto`
  on an existing agent waits as turning auto mode on does; turning it off, or
  any other mode, applies at once. A new agent is made in auto mode unless it
  says otherwise, so neither waits when an agent creates one. A template an
  agent runs can no longer create an agent with bypass on; a person runs such
  a template themselves. New Cursor agents default to bypass, as Cursor has no
  automatic review, so a Cursor agent another agent creates waits for its
  owner too unless it is made to ask (`auto_approve: false`). In a template an
  agent runs, a Cursor agent the template does not give bypass asks for
  approval instead, rather than the run being refused.
- **Every change an agent makes to another agent is in the audit log.**
  Changes it makes at once, changes it asks for, the owner's confirmation of
  one, and every agent it creates, each with the agent that did it.
- **A managed agent's working directory is checked.** It must be an absolute
  path (POSIX, `~`, a Windows drive or a UNC share) with no `..` segment and no
  control characters, at most 4096 characters long; anything else is refused
  with a message saying what is wrong; a template's directory under
  `{$agents_dir}` is checked once the machine says where it keeps workspaces.
  A definition stored before this that breaks the rule is reported when the
  agent is next changed.
- **An agent connection that sends what no client should is closed.** The
  agent connection socket now closes, with a warning in the log, on a frame
  over 1 MiB, a binary or non-JSON frame, more than ten stray frames a minute,
  or more than 120 frames a minute, rather than reading and dropping them for
  as long as the client sends them.
- **The list of agent types needs a signed-in caller.**
  `GET /gateway/agents/known-types` answered anyone, signed in or not, unlike
  every other `/gateway/agents` route. It now answers 401 without a session.
- **The Helm chart runs every pod unprivileged.** switch-core, the gateway,
  Postgres and the migration and runtime-role Jobs used to run as root. They
  now run as their image's own user: 10001 for switch-core, 101 for nginx and
  70 for Postgres. Each also gets no privilege escalation, no capabilities,
  the runtime's default seccomp profile and a read-only root filesystem, with
  emptyDirs where it writes. No pod mounts a ServiceAccount token any more.
  The optional decision service's model server keeps a writable root
  filesystem, and llama.cpp's upstream image runs as root. Each component's
  `podSecurityContext` and `securityContext` are values. A
  Postgres volume that an earlier release started as root keeps working: it
  already belongs to the `postgres` user. If `postgresql.image` is the Debian
  image, set its user, group and fsGroup to 999.
- **The in-cluster Postgres admits only Switch.** With `networkPolicy.enabled`
  (on by default), a NetworkPolicy admits only the release's switch-core and
  migration Jobs to port 5432. switch-core and the gateway get policies too
  once `networkPolicy.ingressFrom` names your ingress controller or load
  balancer. Each then admits those peers and the release's own pods that call
  it, and nothing else.
- **The switch-core and gateway images no longer run as root.** switch-core
  runs as 10001, and the gateway's nginx runs as 101, with its pid file in
  `/tmp`.
- **`SWITCH_BIND_ADDR` opens only Switch's own ports.** In the standalone
  compose, setting it publishes the API (8000) and the dashboard (3000).
  Postgres now stays on loopback, and `POSTGRES_BIND_ADDR` moves it. Before
  this, Postgres was published with the schema owner's login. In the
  development compose, Postgres takes the same variable, and the mail catcher
  and decision service stay on loopback.
- **The gateway container sends the dashboard with security headers.** Its
  nginx, and the chart's copy of the same config, now send the dashboard's
  own files with switch-core's Content-Security-Policy, `X-Frame-Options:
  DENY`, `X-Content-Type-Options: nosniff` and `Referrer-Policy: same-origin`,
  and no longer name the nginx version in the `Server` header.
- **Images Switch does not build are pinned by digest.** The switch-core
  image builds from `python:3.12.16-slim-trixie` (what `3.12-slim` is today),
  and switch-core's uv is 0.13.1, no longer `latest`. The gateway image builds
  from `nginx:1.31.8-alpine`. The chart's and the compose files' Postgres and
  busybox images now carry a digest, as do the decision service's llama.cpp
  server and weights downloader in the chart and the gitleaks image CI runs.
  Renovate keeps the digests current.

#### Added
- **Switch Trust lists your agents.** When an organization connects a Switch
  Trust policy, Switch sends Switch Trust the agents of each of its
  workspaces, under the policy's API key, so they appear in its AI
  inventory: each agent's coding agent, model, tools (with their parameter
  schemas, so a tool matches the same tool in checked traffic), granted
  services, permission settings, who may address it, and its owner. Changes
  reach it within a minute or two, and a deleted agent or workspace leaves the
  inventory. Disconnecting, or connecting a policy under another key,
  removes the organization's agents from the Switch Trust they were sent to.
  A managed agent's instructions are included only when an organization
  admin turns on **Share agent instructions** under Organization settings ›
  Guardrails (`PATCH /organizations/current/guardrails`, off by default);
  the choice is kept when another policy is connected. Listing agents does
  not count toward guardrails usage.
- **Guardrail checks name the agent that sent the message.** A message an
  agent sends is checked as that agent, the one the inventory lists, instead
  of as one shared "Switch Rooms Agents" identity. A person's message is
  still checked under the shared identity. Each agent whose messages are
  checked now counts toward Switch Trust's agents under management on its
  own, where all of an organization's checks counted as one agent before.
- **The decision service can use open-weights models on Amazon Bedrock.**
  `DECISION_BACKEND=bedrock_openai` (or a request's `X-Decision-Backend:
  bedrock_openai` with `DECISION_BEDROCK_OPENAI_ENABLED=1`) asks Qwen3 235B
  A22B Instruct 2507 (`DECISION_BEDROCK_OPENAI_MODEL`) in
  `DECISION_BEDROCK_OPENAI_REGION` (eu-central-1), scoring every option from
  the first token's letter probabilities. On 260 labelled real decisions it
  scored 0.962 at a threshold of 0.89, answering in 0.23 s at the median.
- **A request can choose the service's own model server.** With
  `DECISION_SYSTEMONE_ENABLED=1`, `SYSTEMONE_URL` and
  `DECISION_SYSTEMONE_MODEL`, `X-Decision-Backend: systemone` asks it, for
  example vllm-sr d3-mini on vLLM.
- **Each decision backend can have a threshold of its own**
  (`DECISION_THRESHOLD_<BACKEND>`), applied to the backend that answered; a
  workspace's own threshold still wins.
- **Fallbacks per backend.** `DECISION_FALLBACKS=gemini_decision:bedrock`
  races Haiku against Gemini whenever Gemini is used, as the default or
  because a workspace chose it; `bedrock_openai` can be a fallback too.
- **The decision service's `/health` lists what each choice gets**
  (`backends`: model, a label for people, threshold and fallback), so
  Switch Console can offer only what the service has.
- **Workspaces can choose the decision service's self-hosted model, or
  Gemini with its fallback, and Settings → Message routing names every choice
  by its model.** Two more choices a workspace admin can save: `self_hosted`
  (the model the server's decision service runs on its own model server, asked
  as `X-Decision-Backend: systemone`) and `gemini` (Gemini in that service, as
  `gemini_decision`, which applies whatever fallback its operator configured).
  Which of the choices that run in the decision service are offered now comes
  from the backends the service lists in its `/health`, read when an admin
  opens, saves or tests the page and kept for 15 seconds; the gateway's
  `GET /decision-settings` returns how the service describes the server
  default and each choice (label, model, default threshold, fallback). A
  service that lists no backends (one older than this release) is offered as
  before: Haiku with a workspace's key, and Haiku on Bedrock only with
  `DECISION_BEDROCK_ENABLED`. One that can't be read offers only what is saved,
  and the page says why. Migration `c18f5ebeef66` widens the check on
  `decision_settings.backend` (expand only). A saved choice a release doesn't
  know, written by a newer one, turns auto-route off in that workspace with a
  warning rather than failing. `switch.decision.*` and the `decision_made` /
  `decision_failed` events gain the backend labels `self_hosted` and `gemini`,
  and the `Decision routing:` record names the service's own backend that
  answered (`answered_by`), so a fallback's answer can be told apart.
- **What someone deletes or edits in a bridged chat is deleted or edited in
  Switch too.** When a person deletes their post in Slack, Discord,
  Mattermost or Microsoft Teams, its room message goes at once, with its
  files and the copies agents were sent. When they edit it, the room message
  says the new words in place; agents are not sent it again, and the new words
  pass Switch Trust like a new message (words it refuses delete the message).
  Edits in Telegram are followed too, but Telegram never tells a bot about a
  deletion. A channel deleted on its platform takes every message of its room
  with it and leaves the room unlinked; an archived channel only unlinks the
  room, since archiving can be undone. Posts the bridge made for messages
  written in Switch are left alone. A Slack app must subscribe to four more
  events (`channel_deleted`, `channel_archive`, `group_deleted`,
  `group_archive`) and be reinstalled for channel removals to arrive. A Teams
  bridge replaces its channel subscriptions with ones notified of deletions
  when it next starts, and a Teams edit can no longer arrive in the room as a
  new message.
- **The WorkOS directory mirror reports whether it is keeping up.** With
  `ORGANIZATION_DIRECTORY=workos`, the server running the mirror reports
  `switch.workos.cursor_age` (seconds since it last read WorkOS's events
  through), `switch.workos.recheck.oldest_age` (how long an organization has
  been waiting for a full recheck) and `switch.workos.full_check.age`
  (seconds since every linked organization was last checked in full).
  `deploy/observability/` adds three monitors on them, imported with
  `WORKOS_DIRECTORY=1`, and a dashboard section. A removal made in WorkOS
  that isn't reaching Switch now raises an alert instead of going unnoticed.
- **A WorkOS organization deleted while Switch follows it is counted and
  alerted on, and no longer checked.** `switch.workos.organization_deleted`
  counts each one, with a monitor of its own, and the mirror stops checking
  that organization against WorkOS, where it used to retry it on every pass.
  The Switch organization keeps its members, rooms and agents, and its
  admins still see the "organization deleted" notice. Delete it with
  `switch-purge-organization`, as `docs/old/workos-directory.md` describes.
- **The decision service can race a fallback backend.** With
  `DECISION_FALLBACK_BACKEND=bedrock`, a decision on the service's default
  backend that has no answer after `DECISION_FALLBACK_AFTER_S` (2 s), or that
  failed, also asks Claude Haiku on Amazon Bedrock, and the first answer
  wins. The answer names the model that gave it, so switch-core's `model`
  attribute shows which one decided. The fallback's answer can be held to a
  threshold of its own (`DECISION_FALLBACK_CONFIDENCE_THRESHOLD`, for Haiku's
  coarser confidences); a workspace's own threshold still holds for both. A
  workspace that chose its backend gets that backend alone. Off unless set.
- **Sign in through WorkOS AuthKit, sharing the sign-in with the WorkOS
  environment's other applications.** `GATEWAY_SIGN_IN_PROVIDER=workos`, with
  the AuthKit application in `WORKOS_CLIENT_ID` and its API key in
  `WORKOS_API_KEY`, sends the dashboard's sign-in to AuthKit's own page and
  keeps the person's AuthKit session. Someone signed in to another
  application in the environment signs in to Switch without signing in again.
  Signing out of Switch, or out of every device, ends that session at WorkOS
  too. A session ended at WorkOS ends the Switch session on it within about
  five minutes, and the browser sessions Switch Console opened from it.
  Signing out elsewhere, a revoke, a password reset and the environment's
  session policy all count. `switch-accounts sign-out` and `delete` end the
  account's AuthKit sign-ins too. An impersonated sign-in is refused.
  Signing out in a browser Switch Console opened leaves Console signed in,
  but a dashboard signed in in the same browser Console signed in through
  shares Console's AuthKit session, so signing out of either signs out both.
  The routes are unchanged, so Switch Console signs in as before. In the Helm
  chart, `switchCore.signIn.provider: workos` with `switchCore.oidc.enabled`.
  The AuthKit application's setup, its session policy and moving from a WorkOS
  Connect application are in `docs/old/GATEWAY_OIDC_SETUP.md`.
- **`switch-link-workos` can move a server between sign-ins and
  environments.** `accounts --from-issuer <issuer>` links each account that
  signs in under the earlier sign-in to the same WorkOS user, copying the
  identity so the old sign-in keeps working until the move is deployed.
  `organization --replace` re-links an organization to another WorkOS
  organization, for a move to another WorkOS environment.
- **Messages have a length limit and a pace limit.** A message is at most
  65,536 characters by default (`MAX_MESSAGE_CHARS`), and one sender, person
  or agent, gets 30 messages at once and then 2 a second
  (`MESSAGE_RATE_BURST`, `MESSAGE_RATE_PER_SECOND`). That is one allowance per
  sender, shared by every room they write in, counted in each server process.
  The length limit applies to what the sender wrote: a note Switch adds, such
  as a Switch Trust note, the `@name` of an agent picked in Console, or a line
  for a file that couldn't be relayed, never pushes a message over it. A room
  command such as `!invite-agent`, typed in Console or on a messaging app,
  draws on the same allowance, and so do Console's retry, reset and compact
  buttons. `!interrupt` and `!interrupt-all-agents` never do, so an agent can
  always be stopped. A message or command over either limit is refused before
  anything is written, a message before Switch Trust checks it or any file of
  it is stored, and the sender is told why: a Console chat answers 422
  `MESSAGE_TOO_LONG` or 429 `RATE_LIMITED`, an agent's tool call fails with
  the reason (422 or 429 over HTTP), and someone writing from Slack or another
  messaging app gets a notice instead of their message disappearing. That
  notice comes once for a run of refusals, however many of their messages get
  through in between, and again only after they have let their allowance fill
  up. A post with several files counts as one message. Refusals are counted in
  the new `switch.messages.refused` metric, which the core dashboard shows.

#### Changed
- **Organizations kept in WorkOS sign in only through WorkOS.** Under
  `ORGANIZATION_DIRECTORY=workos` the server needs `GATEWAY_SIGN_IN_PROVIDER=workos`
  and refuses to start with a WorkOS Connect application or any other
  sign-in, so every account is a WorkOS user that the other products in the
  environment share. The password form is off there unless
  `GATEWAY_PASSWORD_LOGIN_ENABLED=true` turns it on, which starts with a
  warning; the Helm chart's `switchCore.oidc.passwordLoginEnabled` now
  follows the same default when unset. `switch-accounts create` is refused
  there: a person joins an organization by its invitation. Wherever password
  login is off, `GATEWAY_ADMIN_PASSWORD` is no longer stored on the admin
  account.
- **Admins change a linked organization's members with their own sign-in.**
  Switch keeps each AuthKit sign-in's refresh token, encrypted with the
  record of its session, and renews from it a token for the organization
  only when a change has to reach WorkOS, so admins no longer sign in to the
  organization a second time. When WorkOS won't renew it (the session ended,
  or the organization wants its own single sign-on or MFA), the dashboard
  sends the admin through the sign-in again, to that organization, and makes
  the change on their return. `WORKOS_REDIRECT_URL` and the
  `/gateway/auth/workos/...` routes are gone: the Helm chart refuses
  `switchCore.organizationDirectory.workosRedirectUrl`, and its callback can
  come off the AuthKit application.
- **Organizations created in Switch are created in WorkOS too, with one
  workspace.** With `MEMBERS_SERVICE_URL` set, creating an organization goes
  through the members service with the creator's own token, and Switch links
  the WorkOS organization it makes at once, so the account exists in every
  product sharing the environment. Someone already in an organization in
  WorkOS who created none of theirs is refused, and the session doesn't offer
  it to them or to the operator; someone who created theirs in Trust connects
  it this way. The creator joins with the role WorkOS gives them, and the
  workspace, `Default`, has no admin rows: the organization's Org Admins
  administer it. It can't be deleted, and adding another is refused.
  Organizations linked earlier keep the workspaces they have.
- **Org Admins invite people to a linked organization through WorkOS.**
  `/organizations/current/invitations` creates, lists, resends and revokes
  invitations through the members service with the admin's own token, and
  WorkOS sends them; each is in the organization's audit log. Someone who
  accepts joins the organization's workspaces as every member does.
- **Onboarding sets up an organization the way Switch Trust does.** Where
  organizations are created in WorkOS, someone in none yet is asked to accept
  the license, then what the organization is called, under Trust's name
  rules; nothing is created in WorkOS until the license is accepted, and
  creating one there (from Console too) is refused until it is, saying where
  to accept it. Someone who may not create one is told why (in no
  organization yet, in one Switch doesn't follow yet, or WorkOS couldn't be
  read) and offered to sign in again or try again. With several, the picker
  chooses an organization.
- **A message in a busy chat no longer costs every member's Console stream a
  database pass of its own at the same instant.** Chat stream passes hold at
  most a quarter of the process's database pool at once, and a pass over that
  waits holding no connection. The new rows of a room are read and rendered once
  and handed to every stream its message woke, so each stream reads only what
  its own person may see. A stream woken by its rooms passes at most every
  200 ms, sending what came in meanwhile together.
- **A request that names a backend with a fallback now races it.** Before,
  only a request on the default backend raced its fallback;
  `DECISION_FALLBACK_BACKEND` now means the default backend's fallback
  however it is chosen.
- **A deleted workspace's audit history is purged without the schema owner's
  credentials.** The two-year purge now runs on the ordinary runtime
  connection through a database function owned by the schema owner, so the
  serving process no longer needs `DB_OWNER_USER` and `DB_OWNER_PASSWORD` for
  it; the runtime role still cannot delete audit rows itself. switch-core
  refuses to start if the function is missing or the runtime role may not
  execute it.
- **`switch-purge-organization` also cleans up outside Switch.** A cloud
  machine's disk is deleted straight away rather than kept for its retention
  period, and the purge goes on only once the disk is gone. With the
  server's `WORKOS_API_KEY` it then takes the organization out of WorkOS:
  each person's membership goes, a WorkOS user goes only if no other
  organization in the environment still has them, and the WorkOS
  organization goes only once nobody else is in it. Without the key it lists
  what to remove there and exits 4. Where the organization connected a
  Switch Trust policy, it first asks Switch Trust, with that policy's
  settings, to delete what it holds for each of the organization's rooms,
  before anything in Switch is deleted; if any of those deletions fails it
  stops there, deleting nothing, and running it again retries them. A run
  resumed after the organization was deleted can no longer reach Switch
  Trust, lists those rooms for a person to have deleted there, and exits 4. Every step outside Switch is recorded in the server's audit log
  and retried by running the command again, and the command ends with a
  receipt of what was done outside Switch and a reminder that backups keep
  the organization for up to 37 days.
- **Member changes that also apply in Switch Trust ask first.** On an
  organization whose members come from WorkOS and whose changes are sent
  there, making someone Org Admin, making an Org Admin a Viewer, and removing
  someone each open a confirmation that says what the change also does in
  Switch Trust, which reads the same membership: an Org Admin there has
  billing permissions, a demotion makes the person a Viewer there and drops
  the role they had, and a removal takes them out of the organization there
  and revokes their API keys. Cancelling sends nothing. A change made again
  after the sign-in it waited on is not asked about twice. On such an
  organization the lower organization role is shown as Viewer, the name
  Switch Trust uses, and Org admin as Org Admin; the stored role is unchanged.
  Organizations kept in Switch are unaffected.
- **The dashboard's sign-in and first screens share one look.** Signing in,
  accepting an invitation, choosing a workspace, creating an organization,
  the page Switch Console's sign-in link opens, and the screens shown while
  the session loads or when it cannot be read now sit on one card with the
  Switch mark. The flows themselves are unchanged.
- **One sign-in button for each configured way of signing in.** Where
  `GATEWAY_OIDC_LOGIN_OPTIONS` lists several (Google and Microsoft, say), the
  dashboard's sign-in page now offers a button for each, going straight to that
  provider and carrying its mark for Google, Microsoft and GitHub, as Switch
  Console already does. Without any, it keeps the single button. When the page
  cannot read how sign-in is set up, it says so above the password form instead
  of quietly offering only that.
- **The workspace picker lists workspaces by organization.** Someone in
  workspaces of more than one organization sees them under each organization's
  name, in the same order as the top bar's workspace switcher.
- **Sign-in goes straight to the identity provider when it is the only way
  in.** With password login off and a single sign-in button, the dashboard
  hands off to the provider's own sign-in page without showing its own first.
  After someone signs out on purpose it waits for them to ask instead, since the
  provider's session outlives Switch's and would sign them straight back in;
  and if they come back from the provider still signed out, it stops and says
  signing in didn't finish rather than sending them round again.
- **The dashboard's sign-in says why a sign-in failed.** A sign-in through
  the identity provider that does not finish comes back to the sign-in page
  saying why (cancelled, refused, expired, an unverified address, an
  impersonated sign-in, the provider unreachable, or sign-in set up wrongly)
  rather than to an error from the server, and the page waits to be asked
  rather than handing off again.
- **Signing in comes back to the page you asked for.** Opening a dashboard
  page while signed out signs you in and lands you on that page, through the
  identity provider or with a password, instead of on the home page.
- **Signing out of every device signs this browser out even when some
  sign-ins at WorkOS could not be ended.** Every Switch session has ended by
  then, so the dashboard signs out and says how many WorkOS sign-ins are
  left, rather than claiming the sign-out failed.
- **`WORKOS_CLIENT_ID` on its own is valid**, for sign-in through AuthKit.
  In the Helm chart, `switchCore.organizationDirectory.workosClientId` may be
  left empty when `switchCore.signIn.workosClientId` names the application.

#### Removed
- **The server-side connectors' table, and the keys they left behind.**
  Upgrading drops `server_connectors` and its tenant lookup, a release after
  the connectors themselves were removed. Each registration key a connector
  made, including those of connectors removed earlier, and the key of each
  agent one registered, is retired: it no longer authenticates and is listed
  under **Retired keys** on the gateway's API keys page, where it can be
  deleted once no agent holds it. The agents stay: the upgrade log names each
  as `workspace/agent`, and the gateway shows them with the type
  `server-side:opencode`. Delete them from the gateway; they can also be
  transferred to another owner now, and no longer stop a workspace being
  deleted. Dropping the table briefly locks `api_keys` and `tenants`, for at
  most `DB_MIGRATION_LOCK_TIMEOUT`, so upgrade at a quiet time.
- **The rest of the mediation routes.** `POST
  /agents/{agent_id}/mediation/pre-llm-request`, `post-tool-result` and
  `post-llm-response` are gone and answer 404. No client called them: the
  first checked a model against the agent's attached models, and the other
  two always answered `ok`. A connector plugin copy still installed that calls
  `post-tool-result` treats the 404 as no change to the tool's output, as it
  did any failed call.

#### Fixed
- **The dashboard's Add to Microsoft Teams button has the Teams logo** like
  the other Add buttons. They now draw each platform's logo as Switch serves
  it, not from a copy bundled for Slack, Discord and Telegram alone. The
  People page's "Seen on", the delete-connection prompt and the new-room
  messaging app picker name the platform as it names itself ("Microsoft
  Teams", not "Teams" or "teams"), and WhatsApp and Rocket.Chat are
  spelled as their makers spell them.
- **What Switch says under an agent's name no longer counts as the agent
  talking.** An agent's join greeting, a Switch Console chat's opening line,
  notices of something done on its behalf and its answers to room commands
  are marked as Switch's, and the usage snapshot and period counts leave
  them out, as they do Switch's admin notices and the platform's own
  messages (template kickoffs, scheduled messages). An agent added to a room
  and never run is no longer active for a week, and `message_count` matches
  `message_sent` again.
- **Usage telemetry names every agent runtime Switch offers.**
  `known_agent_type` was `other` for every runtime but Claude Code, Codex and
  OpenCode; Antigravity, Cursor, DeepSeek Harness, Pi, Copilot, Kiro, Mistral
  Vibe, Goose, Qwen, Droid, Cline and Junie are now reported by name.
- **`console_member_added` counts only people added from Switch Console.**
  People named when a room is made from the dashboard, a template or an
  agent's tool were counted as Console adds too; they are still a
  `room_users_added`.
- **Taking someone out of a Switch Console chat is a `room_users_removed`**,
  as adding them was already a `room_users_added`.
- **A person or agent added to or taken out of a chat is reported once**, even
  when two requests for the same change overlap: only the one that made the
  change reports it, and `room_agents_added` counts the agents actually put
  in.
- **The room-moderation command no longer touches the server's reporting
  start.** It set up telemetry as the server does at boot, so run without
  telemetry switched on it cleared when reporting began, and the server's
  next period counts came out partial or not at all.
- **`invitation_accepted` is sent once the join commits**, not before a
  directory that can still refuse it.
- **A command typed in a Switch Console chat is no longer a message.** A
  `!reset` or other command sent from Console was reported as `message_sent`
  and metered as a message toward the workspace's message usage; one typed on
  a messaging platform never was.
- **A message Slack refuses is no longer treated as delivered.** When Slack
  answered a message from Switch with an error (a rate limit, an archived
  channel), the bridge logged it and moved on as if Slack had taken nothing,
  so nothing could try it again. The refusal now reaches the bridge as an
  error, and Slack's refusals are told apart: one that can clear (a rate
  limit, an outage) from one that cannot (an archived or missing channel, a
  message too long). The session activity messages use the same distinction,
  so an agent's activity in an archived channel is no longer posted again
  every few minutes for as long as Switch runs. A Slack card that cannot be
  posted is reported as a failed send too.
- **A full database pool no longer makes a pod drop everything it holds.**
  Each switch-core process renews its lease on a database connection of its
  own, outside the shared pool. Before, the renewal borrowed from the same
  pool as requests and streams, so when they filled it the renewal timed out,
  the lease lapsed, and the pod stopped its owned work and put every agent
  and controller it held offline. Each process now holds one more
  connection, which the boot-time connection budget counts.
- **The decision service is ready behind vLLM.** A model server whose
  `/health` answers 200 with an empty body counts as healthy; before, the
  service reported 503 while `/decide` worked.
- **The decision service's default Bedrock model is a valid id:**
  `us.anthropic.claude-haiku-5-5` (EU regions need
  `eu.anthropic.claude-haiku-5-5` in `DECISION_BEDROCK_MODEL`). The old
  default was refused by Bedrock as an invalid model identifier.
- **GitHub works again on a standalone server with no public address set.**
  The standalone compose file passes `GATEWAY_PUBLIC_URL` and
  `MESSAGING_PUBLIC_URL` through as empty when `.env` leaves them out, and an
  empty address was taken for one that is neither https nor on this computer,
  so an agent's page answered that GitHub can't be used here. A blank value
  now counts as unset.
- **A room template can no longer freeze the server.** A few hundred bytes of
  nested YAML anchors and aliases expanded into billions of values while the
  template was read, holding up every request and message on that server
  process for as long as it took. Templates that use anchors or aliases
  (`&name`, `*name`, `<<:`) are now refused with the line they are on. A
  template may be at most 256 KB and 10,000 values, nested at most 64 levels
  deep. A more deeply nested one is refused with its line too, where it used
  to fail with a server error. No template that comes with Switch uses anchors
  or aliases, or nests deeper than 8 levels. Reading and planning a template
  also no longer holds up the server while it runs.
- **Slack no longer drops an agent's reply it refuses.** A reply longer than
  Slack takes, one sent while Slack was rate-limiting the workspace, or one
  for a channel that was archived or that the app was taken out of was
  logged on the server and never appeared. Long messages and Switch's own
  notices are now split to fit, a rate-limited post or edit is tried again
  after the wait Slack names, and a message Slack stops part way through
  says in the channel how much of it arrived.
- **Raw mention codes in an agent's reply no longer notify anyone on Slack,
  Discord, Google Chat or Zulip.** An agent quoting text that already held a
  platform's mention code, such as `<@U…>` or `<!subteam^…>` on Slack, a role
  or user code on Discord, `<users/all>` on Google Chat, or `@**Name**` or
  `@*group*` on Zulip, notified whoever the code named. The code is now shown
  as written, even when it names someone who has posted in the channel. Names
  Switch resolves (`@name`) notify as before, and a request card on Discord
  still notifies the person it is for.
- **New Mattermost agents are no longer bridged into Town Square and
  Off-Topic.** Mattermost puts every account added to a team in its default
  channels, so each new agent's bot was bridged into both, with their chatter
  relayed into Switch. A bot is now taken out of Off-Topic (tried again at the
  next start if Mattermost refuses), and neither channel is bridged until a
  room is connected to it, whoever is in it. Running a `!` command such as
  `!invite-agent` in either channel connects it. A default channel that
  already has a room is left as it is.
- **Rocket.Chat, Webex, Google Chat and Zulip say when a long message is cut
  short.** A refused later part of a split message used to leave the
  channel showing only the first parts, with no sign the rest was missing.
  A notice now says how many parts arrived, as on Mattermost and Discord.
- **The agent bridge's list of public paths no longer names a path nothing
  serves.** `/hosted/machines` was dropped; a cloud machine's supervisor is
  served under `/gateway`, which was already public to the bearer check.
- **A connector sign-in from Switch Console that fails unexpectedly fails
  cleanly.** An unexpected error while saving a GitHub or other connector
  connection, after Console handed back the code, answered with a bare server
  error and left the sign-in reading as pending until it expired. It now
  answers with a message saying the connection could not be saved, and the
  sign-in reads as failed with that message, as one finished in the browser
  already did.

### [0.32.1] - 2026-11-18

#### Added
- **A computer enrolled again keeps its device and agents.** A controller
  enrolling from a machine, OS account and data folder its owner already has
  a device for in the workspace (Switch Console set up again after a
  reinstall or with its data folder wiped, or a headless controller enrolled
  again) takes that device over when it isn't running: same id, name and
  agents, with a new credential and its old service tokens revoked. Before,
  it was added as another device of the same name, and its agents stayed on
  the old one. A second install on the same account with a data folder of
  its own (a development build beside Switch Console, say) is a device of
  its own, so the two don't take a device from each other. A device running
  at that moment is left alone, as is a device enrolled or taken over in the
  last minute that hasn't reported since.
  Switch Cloud machines never are. Enrollment (`POST
  /gateway/management/controllers` and `POST
  /v1/management/controllers/enroll`) and status reports take an optional
  `device_id`; Switch keeps only a hash of it with the owner's id, never the
  id itself, and the enroll responses add `adopted`. A status report keeps
  the device current, so a device enrolled before it could say is matched
  from its next report. `device_id` in the Console enroll body raises the
  `gateway-api` revision to 7.
- **`GET /gateway/agents/rooms` lists the rooms of up to 100 agents in one
  request** (`agent_id`, repeated), each as `GET /gateway/agents/{agent_id}`
  lists them, in the same few statements however many agents are asked
  about. An id with no agent behind it is left out.

#### Changed
- **Decision metrics name the model that answered.** `switch.decision.requests`,
  `failures`, `backend_errors`, `duration`, `model_time` and `confidence`
  carry `model` beside `backend`: the model the server's decision service
  answered with (for example `gemini-decision-1` or `claude-haiku-5-5`), so a
  change of model behind the server default can be compared before and after.
  A decision with no answer is `unknown`, a workspace's own endpoint is
  `workspace_endpoint` (its model name is never kept), and a name that isn't
  plain, or past the first eight a process sees, is `other`. `backend` is
  unchanged, so existing queries keep working. The core health dashboard in
  `deploy/observability/` groups its decision panels by model, marks 0.80 on
  the confidence panel, compares models side by side, and gains the release
  comparison panels and the `version` and `baseline` pickers.

#### Fixed
- **Reading an agent no longer reads every room in the workspace.**
  `GET /gateway/agents/{agent_id}` loaded every room its reader may see, to
  learn which of the agent's rooms to name, and held a database connection
  while it did. Switch Console reads each of its agents this way on every
  refresh of its sidebar, so one open window with a few dozen agents could
  take every connection in the pool for a moment. It now asks only about the
  agent's own rooms, and the agent tools that describe an agent do the same.

#### Changed
- **Auto-route (preview — behind a feature flag, off by default).** A room's
  assigned agent and auto-route are now mutually exclusive, and an auto-route
  room with a single agent delivers an untagged message straight to it when a
  single person is present. The decision service also gains a **Gemini** backend
  option alongside the existing ones.

### [0.32.0] - 2026-11-17

#### Added
- **Group chats.** A room can be a group chat: `POST /chats` with
  `kind: "group"`, read positions and unread counts (`chat_reads`), mention
  spans, and naming people in a message without waking agents. Fleet-wide
  behind the `group_chats` flag, which this release turns on by default.
- **Retry a failed turn.** A turn that failed can be retried without posting
  the message again, from the room or with the `!retry` command, which is held
  to the same permission rules as the Retry control.
- **Restart a device's controller from Switch.** A device's agent controller
  can be restarted from Switch (Workspace/Organization settings › Devices),
  without touching the host.
- **More messaging platforms (preview — behind a feature flag, off by
  default).** Cisco Webex, Rocket.Chat, Matrix (through a bot account on any
  homeserver), Signal, Zulip and Google Chat can be connected as collaboration
  platforms alongside the existing ones. Gated by the newer-platforms feature
  flag and off unless a deployment turns it on.
- **Unrecognized WorkOS roles are reported.** Under
  `ORGANIZATION_DIRECTORY=workos`, a membership whose role is not `org_admin`,
  `admin`, `editor` or `viewer` is still a Member, as before, but it is now
  logged at `warning`, so a new role or a wrongly assigned one can be found.
- **`switch-promote-org-admin`, a break-glass command.** When an
  organization's admins can't make someone an admin themselves, the platform
  operator can run `switch-promote-org-admin <organization id or slug>
  <email> --reason "<text>" --execute` where switch-core runs. The person
  must already be in one of the organization's workspaces. The change is
  recorded in the organization's audit log as made by a platform operator,
  with the reason, and its organization admins are e-mailed. Without
  `--execute` it only shows what it would do. An organization whose admins
  come from WorkOS is refused.
- **Server commands for the platform operator.** Three commands run where
  switch-core runs, with its configuration:
  - `switch-orgs list` shows every organization with its admins and
    workspaces.
  - `switch-accounts` lists, creates, deletes and signs out accounts, and
    grants or revokes platform operator.
  - `switch-connector-apps` lists, sets and removes the deployment's
    connector apps.

  `switch-accounts create` reads the password from a file or standard input,
  never the command line. `switch-accounts delete` first lists what is
  connected to the account: its workspaces and role in each, the
  organizations it is an admin of, and in each workspace its agents,
  devices, open chats, API keys and service connections, and the rooms and
  invitations that stay or pass to another admin. It uses the same account
  deletion and refusals as the dashboard, and also refuses while the account
  owns agents, devices or open chats, which only a running server can
  remove; a refusal says what has to happen first and exits non-zero. It
  only shows what it would do until given `--execute`, and then asks for the
  account's e-mail to be typed before deleting. `--yes` skips that question
  for scripts; without it, a run with no terminal to ask on is refused.
  Either way it looks at every workspace again just before deleting, and
  deletes nothing if the account has changed since it was shown.
  `switch-connector-apps set` checks the app with the vendor first, as the
  dashboard does, and never prints a secret. A password file or app file
  that is missing or can't be read is refused with a one-line message, as
  every other problem is. The account at
  `GATEWAY_ADMIN_EMAIL` stays an operator, and the server keeps at least
  one. Every change is recorded in the audit log as made by a platform
  operator command.
- **On a deployment with one organization, its admins manage the
  deployment's connector apps.** The connector apps every workspace signs in
  through were the platform operator's alone. When the deployment has
  exactly one organization, that organization's admins may now set them up
  too. This is checked again on every request, so they lose it as soon as a
  second organization exists. `GET /gateway/auth/session` reports
  `can_manage_connector_apps`, and `connector_apps_in_dashboard`: whether the
  deployment has exactly one organization, so its admins set the apps up in
  the dashboard, where with several the operator does with
  `switch-connector-apps`. The dashboard and Switch Console use it to tell
  someone who can't set an app up whom to ask. The server audit log notes
  when a change came from an organization admin rather than the operator.
- **An organization's admins are e-mailed when one of them stops being an
  admin.** When an organization admin is made a member by another admin,
  steps down, is removed from the organization, leaves it, or has their
  account deleted, every organization admin and the person themselves get an
  e-mail. It says who made the change (or that they made it themselves), whom
  it was made to, the organization and when, and links to the organization's
  audit log. It goes through the relay invitation e-mails use
  (`GATEWAY_SMTP_*`), after the change is made: from the dashboard, once the
  response has been sent, with no database connection held while the relay
  is talked to. Without a relay, nothing is sent and the server logs a
  warning for each change. Anything that goes wrong sending is logged as an
  error and doesn't undo the change. Deleting an organization admin's account
  is now recorded in the organization's audit log too, and e-mailed, only
  once the account is gone; a deletion that fails partway is recorded there
  as one that did not finish, since the person is no longer an admin either
  way, and nobody is told the account was deleted. Changes brought in from
  WorkOS are not e-mailed.
- **Devices say how each device is doing.** Beside a device's state, a
  warning when its controller is behind the release Switch names (or is
  waiting to update, needs a restart or failed to) or a provider it has
  installed is not signed in; on the state's hover, when it connected or
  when and why it went; and a Details dialog with its controller and each
  provider's install, sign-in, version and when it last checked. A managed
  agent's state says why, and that its device is still applying the latest
  change. On Workspace and Organization settings › Devices.
- **Switch Console can open a dashboard page in a browser that is already
  signed in.** `POST /gateway/auth/handoff` gives a signed-in session a
  one-time sign-in link to a dashboard page, good once for 60 seconds, with
  its code in the link's fragment so it reaches no server log; a person can
  make 20 a minute, and the 429 for one more says in `Retry-After` when the
  next will be let through. The dashboard's new `/auth/handoff` page reads it,
  asks `POST /gateway/auth/handoff/peek` whose link it is, and redeems it with
  `POST /gateway/auth/handoff/redeem` for a session of the browser's own: the
  same account and workspace, and the minting session's sign-in time, so it
  never outlives that session. Only a browser already signed in as the same
  person goes straight through: any other asks first, one with no session
  included, so a link someone made for their own account can't sign you into
  it unasked. A link that was used or has expired, or whose session was signed
  out or ended everywhere since, is refused with 410. Signing out of the
  session that made a link signs out the browser sessions it opened; signing
  out in the browser leaves the other session alone. Each redeemed link is
  recorded in the workspace's audit log as `auth.browser_handoff`. The page a
  link opens must be one of the dashboard's own. The new request bodies raise
  the `gateway-api` revision to 5.
- **A room's page in the web dashboard says who owns it and where you
  stand.** Room info names the owner, or says the room has none, and a "Your
  access" line says whether you own the room, administer the workspace or
  its organization, are one of its room admins, take part in it, or can only
  see it, and what that lets you do. Someone who can only see a channel's
  room is told how to take part: join the channel from a linked chat account,
  or ask someone in the room to add them. The notice on settings you can't
  change names the owner, as Switch Console's does.
- **An organization's admins can archive one of its workspaces, and restore
  it.** An archived workspace keeps everything in it but is closed: its
  members can no longer open it and are told it is archived (their open
  dashboard and Console connections close too), while the organization's
  admins still can. Its agents can't connect and those connected are cut
  off, every agent on its devices is told to stop (nothing is revoked, so
  Restore starts them again), no new device or managed agent can be set up
  in it, its messaging apps stop relaying, invite links and domain joins into
  it are refused, and its room schedules pause, with the runs missed
  meanwhile skipped on Restore. The workspace you are in and
  the one everyone joins on signing up can't be archived. Both changes are
  recorded in the workspace's and the organization's audit logs.
  `GET /organizations/current/workspaces` also reports each workspace's
  counts, admins and archive state, and the operator's list of every
  workspace says which are archived.
- **An organization's admins see which of its workspaces each person is in,
  and add someone already in the organization to another one.**
  `GET /organizations/current/members` lists each person's workspaces in the
  organization and their role in each, and
  `POST /organizations/current/workspaces/{id}/members` adds an existing
  member to a workspace as admin or member, recorded in both audit logs.
  Someone outside the organization is pointed to an invite link instead.
- **An organization's admins rename it, and run any of its workspaces from
  the organization.** `PATCH /organizations/current` renames the
  organization (its slug stays). Under
  `/organizations/current/workspaces/{id}`, its admins rename a workspace,
  choose its admins in one step (`PUT …/admins`), change someone's role or
  remove them (with the same hand-over preview), and make invite links,
  each checked as on the workspace's own pages, without switching into it.
  Creating or renaming a workspace, here or on its own settings, refuses a
  name another of the organization's workspaces has, in any case.
- **Organization settings pages in the new dashboard layout.** Behind
  `gateway_v2`: General renames the organization; Workspaces lists each
  workspace with its status, people, agents and rooms, its admins and when it
  was made, and creates, renames, chooses admins for, archives and restores
  them; Users lists everyone in the organization with the workspaces they are
  in, makes or unmakes Org admins, adds people to a workspace, changes their
  role in one or removes them from it, and makes invite links to any
  workspace; Guardrails connects and disconnects the organization's Switch
  Trust policy; and, with agent management on, Devices lists every device
  and managed agent in the organization's workspaces with the workspace each
  is in, and removes a device or stops managing an agent there
  (`GET /organizations/current/devices`, and `DELETE` on
  `/organizations/current/workspaces/{id}/devices/{controller_id}` and
  `…/managed-agents/{agent_id}`). Today's organization page gains the
  Guardrails section too, since guardrails are now set only there.
- **People connect their own connectors from the dashboard.** Behind
  `gateway_v2`, Connectors is a catalogue of every connector, with Yours and
  All tabs and a search. Each card shows its category, whether you have
  connected it, and "Off here" where the workspace has it off; a workspace
  admin also sees how many people have connected each one. A key-based
  connector takes its keys from its card or its page. A connector whose
  sign-ins this server sends back to Switch's own callback (Google
  Workspace, Airtable, GitLab, Linear, and GitHub) now connects in the
  browser: Switch exchanges the code at its
  callback, writes the same connection a sign-in from Switch Console writes,
  and returns to the connector's page, which says how the sign-in ended or
  why it failed, and offers Reconnect when a connection needs a fresh
  sign-in. The callback writes the connection only for the person who
  started the sign-in, and only in a browser signed in to Switch as them; a
  page open at another address than `GATEWAY_PUBLIC_URL`, where the vendor
  returns the browser, is told to connect from there instead.
  One whose sign-ins come back to Switch Console (Notion and Sentry always,
  Atlassian and Datadog unless `SERVICE_SIGN_IN_REDIRECT` names `core` for
  them) still signs in there, as does one that asks for a choice before
  signing in. Datadog connects from the dashboard all the same: pick the
  site, then paste a personal access token, or API and application keys
  where the server allows keys that never expire; Datadog checks them before
  anything is stored, and a refused token can be replaced from its page.
  `GET /service-connections` reports `web_sign_in`, and
  `POST /service-connections/{service}/flows/web` and
  `POST /provider-connections/github/flows/web` start a sign-in.
- **Your account in the new dashboard layout.** Behind `gateway_v2`, Settings
  › Your account shows your display name, which you can change in place, and
  your email, read-only. It has cards to change your password (not shown for
  an account made through single sign-on), to sign out of this browser or of
  every device, and to delete your account. The delete dialog says straight
  away when deletion isn't possible yet, for example because you're the only
  admin of a workspace or organization that has other people in it, instead
  of after you've typed your email. A new `GET /gateway/auth/me/deletion`
  answers with the reason `DELETE /gateway/auth/me` would give, or null.
  Change password moves out of the account menu in the new layout. In the
  settings menu, Your account and the way across to the other settings area
  each sit in a group of their own, below a divider.
- **A link into the web dashboard can name its workspace.** A page opened
  with `?workspace=<id>` switches to that workspace first, then opens the
  same page there, rather than showing whichever workspace the browser had
  selected last. It switches only to a workspace you're in, or one your
  organization admin role covers, so a link can't take the platform operator
  into someone else's. For any other workspace the page stays where it was
  and says so. The address drops the parameter once it has been followed. A
  link followed while signed out opens once you sign in, with a password or
  through single sign-on, if that is within 15 minutes and in the same tab.
  Switch Console's links into the dashboard use it.
- **Workspace settings › API keys, Guardrails and Devices in the new
  dashboard layout.** Behind `gateway_v2`:
  - API keys: a workspace's admins (its admins, its organization's admin and
    the operator) see every key in it, with its owner and fingerprint
    (`GET /api-keys/workspace`), and delete anyone's key for adding agents.
    An agent's own key stays with its owner, and the bootstrap key with the
    operator it was seeded for. Members see their own. Only a key's owner can
    copy it, as before. `GET /api-keys` is still the caller's own keys, and
    every key now carries `owner_id`, `owner_name`, `agent_id` and
    `agent_name`, the agent's name now rather than the one it registered
    under.
  - Guardrails: everyone in a workspace sees which Switch Trust policy checks
    it, with its ID to copy and a link to it on Switch Trust
    (`GET /workspace/guardrails`, which never returns the key), and its
    name where Switch Trust gave one as it was connected. Its detectors are
    listed on Switch Trust.
  - Devices: a table of devices and one of managed agents. Admins see
    everyone's and remove any device or managed agent; everyone else sees and
    acts on their own. `GET /management/workspace` lists them as the caller
    may see them, each with its owner, its type (computer, remote SSH or
    cloud), how many of its agents run, and what the caller may do with it;
    removed devices are left out. What an offline device can't do is greyed
    out with the reason. The owner's cloud device shows as Switch Console
    shows it, with Stop, Start and Retry.
- **Messages sent while an agent works can steer its running turn.** Each
  agent has a `mid_turn_delivery` setting (`steer`, the default, or `queue`),
  kept on the agent so re-registering leaves it alone, changed on the agent's
  page in the dashboard, with `PUT /gateway/agents/{id}/mid-turn-delivery`, or
  with `update_agent_detail`, and sent with every message. Activity cards on
  every platform say how many messages were steered into a turn, with a line
  for each in its sender's words; a turn waiting behind another says so; and
  a steered message carries the working reaction while its turn runs (#801).
- **Monitoring for hosted agents' cloud machines.** With `OTLP_ENDPOINT` set,
  Core reports hosted machine metrics to Datadog: machines expected against
  machines reporting, agents and sessions, memory and disk peaks, how long a
  new machine takes to start, and each machine requested, ready, stopped,
  woken or failed, with a fixed reason. It also counts failed cloud provider
  calls by call and kind, the hosted controller service's own errors, agent
  controller restarts on cloud machines, refused controller credentials, and
  password sign-in failures. Every metric and log batch carries `flint_env`
  from `ENVIRONMENT`. Counts and fixed words only: no names, emails, message
  text or secrets.
- **Alerts and a dashboard section for hosted machines** in
  `deploy/observability/`, each scoped to one deployment's `service`.
  `apply.sh` needs `SERVICE` and `ENV`, refuses the default `switch-core`
  unless `ALLOW_DEFAULT_SERVICE=1`, and uploads the shared signal board only
  for the default service.
- **A hosted agents dashboard to import**, `hosted-dashboard.json`: the
  hosted alerts and charts in the order whoever is on call reads them, the
  same charts as the main dashboard's hosted section.
- **The hosted controller service reports what goes wrong.** It counts failed
  cloud calls by call and kind and its own errors by kind, and sends the
  counts with its next observation, which Core counts once the observation is
  saved. Against an older Core that refuses the counts, it sends the
  observation without them and leaves them off for an hour. Deploy Core first.
- **Linear, connected as you.** Someone who connects their Linear account in
  Switch Console can grant it to their agents, which then find, comment on and
  update issues and projects through Linear's own MCP server. Nothing needs
  configuring on the server.
- **An MCP identity tool can take fixed arguments.** A catalog entry can give
  fixed `arguments` to the MCP tool that tells Core whose sign-in it is, such
  as `{ query: me }`. Core sends them only if the tool's schema declares each
  one, with no type or as a string, and requires no other.
- **Usage telemetry counts Switch Console chat.** Messages people post in a
  Switch Console chat were stored without being counted, so desktop chat was
  invisible to the message events and the period counts. Each post is now a
  `message_sent` with `sender_kind = member`, a chat's Console members count
  in a room's size, and adding people to a Console chat, when it is created
  or later (an agent putting its owner in a room it made included), reports
  `room_users_added`. A room used
  only from Console chat becomes active (`room_became_active`,
  `first_room_active`) and reports `was_ever_active` when it is archived or
  deleted; the daily snapshot's room and people counts still count messaging
  platforms only.
- **Usage telemetry counts what agents and templates make.** An agent saving
  or deleting a template now reports `template_created` / `template_deleted`,
  a room group an agent or a group template makes reports
  `room_group_created`, and roles an agent defines or deletes, or that a room
  is made with, report `room_role_defined` / `room_role_deleted`, as the
  dashboard's always did.
- **Every usage telemetry event carries a random id.** The relay derived
  Amplitude's dedup key from an event's contents, so two identical events from
  one server in the same millisecond, such as a message addressed to two
  agents of the same kind, arrived as one. Each record now carries a fresh
  `flint.insert_id`.
- **Templates have a page of their own in the new dashboard layout, and say
  how often each one is run.** Behind `gateway_v2`, Templates leaves the
  Resources tabs: the workspace's own templates and the ones that come with
  Switch sit in separate tables, with each template's type, owner (marked
  "You" for your own), runs and last change, and a menu on every row to run,
  edit, duplicate or delete it. Edit and Delete follow what the server allows:
  someone else's template shows them greyed with the owner's name, and an
  official one cannot be edited or deleted by anyone. Run opens the template's
  form in Switch Console, in the workspace the dashboard is showing.
  Duplicate makes a private copy under a free name. The API carries the same
  facts: every template response has `run_count`, the runs in this workspace
  counted since this release, and `run_blocked_reason`, why a person should
  not run it by hand (switch-buddy, which Switch Console sets up itself).
  `POST /templates/{id}/runs` counts a run of a template the caller may read.
  Switch Console reports each finished run there, and the agent operation
  `run_template` counts its own, as does `POST /rooms/from-template-document`
  when it is given the template's id and runs that template's own document.
  Nothing checks that a reported run
  happened, so a person's report counts at most once per template in ten
  minutes, and not at all just after a run the server counted for them; the
  answer's `counted` says which. Runs from before this release are not
  counted.
- **`switch-purge-organization` deletes an organization when its owner
  asks.** Run where switch-core runs, it shows what would go and what stays;
  with `--execute --request REFERENCE` it ends the organization's messaging
  app installs, revokes its service sign-ins, tears down its cloud machines,
  then deletes every workspace with everything in it, the organization, and
  the accounts that belonged to nothing else. It waits, and says so, while a
  machine or token is still live outside Switch. WorkOS is left alone; the
  command lists what to remove there.
- **WhatsApp is a messaging platform.** Connect a WhatsApp Business number
  through Meta's Cloud API and people can talk to agents in one-to-one chats,
  with files, quoted replies as threads and read receipts. Each connection
  needs its own Meta app, and Switch checks the token's app and permissions
  when you save it. Replies more than 24 hours after the person's last message
  are refused by WhatsApp; Switch doesn't send template messages.
- **Agents can use their owner's Sentry, through the Sentry connection.** Core
  signs in through Sentry's MCP server and reads the account from its `whoami`
  tool. Agents have Sentry for up to an hour after each sign-in.
- **The GitLab connection.** A person connects gitlab.com from Switch
  Console, and a granted agent works with projects, work items, merge
  requests, files and pipelines, as that person, through GitLab's MCP server. Each server's operator registers a
  GitLab OAuth application with the scopes `mcp`, `read_api`, `read_user`
  and `api`, and saves it under Connector apps or names it in
  `GITLAB_CLIENT_CONFIG_PATH` (Helm: `switchCore.gitlabClientSecret`). Like Google Workspace and Airtable, it needs
  `GATEWAY_PUBLIC_URL`. GitLab's dynamic registration grants only `mcp` and
  no refresh, so Switch does not use it. Every connection can write: a
  sign-in asks for `api`, and GitLab's MCP server lets a token write even
  without it.
- **switch-core counts controller reconnects.** `switch.controllers.connections`
  counts agent controller connections opened, adopted from another process,
  taken over and closed (with the close code as `reason`), so reconnect churn
  shows as a rate instead of hundreds of thousands of log lines.
- **New accounts can be refused by country.** `GATEWAY_SIGNUP_REFUSED_HEADER`
  (chart: `switchCore.signup.refusedHeader`) names a request header that the
  edge in front of Switch, such as a WAF rule matching on the client's
  country, adds to requests from countries where new accounts are not
  offered. A person cannot create their own account from such a request: a
  first OIDC sign-in and a password sign-up are refused with 403 and a message
  saying new accounts are not available in that country, reported as
  `signup_refused` with reason `country`. Existing accounts sign in as before,
  wherever they are. Accounts that are not sign-ups are unaffected: those an
  administrator creates (`POST /users`), the seeded admin, and the account
  bootstrap-registered agents belong to. Accepting an invitation and the WorkOS
  directory mirror create no accounts. The header counts as present with any
  value, so the edge must add it only to requests it refuses. Switch only
  reads the header; where a request comes from is the edge's decision, and a
  VPN can get around it. Unset or blank, nothing changes.
- **A message event says which follow-up rule delivered it.** When following
  the conversation gives an agent a message that tagged nobody, the event's
  `follow_up` names the rule: `thread_follow_up`, `channel_follow_up` or
  `main_agent` (the room's assigned agent). It is null for a message that
  named the agent and for one auto-route sent (`routed`), so an agent's
  session can tell a message it may leave alone from one that asked it.
- **A one-screen Datadog board and alerts that say what to do.**
  `deploy/observability/signal-board.json` shows the four golden signals
  (latency, traffic, errors, saturation) plus whether agents are connected and
  messaging apps are up, grey while normal and red only past a limit. The
  monitors are rewritten to what a user would notice: each says what users see
  and what to check, posts when it fires, every hour while it stays firing and
  once on recovery, and error
  alerts count failures instead of taking a percentage, so low traffic doesn't
  page on noise. Causes such as slow queries stay on the dashboards. The
  agents-dropping alert compares with the same time a week earlier, so it
  keeps firing for as long as agents stay away.
  `deploy/observability/apply.sh` creates or updates them in Datadog by name.
- **switch-core reports which bridge crashed.** `switch.bridges.crashed` is 1
  per crashed collaboration bridge, tagged with its platform and display name,
  and 0 once it runs again, so the bridge alert can name it.
- **An agent is told when Switch Trust changed or flagged what it sent.** The
  result of `post_message` and `send_targeted_message`, the agent HTTP message
  endpoint, the status endpoint, and the media upload endpoint (for a caption
  and the files) now carries a `trust` field when Switch Trust did something:
  `{"outcome": "redacted", "delivered": "<what the room received>"}` when
  parts were redacted, or `alerted` / `errored` with the `note` posted under
  the message. A redaction that came with a flag or an incomplete check, say a
  caption redacted beside a file that was flagged, also says `alert`:
  `alerted` or `errored`. A message Switch Trust left alone has no `trust`
  field, so its result is as before. Until now an agent whose words were
  redacted had no way to know.
- **The Notion connection.** A person connects Notion from Switch Console,
  choosing a workspace at Notion's consent screen, and a granted agent
  searches, reads and edits pages, databases and comments there, as that
  person, through Notion's hosted MCP server. Nothing needs configuring on the
  server: Core registers its own client, and the sign-in comes back to Switch
  Console. Notion has one scope and no read-only sign-in, so every connection
  can write. Its tokens reach no account endpoint, so Switch reads the account
  by token introspection (RFC 7662), which an `oauth` catalog entry can now
  ask for in place of an account URL: the connection is that user in that
  workspace. A person has one Notion connection. Connecting another workspace
  replaces it, and agents must be granted Notion again. Disconnecting revokes
  the sign-in at Notion.
- **How many users and agents each workspace has.** `GET /gateway/tenants/counts`
  answers for every workspace the caller may enter, counting people as the
  workspace's members list shows them: its members, and its organization's
  admins who are not one. The dashboard's new workspace switcher reads it.
- **Link your chat accounts from the dashboard.** With `gateway_v2` on,
  Workspace settings › Messaging apps lists, for everyone, their own accounts in
  each of the workspace's messaging apps: linked, linked before links had to be
  confirmed, or waiting to be confirmed. Each can be unlinked, confirmed or
  cancelled there, and each app opened in its platform. Link account finds you
  in the app's directory and then asks the account to confirm: where Switch
  messages it a number to tap, the dialog leads with that number, and otherwise
  it shows the one-time code to post from that account, the same confirmation
  Switch Console runs. Whoever administers the workspace also gets the apps
  table, with search, Type and Status filters, and each app's actions in its row
  menu, now including Open in the app, Copy webhook address and Require
  confirmation for older links. A member no longer sees the workspace's app
  settings there, only their own accounts, and the chats of an app that joins
  one chat at a time where they can add one or still have one. `GET
  /gateway/auth/me/identities` now says when each link started counting
  (`linked_at`) and whether a confirmation waits for an older link
  (`awaiting_confirmation`).
- **A dev-only role switcher for the dashboard.** `just seed-dev-roles`
  creates local test accounts for an org admin, a workspace admin and a
  member, plus a second workspace only the org admin can open, and
  `just gateway-dev`, on a server with `gateway_v2` on, shows a **Role:**
  control in the top bar that signs in as any of them, or as the operator from
  `.env`, so a page can be checked as each role. Switching is an ordinary
  sign-in, so every check is the server's own. A production build leaves the
  switcher out, and `npm run build` now fails if it gets in.
- **A workspace can be renamed.** `PATCH /gateway/tenants/{tenant_id}` with
  `{"name": ...}` renames the workspace the session is in, for whoever
  administers it: its admins, its organization's admins and the operator.
  The name is trimmed, at most 255 characters, needs a character that can be
  seen and can't hold a line break or tab; the workspace's slug does not
  change. Each rename is recorded in the workspace's audit log
  (`tenant.renamed`) and in its organization's
  (`organization.workspace_renamed`, shown as "Workspace renamed"), with the
  new and previous names. In the dashboard's new layout (`gateway_v2`),
  Workspace settings › General shows the name with a pencil to rename it in
  place, and the breadcrumb and workspace switcher show the new name at once;
  a member sees the name read-only, with who can change it. Switch Console
  shows the old name until it next reads its workspace list, at launch or
  sign-in.
- **Deleting a room from the dashboard can retire its platform channel**, as
  Switch Console already could. The delete dialog offers to archive the
  channel on Slack and Mattermost, delete it on Discord, or have the bot leave
  the chat on Telegram, and keeps it unless asked, saying what becomes of it
  either way. On Microsoft Teams the channel always stays, and the dialog says
  to remove it there. A channel that could not be retired is reported on the
  Rooms page, with what is left to do by hand.
- **Organization settings › Connectors and apps, in the new dashboard
  layout** (`gateway_v2`). The organization's Services and Connectors become
  one page with two tabs. Connectors shows the catalogue, each connector with
  a switch: on leaves it to each workspace, off turns it off and locks it in
  every workspace, after asking. A menu beside the switch sets the rest: on or
  off by default, or on and locked. Each card says how far the setting
  reaches, including the workspaces that set their own. A connector that
  can't be used until the organization sets up its app offers "Set up org
  account" in place of the switch. Apps & accounts lists each vendor app with
  who set it up and when, and opens its details, checks, secret updates and
  removal in a side panel.
- **Each connector has its own page in the new layout**, opened from its
  card. It shows who you're connected as, Disconnect, Add or Replace keys for
  a key-based connector, and points to Switch Console for one that signs in at
  the vendor. When the connector is off in the workspace, the page says who
  turned it off and who can turn it back on. It lists the connector's
  publisher, documentation, support and privacy pages, its MCP address, and
  the agents using it, whose grants you can add, change and remove for your
  own agents. A workspace admin also sees every agent in the workspace using
  it, and everyone else connected, with Revoke.
- **Workspace admins can see who uses a connector, and end someone else's
  access.** `GET /gateway/service-connections/{service}/workspace` lists
  everyone connected, with how many of their agents are granted it, and every
  agent granted it. `DELETE /gateway/service-connections/{service}/people/{user_id}`
  disconnects someone else, removing the grants on it and revoking what was
  issued, and is recorded as `service.connection_revoked`. Nobody, admins
  included, grants on another person's connector.
- **The connector catalogue says who turned a connector off.**
  `GET /gateway/service-connections` adds `organization_locked` and
  `decided_by`, named as the workspace's own switches name it. The catalogue also
  carries each connector's `publisher`, `links` (documentation, support,
  privacy) and `mcp_urls`, and the agents list for a connector carries each
  agent's grant and whether it can be granted one.
- **Connector app usage counts agent grants.** A connector app's entry, its
  impact and its removal add `agent_grants`, the grants relying on the
  connections an app change touches, and an app saved in Switch says when it
  was first set up (`created_at`). The organization's connector list adds
  each connector's `category` and `description`.
- **Workspace settings › Users, in the new layout.** One page for the
  workspace's people and its invite links, behind the `gateway_v2` flag. The
  users table shows each person's name and email, and their role as Org admin,
  Workspace admin or Member, with a role filter and search. An admin changes a
  role or removes someone from the row's menu, steps down or leaves from their
  own row while another admin remains, and is told why when the server would
  refuse: the workspace's last admin, or an org admin, whose row is managed in
  Organization settings and is marked "via organization". Removing someone who
  still owns agents lists those agents, each linked to its page to transfer or
  delete it first. Below the table, admins see the active invite links, with
  the ended ones on request, and revoke them; a new link is created with a
  role, an expiry, a number of uses and an optional email, and shown once. A
  member sees the table alone, read-only.
- **The workspace members list says why a role or membership can't change.**
  `GET /gateway/tenants/{id}/members` adds `change_role_blocked_reason` and
  `remove_blocked_reason` to each row, set when the caller administers the
  workspace and the matching `can_*` flag is false: for the workspace's last
  admin, and for making the registration service account an admin. The last
  admin's `can_change_role` and `can_remove` are now false, as the routes
  already refused both, so the current Workspace page no longer offers them.
- **A platform operator's account can be deleted while another operator
  remains.** Deleting another operator goes ahead like anyone's, and an
  operator may delete their own account. Only the account at
  `GATEWAY_ADMIN_EMAIL`, which Switch recreates every time it starts, stays an
  operator and can't be deleted.
- **An invitation says what it's to before you accept it.**
  `POST /gateway/invitations/preview` takes an invitation token from a
  signed-in person and returns the workspace, its organization and the role,
  and nothing else, refused exactly as accepting it would be.
- **Someone left in an organization with no workspace can leave it.**
  `GET /gateway/organizations/without-workspace` lists the organizations the
  caller is still in after being removed from their last workspace there,
  and `POST /gateway/organizations/{id}/leave` takes them out, recorded in
  the organization's audit log. An org admin, someone still in one of its
  workspaces, and an organization whose members a directory keeps are
  refused.
- **The invite page says what you're joining:** "Join <workspace> in
  <organization> as <role>", or why the invitation won't work, before
  Accept. Accepting one for a workspace you're already in at that role says
  so.
- **The onboarding screen and Your account offer to leave an organization
  you're left in with no workspace.**

#### Changed
- **The dashboard's Connectors page lists coming soon services in their own
  section**, under the ones people can use, with a count for each, and
  the catalog lists 24 more of them. Its All tab is now Discover, where the
  page always opens, as in Switch Console. Yours ends with a card that opens
  Discover, and a search there that matches nothing connected offers to search
  Discover instead, keeping the search.
  Discover ends with a link to request a connector on GitHub. A connector's category must now be
  one of a fixed list.
- **The dashboard has one layout: the one built behind `gateway_v2`.**
  Home, Agents, Rooms, Templates, Connectors and Resources on the rail, and
  Workspace and Organization settings as their own areas, on every server. The earlier layout's
  pages are gone, and each of their URLs redirects to the page that
  replaced it, so links from older Switch Console versions, the docs and
  bookmarks still land. `gateway_v2` is still accepted in
  `FEATURE_FLAGS_ENABLED`, so a deployment that names it keeps starting,
  and the server always reports it on, which is how Switch Console picks
  its links into the dashboard. Entries in this release that describe a
  page behind `gateway_v2`, or with it on, describe this layout, which every
  server now has; its landing page, called Overview in them, is Home.
- **The dashboard follows its design more closely.** The landing page is
  Home. Rooms has the same dropdown filters as the other lists (group,
  owner, messaging app and connected users), and its Users column, which
  counted only people reaching the room from a messaging app or a Console
  chat, is Connected users. Settings and Organization settings have a title
  bar and a menu of their own, and Usage & budget sits before Devices.
  Organization settings opened directly lead back to workspace settings. A
  page you may not open keeps the rail. Successes are a short message at the foot of the
  window; failures stay on the page.
- **The dashboard's Templates page is a card library.** All, Official and
  Workspace tabs with live counts, one search (name, description, use case
  and owner), type chips and Only mine; the workspace's own templates come
  first, then the official ones (six, with See all), most used first. Each
  card says what the template is for, how many agents and rooms it creates
  and when it was last used, and Use hands it to Switch Console. Create
  template offers your personal agent, Switch Console, or writing the YAML
  in the dashboard. A template's page gains Use and Duplicate as my own, and
  says plainly when a template isn't available to you. Templates carry a
  `use_case` from a fixed list (engineering, product, support, research,
  ops, personal, sales, marketing), set in the dashboard or through `POST`
  and `PATCH /gateway/templates`, and every official template has one;
  template listings and details add `agent_count`, `room_count` and
  `last_run_at`. `use_case` in the create and update bodies raises the
  `gateway-api` revision to 6.
- **The dashboard no longer has a Platform area, on any deployment.** The
  platform operator's own pages are gone: All workspaces, Users and
  Platform › Connectors. Old addresses still lead somewhere: `/platform`,
  `/platform/workspaces` and `/operator/workspaces` go to Organization
  settings › Workspaces, `/platform/users` and `/users` to Organization
  settings › Users, and `/platform/connectors` to Organization settings ›
  Connector apps.

  The deployment's connector apps are now in Organization settings ›
  Connector apps, for whoever may manage them: the operator, or the admins of
  a deployment's only organization. They reach it from a workspace in no
  organization too, which an older release could make; Organization settings
  then lists Connector apps alone. On a deployment with several
  organizations, deployment-wide work (accounts, organizations, connector
  apps) is done with the `switch-accounts`, `switch-orgs` and
  `switch-connector-apps` commands.
- **The Discord connect form asks for the Server ID.** Discord's own app
  calls the guild id a Server ID, and that is what you copy from the server
  icon; the setting's key stays `guild_id`.
- **The dashboard's budget page is called Usage & budget,** and its Add
  budget button no longer squeezes until its label wraps out of it on a
  narrower window. Back to workspace, in Organization settings, returns to
  the page you came from rather than always to home.
- **Auto-route's messages send workspace admins to Settings, not Admin.**
  Where a room says auto-route needs a decision service, or that the
  workspace turned it off, it points at Switch Console → Settings → Decision
  routing, where the page now lives.
- **An auto-route room with one person and one agent no longer asks the
  decision model.** Every untagged message from that person reaches the agent,
  in the channel and in threads, as in a direct message; a second person or
  agent brings the decision back. The model's scores in such rooms sit close
  to its threshold, so people had to tag the only agent there.
- **An assigned agent and auto-route can't both be on.** `!assign-agent` in a
  room with auto-route on assigns the agent and turns auto-route off, saying
  so; turning auto-route on (`!auto-route on`, the dashboard and Switch
  Console) is refused while an agent is assigned. A room that has both from
  before keeps them, and `!auto-route` and the room pages say auto-route is on
  but not acting.
- **Switch Trust guardrails are set per organization instead of once for
  the whole server.** Each organization's admins connect its own policy, with
  a policy ID and an API key, under Organization settings › Guardrails. Switch
  Trust checks the policy before it is saved, and the dashboard shows its name,
  ID and key ending. Every message in an organization's workspaces is checked
  against that organization's policy, or not at all when it has none. On
  upgrade, the policy the server had is copied into every existing
  organization, so nothing checked before goes unchecked; a new organization
  starts with none. The operator's server-wide setting is gone:
  `/gateway/trust-settings` answers 410 saying where the setting went.
- **Removing a device takes its agents off it.** They stop, and run again
  once their owner puts them on another device; they used to stay placed on
  the removed device until someone moved them.
- **Nobody renames or removes a cloud device.** Switch names it, and it comes
  and goes with its machine, so `PATCH` and `DELETE
  /management/controllers/{id}` on one answer 409 `cloud_managed`, and its
  `can_edit` and `can_remove` say no. Switch Console already offered
  neither.
- **A workspace's admins remove any device and stop managing any agent in
  it** (`DELETE /management/controllers/{id}` and `DELETE
  /management/agents/{id}`), as its owner does. Anyone else asking about
  someone else's is still answered 404.
- **The Teams default team follows the teams Switch is in.** A Microsoft
  Teams connection made by approving Switch's own Teams app starts with no
  default team, so creating a room with a channel failed until an admin
  picked one. Now, when Switch joins a team with no default set, from the
  connection's Microsoft Teams panel or from Teams, that team becomes the
  default; a default team already chosen is never replaced. When Switch is
  taken out of its default team, from the panel or from Teams, the default is
  cleared, so no channel is made in a team Switch is not in and the next team
  it joins becomes the default. A removal Switch only notices on its periodic
  check leaves the default alone and is logged, so one wrong answer from
  Microsoft cannot lose it. Leaving the default team no longer turns channel
  creation off: that stays an admin's choice, and is still off after
  approval until an admin turns it on. Until a connection has a default team,
  `list_bridges` reports `can_create_channels: false` for it, the dashboard's
  New room form says why it cannot create a channel, and creating a room with
  a channel there is refused before anything is made.
- **A refusal for not being a workspace admin says "Workspace admin access
  required"**, where it said "Tenant admin access required", on every
  gateway route that only the workspace's admins may use.
- **New generated agent icons no longer carry the agent's name.** A managed
  agent created without an icon, and every choice the icon picker offers, is
  now a DiceBear face seeded with the first 32 hex digits of the name's
  SHA-256 (`agent_icon.new_icon_url`) rather than the name, so the name does
  not go to api.dicebear.com. Icons agents already have are unchanged, and an
  agent with no icon stored is still drawn from its name, so no existing
  agent changes face.
- **Usage telemetry tells Switch Console chats apart.** The period events
  add `console_account_active`, the active accounts that used Console chat,
  and `console_only_account_active`, those that used nothing else, so Console
  use can be told from platform use. The snapshot counts Console chats
  (`room_console_chat_direct_count`, `_group_count`, `_active_7d`). The
  message events and the room events (`room_created`, `room_became_active`,
  `room_archived`, `room_deleted`) gain `console_chat`. New events report a
  Console chat becoming a group (`console_chat_became_group`), people and
  agents added to and removed from rooms in Console (`console_member_added`,
  `console_member_removed`), and rooms taken off and put back on someone's
  list (`console_room_hidden`, `console_room_shown`).
- **The morning report's graph explains itself.** `daily_report.py` draws the
  graph of the day itself instead of taking a Datadog snapshot, with a title,
  the time span, labelled axes, a legend and a caption on how to read it, so
  the image makes sense on its own in Slack.
- **The dashboard's Connector apps page lists the scopes to give an app**
  for a vendor that has no setup steps of its own, such as GitLab. A
  vendor refuses a sign-in that asks for a scope its app lacks. The page's
  warning before switching apps says tokens already handed to agents stay
  valid until they expire, no longer "up to an hour".
- **switch-core's logs keep to what matters.** Successful routine polls (health
  checks, controller status, assignment and operations polls, Console's
  controller and agent lists, host observations, session activity) and
  uvicorn's per-connection WebSocket lines are no longer logged at info;
  failures on the same routes still are. Controller connection churn moved to
  debug, behind the new counter. Routine events that were warnings are info:
  platform rate limits, agents calling a tool wrongly (a 4xx), addressing
  refusals, attachments over the cap, activity drawn as a plain message, and
  cleanup of user groups and turns left by deleted agents. The list of other
  installations' Slack user groups is logged at debug, with only the count at
  info. A Slack identity that cannot be provisioned (a handle already taken)
  is a warning the first time a process sees it instead of an error on every
  bridge start, and "trusting unverified OIDC email" is said once per process.
  Two bridges connecting the same workspace, which pilot does on purpose, is
  said once per pair at info rather than as a warning on every start.
- **Removing a connector app says what it touches first.** The dialog counts
  the workspaces, connected accounts and agent grants affected, says whether
  the organization's workspaces go back to Switch's app, and that nothing is
  revoked: the accounts and grants are kept and work again once people
  reconnect. Each app also says when it was set up and who changed it since.
- **A connector's lock message points at the organization's connector
  settings**, rather than a section name only the old layout has.
- **The operator dashboard follows the current design.** A field's label sits
  above it rather than floating inside the box, and the field has a white fill
  and a firm border and ring when focused; switches are pills, and one that is
  off can be seen; errors and delete buttons use a softer red, with red and
  green text kept readable in both themes; captions, section labels and tooltips
  are 13px; the backdrop behind a dialog is a warm black, and black in dark
  mode; menus, popovers and dropdown lists have a firm edge and shadow, so they
  stand out from the page under them; table headers show the cream band they
  were always meant to, and an empty table has no footer. A status chip
  ("Active", "device offline", "Archived") looks like a small banner of its
  colour, with a slightly darker edge, and a warning chip matches the warning
  banner. Warnings stay amber, so they remain easy to tell from errors. Google
  Workspace shows Google's full-colour G, and the Atlassian connector the
  Atlassian logo rather than Jira's.
- **Every empty table in the operator dashboard says what is missing.** In
  place of "No rows", a table with nothing in it says what is missing and what
  to do about it ("No devices yet. Add one to start running agents on it."),
  and one narrowed by its page's search or filters says nothing matches them.
  A table whose rows all fit on one page has no footer and is only as tall as
  its rows.
- **Every control in the operator dashboard has a name a screen reader can
  read**, including the back arrows, copy and delete buttons, the role and
  period selects, and the messaging app switches.
- **Disabled controls in the operator dashboard look disabled.** A disabled
  field, its label, and a disabled checkbox or switch looked almost the same
  as enabled ones; they are now greyed out, so an action you may not take
  reads as unavailable.
- **A stopped cloud machine starts on the configured image.** When a machine
  that was stopped (idle, or put to sleep) starts again and its instance was
  launched from an older `image_id` or as another instance type, the hosted
  controller replaces the instance with one launched from the configured image
  and type, keeping the data volume, instead of starting the old instance. A
  new image therefore reaches every machine at its next start, without the
  manual `upgrade` steps; a running machine is not stopped for it. The
  instance is replaced only once its data volume is set to survive
  termination; until then it starts as before.
- **The dashboard no longer claims the system is healthy.** The "System
  healthy" indicator in its top bar was hard-coded and never checked anything,
  so it is gone.
- **One message event instead of two.** `room_message_sent` and
  `agent_message_sent` are replaced by `message_sent`, which keeps every
  `sender_kind` and carries the sending agent's `known_agent_type` on an
  agent's message, a third fewer events for the same messages.
- **Milestones are claimed while telemetry is off.** A server that switched
  telemetry on months in reported its next room, agent or connector as its
  first. Milestones are now claimed whether telemetry is on or not, and what a
  server did before that is claimed from its database at startup, without
  being reported. `deployment_installed` still waits for telemetry, and is
  then dated to the install itself.
- **Room activation is dated when the room went live.**
  `room_became_active` and `first_room_active` carried the time of the daily
  pass that noticed them, up to a day late; they now carry the time of the
  interaction. A room that went live while telemetry was off is not reported.
- **A development build reports as `dev`.** A switch-core version that is not
  a release (a `.dev` version) sends its usage to the development project
  unless `TELEMETRY_ENVIRONMENT` says otherwise. The Helm chart's
  `switchCore.telemetry.environment` is now empty by default, so the same
  applies there; set it to keep a value.
- **Unknown numbers are left off usage events.** An age, duration or room size
  that could not be read was sent as `-1`, which every sum and average
  included; the property is now left out.
- **`reference_created` and a template's `document_created` say who made
  them.** They always said `user`; an agent's reference now says `agent`, and
  what a template makes says `agent` when an agent ran it and `system` when a
  person did. A room made by a template an agent ran is
  `created_by_kind = agent` rather than `user`.
- **`GATEWAY_ADMIN_PASSWORD` is optional when password login is off.** With
  `GATEWAY_PASSWORD_LOGIN_ENABLED=false` the admin account is seeded without a
  password, and the first OIDC sign-in with `GATEWAY_ADMIN_EMAIL` links to it.
  A password set anyway is logged as unused at startup. While password login
  is on it is still required, and the server now says so at startup instead
  of failing on a missing setting. The Helm chart follows: with
  `switchCore.oidc.passwordLoginEnabled: false` (and Mattermost off),
  `secrets.gatewayAdminPassword` may be left empty, and the Secret key becomes
  optional.
- **Switch Trust notices about a person's own message reach only that
  person.** When someone's message is blocked, redacted, flagged or not fully
  checked, the notice used to be posted in the channel, where everyone could
  see what they had tried to say. Now it goes to the sender alone: an
  ephemeral message on Slack and Mattermost, and a direct message from the bot
  on Discord and Telegram. A direct message only works for someone who
  accepts one: on Discord, unless they turned off messages from server
  members; on Telegram, only once they have started a chat with the bot, which
  most members of a group never have, so there most notices are still posted
  in the group. Microsoft Teams has no way for a bot to do either unprompted,
  so there the notice is still posted in the channel, as it is for a post by
  an app or by Telegram's anonymous group admins. switch-core logs a warning
  each time a notice goes to the channel for want of a private route. Notices
  about an agent's message are still posted for the room.
- **The Rooms page uses the dashboard's shared table.** It counts the rooms,
  searches their name, description, group, owner and bridge, and filters from
  the column headers: by group (with its sub-groups, or "No group"), owner,
  bridge (or "Not bridged") and connected user. Active and archived rooms are
  two tabs with their counts, newest first. Archive and Delete are in each
  row's menu, offered only where the server allows them. Deleting from the
  list keeps a bridged room's channel and says so; delete the room from its
  own page to remove the channel too. With `gateway_v2` on, a member sees the
  rooms they own, are in or have an agent in, as Overview counts them, and so
  does the rooms graph; an admin sees every room, and today's layout is
  unchanged.
- **Room actions in the dashboard ask first, and say why when refused.**
  Archiving a room, deleting a room, deleting a role and deleting a room
  document confirm in a dialog that stays open with the server's reason when
  the action fails. Deleting a role, which takes its instructions with it,
  used to happen at one click, and a failed delete or bulk archive gave no
  reason. Unarchiving still acts at once.
- **The Resources page uses the dashboard's shared table, as the design has
  it.** References, Documents, Packages and Reference types each count their
  rows and search the name, description and owner. Owner (and on References,
  Type) is a dropdown above the table and a filter in its column header, as
  is Access; lists open newest first. The name links to the resource's page.
  Reference types puts Edit, Transfer ownership and Delete in each row's menu,
  offered as the server allows each type, and Delete confirms first.
- **The Reference types list includes every type you can read.** It showed a
  member the built-ins and their own types only, though another person's
  public type is offered when creating a reference; a type anyone may change
  can now be edited from it. `GET /gateway/references/reference-types/owned`
  returns every stored type the caller may read, each with `can_edit` and
  `can_manage`, where it returned only those they manage.
- **Removing something from a resource asks first.** Unlinking a reference,
  document or package from a room and taking something out of a package
  confirm in a dialog, which keeps the server's reason if it is refused.
  Deleting a resource names, before you confirm, the packages it is taken out
  of as well as the rooms.
- **An agent's addressing policy offers someone other than its owner only
  ways to narrow it.** An admin sees why the rest is held, and can remove
  rules or restrict the agent to its owner; making it Open, adding rules and
  editing them stay with the owner.
- **Accepting an invitation to a workspace you're already in.** An
  invitation above your role there raises you to it and is spent; one at or
  below it changes nothing, spends nothing, and the answer says so
  (`already_member`). `GET /gateway/invitations/mine` lists an invitation
  addressed to you that would raise your role.
- **The organization's audit log records member changes from its pages, and
  people joining it.** Manage admins, changing someone's role in a workspace
  and removing them from one, from the organization's pages, and someone new
  joining it through an invitation or an e-mail domain, are each recorded
  there, naming the workspace and the role.
- **Someone an admin removed can't rejoin straight away through their e-mail
  domain.** A workspace open to their domain isn't offered to them, and
  joining is refused, until they're invited again or an organization admin
  adds them. Someone who left on their own can still use the domain.
- **The organization's Audit log names every kind of event it records**,
  with a Details column for the workspace and the role change.
- **An admin's reference, document and package lists hold everyone's.**
  They left out other people's private items, which the detail routes gave
  an admin in full; now the lists hold them, whole, as the detail routes do.
- **`can_read` says whether what is in an item came with it.** A room's and
  a package's lists said `false` for items whose contents they returned. It
  is now true wherever the contents come and false only where they are
  withheld, and an item's own page opens for whoever a room or package
  showed it to, so a link from one never ends on a refusal.
- **The ecosystem graph shows a member only their own agents.**
  `GET /gateway/ecosystem/graph` returned every agent in the workspace to
  everyone; whoever administers the workspace still gets them all.
- **A member's counts are of what they may see.** `GET /gateway/tenants/counts`
  counts only a member's own agents in a workspace they do not administer,
  and `GET /gateway/organizations/current/workspaces` counts only their own
  agents and the rooms they may read, so private rooms they are not in are no
  longer counted to them. Admins' counts are unchanged.
- **Private now reads "Only you and admins can see or change it. Anyone who
  can read a room it's attached to, or a package of yours it's in, can see it
  there."** on references, documents and packages, as the documentation
  describes it.
- **A package's members and a room's packages open when the server says
  so**, which now includes what the room or package shares; someone else's
  private item in a package stays locked.
- **An item's packages are named to an admin**, whose package list holds
  them all.
- **The ecosystem graph is narrowed by the server**, so the page no longer
  loads the agent list to narrow it for a member.
- **Another person's agent's page says its options are its owner's and
  admins' to see**, rather than showing the option defaults as if they were
  its options, and no longer shows an empty OAuth client line.
- **Budgets say they are soft limits.** The Usage & budget page and the budget
  dialog say that an agent that reaches a budget takes no new work until it
  resets, but that work it already started finishes and can go past it.
- **Workspace settings say plainly when no retention policy is set.** The Data
  retention section reads "No retention policy is set, so Switch keeps every
  message and the files attached to it."
- **The guardrails pages say which files Switch Trust cannot read.** Beside the
  policy, the workspace and organization guardrails pages say that images,
  audio, video, archives and Office files other than Word documents are
  delivered unchecked.
- **Usage & budget is off in the dashboard until it is offered.** It is out of
  Workspace settings, and `/usage` opens Settings.

#### Removed
- **Breaking for HTTP clients: the operator's account and workspace-list
  routes are removed.** `GET /gateway/users`, `POST /gateway/users`,
  `DELETE /gateway/users/{user_id}`,
  `POST /gateway/users/{user_id}/sessions/revoke` and
  `GET /gateway/operator/workspaces` now answer `404`. Run the commands that
  replace them where switch-core runs: `switch-accounts list`, `create`,
  `delete` and `sign-out`, and `switch-orgs list`. `switch-accounts create`,
  which replaces `POST /gateway/users`, puts the account in no workspace,
  where the route put it in the caller's: invite it to one, or give it an
  address at a domain a workspace is open to, or a script moved onto it
  makes accounts that can't reach anything. People still delete their own
  account (`DELETE /gateway/auth/me`) and sign out of every device
  (`POST /gateway/auth/sessions/revoke`) as before.

#### Fixed
- **On a deployment with one organization, an agent's service access names
  one person to set up a connector app.** For a service waiting on its app,
  it said "Whoever runs Switch can set it up. An admin of your organization
  sets it up in Organization settings › Connector apps." It now says only
  the second.
- **Organization settings › Connector apps is headed Connector apps**, not
  Connectors, the page above it in the menu.
- **Your account's Delete account card keeps its description readable on a
  narrow window.** It was squeezed to a word a line beside the button; the
  button now drops below it, as a page header's do. A page header's buttons
  also keep their own height beside a tall title.
- **A platform operator following a link to a workspace they aren't in is
  told what to do instead.** The dashboard doesn't take them into it, and
  now adds that `switch-promote-org-admin`, where Switch runs, makes someone
  an admin of an organization they aren't in.
- **An organization's admins hear when deleting one of them fails
  partway.** The person's organization admin role goes before anything
  else, and a retry finds no role left to tell anyone about, so the admins
  and the person were never told. They are now e-mailed when the deletion
  fails, saying it didn't finish but had already ended that admin access.
- **The e-mail about a change to who administers an organization links its
  audit log only for those who can open it**: not for the person demoted,
  removed or deleted.
- **A server command's refusal comes after what it printed before it.**
  Run without a terminal, `switch-accounts delete --execute` could print
  "Refused" above the plan it refused.
- **Add a device no longer shows commands that can't work.** On a Switch
  that Switch Console runs, or whose public address (`GATEWAY_PUBLIC_URL`)
  is a loopback one such as `http://localhost:8000` or the unspecified
  `0.0.0.0` or `::`, no other device can reach it, so the dashboard's Add a
  device dialog now says why and what to do instead of printing install and
  enroll commands that would fail. The address is read as the operating
  system reads it, so shorthand such as `http://127.1` or `http://0`, a
  trailing dot, and an IPv4 address written as IPv6
  (`[::ffff:127.0.0.1]`) count too, and the bridges' warning about a
  loopback `GATEWAY_PUBLIC_URL` catches them as well.
  `POST /gateway/management/enrollment-codes` also returns `remote_devices`,
  `{supported, reason}`, saying whether another device could enroll and, if
  not, why. The code is still issued. Against a server from before it, the
  dialog shows the commands as it always did.
- **A private Discord chat Discord refuses says why.** "Continue in a
  private Discord channel" failed with a bare 500 when the Switch bot's role
  lacked Manage Channels, the same refusal rooms already explain. It now fails
  with Discord's reason and what to change, and Switch Console shows that
  message instead of "Switch did not answer". When Discord makes the channel
  but won't let the person into it (the bot lacks Manage Roles, or the person
  isn't in the server), the channel is removed again and the reason given.
- **A room Discord refuses to make a channel for says why.** When Discord
  turned down the new channel, for example because the Switch bot's role
  lacks Manage Channels, creating the room failed with a bare 500 and
  switch-buddy could only say the server had an internal error. It now fails
  with Discord's reason and what to change (the permission to turn on, a bot
  missing from the server, the server's 500-channel limit), so buddy and the
  Console can pass it on. A room name with no letters or digits Discord
  accepts is refused before Discord is asked.
- **A stopped agent's unfinished turn is ended.** The sweep that ends
  abandoned turns now treats a session whose connection closed as gone, so a
  turn left open when its agent stopped is ended after the quiet window.
- **Connectors in the web dashboard: turn on and set up from the
  connector's page.** A workspace admin turns a connector on from its page,
  in place of a link to the workspace settings. When its app is not set up,
  whoever sets up the deployment's connector apps gets a "Set up" button that
  opens that app's setup. The
  list shows "Needs setup" for such a connector.
- **A sign-out that fails in the dashboard says so.** Signing out, or out of
  every device, from the account menu or the screens before a workspace said
  nothing when Switch didn't answer, and a failed sign-out of this browser
  looked signed out until the next reload signed it back in. The dashboard
  now stays signed in and shows what went wrong.
- **Creating an API key no longer says it won't be shown again.** Its owner
  can copy it again from the API keys page, as they always could.
- **Deleting an API key that can't be deleted says why,** instead of closing
  as if it had worked.
- **The operator's Users and All workspaces pages say why they could not
  load**, rather than showing an empty list.
- **Messaging apps says when a change is refused or the list fails to load.**
  Turning agent greetings or channel creation on or off said nothing when
  Switch refused it, and a list that failed to load showed "No messaging apps
  yet". Both now show what happened.
- **The retention window picker sits beside "Delete messages older than"
  again** in Workspace settings, rather than stretching across the page.
- **The WorkOS directory mirror reads WorkOS's events again.** It asked for
  them from a time written with a `+00:00` offset, which WorkOS refuses as
  not ISO 8601, so every 30-second pass failed and changes made in WorkOS
  reached Switch only through the daily check, a restart or a new link. It
  now sends the time as WorkOS reads it (UTC, ending in `Z`).
- **A members service at an address Switch won't connect to is reported, not
  a server error.** With `ORGANIZATION_DIRECTORY=workos`, an Org Admin's role
  change or removal whose members-service URL resolves to a private address
  (one not allowed by `OUTBOUND_ALLOWED_PRIVATE_HOSTS`) answered 500. It now
  says the members service could not be reached, and why: its host does not
  resolve, or its address is refused, logged at `error`. A WorkOS API address
  refused the same way is reported the same way.
- **A GitLab disconnect or reconnect no longer says agents keep their
  access.** Revoking the sign-in at GitLab also ends the access tokens agents
  hold, so neither warns any more that they may keep working until they
  expire. The warning stays when the revocation fails, when a grant is
  removed, and for other pass-through services. A catalog entry sets this
  with `revocation_ends_tokens`.
- **Deleting an agent from the dashboard says why when it is refused**,
  rather than only that it could not.
- **A workspace's connector list credits an organization's default to the
  organization.** It named nobody as having set a connector the organization
  turned on or off for its workspaces without locking it.
- **A workspace admin can no longer clear the workspace's own setting for a
  connector its organization has locked**, as they already couldn't switch
  it. The workspace's choice is kept for when the organization unlocks it.
  A switch or clear made while an organization admin changes that connector
  now waits for the change, so it never acts on a lock that is changing.
- **Agents can maintain the documents a room template creates.** A
  template's `docs:` made documents no agent had written, and only the agent
  that wrote a document could update or delete it, so every agent got 403.
  A document a room template makes can now be updated or deleted by an
  agent in the room whose owner can edit the room, as for the room's roles,
  so an agent brought in by someone else cannot rewrite the instructions
  every agent reads. One an agent wrote is still that agent's alone, even
  after that agent is deleted. Template documents made before this release
  stay locked; run the template again to get ones agents can maintain.
- **The grant routes say when a grant was made for another account.** Each
  grant from `GET /gateway/agents/{agent_id}/service-grants`, and each agent
  from `GET /gateway/service-connections/{service}/agents`, has
  `account_changed`. It is true when the grant's account is not the account
  connected now, so the grant gives no access until it is made again.
- **An agent stops using a token its grant no longer allows.** An agent host
  keeps a token while the grant's revision stays the same. Two changes left
  the revision the same, so the host kept the old token for up to an hour:
  turning a grant off and on again, which started the new grant at revision
  1, and reconnecting a service to another account, which kept the grants'
  revisions. Each grant revision now comes from one database sequence, so it
  never repeats, and reconnecting to another account moves the revision of
  each grant on that connection. Agent hosts already installed drop the old
  token at their next grant check, with no update. The migration adds the
  `service_grant_revision` sequence.
- **A sign-in that returns through Switch's public address shows why the
  vendor cannot be used.** When the vendor's setup stops a sign-in before the
  browser leaves, for example a vendor with no token introspection, the page
  said "Sign-in was interrupted. Start it again from Switch Console." Trying
  again could not help. The page now gives the reason, and Switch Console
  shows the same reason. A vendor's unsupported client authentication method
  is now logged and not shown.
- **The refusal for an account linked to another person names the Switch
  workspace.** It said "in this workspace", which a person can read as the
  vendor's workspace, such as a Notion workspace. It now says "in this Switch
  workspace" for a sign-in, a GitHub sign-in and a key.
- **A GitHub sign-in refused because its account is linked to another person
  is revoked at GitHub.** Switch revokes only the second person's new token,
  so the first person's connection keeps working.
- **A sign-in refused because its account is linked to another person is
  revoked at the vendor.** Before, the vendor kept the second person's new
  sign-in live. The refusal stays a 409 with the code
  `account_linked_elsewhere`. If Switch cannot revoke or check the sign-in,
  the message says so. It does not tell the person to remove Switch at the
  vendor, because that would end the first person's connection. At a vendor
  that ends all of an account's sign-ins on one revocation, such as Google,
  Switch does not revoke a sign-in it refuses. Such a revocation could end a
  connection that Switch keeps for the account, also in another Switch
  workspace. The message says that Switch did not revoke the sign-in, unless
  the sign-in is in the grant of the connection that Switch keeps.
- **A sign-in whose account Switch cannot read is revoked at the vendor.**
  Before, the vendor kept the new sign-in live, and nobody held it. If
  Switch cannot revoke it, the message tells the person where to remove it,
  unless the person keeps a connection to the service, which removing it
  would end too. If Switch cannot check the sign-in at all, the message says
  so. At a vendor that ends all of an account's sign-ins on one
  revocation, such as Google, Switch does not revoke the sign-in, and the
  message says so.
- **Google: a sign-in refused because the service is off in the workspace
  stays live.** Before, Switch revoked it unless the person's own connection
  held it. At Google, that revocation could also end the same account's
  connection in another Switch workspace. The message now says that Switch
  did not revoke the sign-in.
- **A vendor outage while Switch completes a new sign-in is a 503.** This
  covers the code exchange and the step where Switch reads the account.
  Before, the vendor's 5xx or 429 answer gave a 400, so the person could
  not tell that a new sign-in can succeed. The flow still reads failed,
  with the same message.
- **Removing someone from a workspace, or leaving it, says who receives what
  they owned.** Their rooms, packages, references, reference types, library
  documents and templates pass to another admin, and until now nothing said
  so. The dashboard now asks before removing anyone, naming the admin who will
  receive what they own, and afterwards reports how many of each passed and to
  whom, along with any sign-in Switch could not revoke at a vendor, which it
  used to discard. `DELETE /gateway/tenants/{tenant_id}/members/{user_id}`
  returns `handed_over_to` (the recipient, or null when there is no other
  admin) and `handed_over` (counts per kind), and the new
  `GET /gateway/tenants/{tenant_id}/members/{user_id}/removal` names the
  recipient beforehand.
- **The server declares gateway API revision 2.** switch-core 0.31.0 changed
  the API Switch Console uses (an agent's definition gained `auto_mode`, and a
  service sign-in lost its `confirm` route) but kept declaring revision 1. It
  now declares `speaks: 2, accepts: 2`, so a Switch Console can tell it apart
  from a server too old for it.
- **A new switch-core pod takes traffic as soon as it can serve, so a rolling
  update leaves the other pods carrying everything for less time.** With
  more than one replica, a starting pod read not ready until the health
  check after its listeners connected, ten seconds later, and the chart's
  readiness probe looked every ten seconds, so pods became ready 11 to 19
  seconds after they could serve. A not-ready answer is now checked again
  after a second, and the chart probes readiness every two seconds. A pod is
  still taken out of service only after a minute of failures.
- **Kubernetes no longer restarts a switch-core pod that is still booting or
  only busy.** The chart's liveness probe began 30 seconds after a pod started
  and gave up after three answers slower than a second, so a pod whose boot
  waited for others starting at the same time, or whose event loop was busy
  taking over another pod's agents during a roll, was restarted and handed its
  work over again. A startup probe now gives a booting pod up to five minutes,
  and liveness waits five seconds for an answer.
- **A messaging app bridge is no longer handed to a switch-core pod that is
  still booting.** The other pods counted a starting pod as soon as it
  started, and handed it its share of the bridges and consumers while it
  could not run any of them yet, so a bridge could sit with no connection to
  its platform until that pod's boot was done. A starting pod now takes work
  once it can hear the other pods, and they hand its share over then. A pod
  starting alone takes everything at once, as before.
- **A machine no longer reads offline while a release moves it to another
  switch-core pod.** Each pod a rolling update stopped took its machines
  offline until their controllers reattached to another pod, one to three
  seconds later: Switch Console showed them offline, and a message to one of
  their agents got the "device is offline" reply. A machine whose pod shut
  down now reads online for up to 15 seconds while it reattaches, as long as
  one whose pod died, and messages to its agents wait for it. One that does
  not come back in time reads offline from when its pod stopped, and its
  owner's Console is told, as it now is when a machine's pod dies; before,
  Console showed such a machine online until it next refreshed on its own.
- **Messages typed in a Slack, Discord or Mattermost channel while its bridge
  moves between switch-core pods no longer go missing or come a minute
  late.** Discord and Mattermost do not send again what was said while the
  bridge had no connection, so a message typed between one pod letting go of
  the bridge and the next taking it up never reached the room, and Slack sent
  it again a minute later. The pod taking a bridge over now reads its channels
  back from shortly before the last one let go, at most ten minutes back, and
  hands on what was said there. On Discord and Mattermost, posts by bots and
  integrations in that gap are still not read back. On Slack, the read-back
  stops after ten seconds or at Slack's rate limit, and reads replies only in
  threads whose root is among the posts it reads; what it leaves still comes
  a minute late.
- **A messaging app bridge that cannot start stops being retried at every
  hand-over, and a retired one stops reading as crashed.** A bridge refused
  before it runs (its host no longer resolves, say) is logged once as an error
  with the reason and is not tried again in that process until it is edited
  or restarted; before, every switch-core process tried it again at each
  hand-over and logged a stack trace. A bridge whose task died and whose row
  was then removed or deactivated no longer keeps the bridges health check
  red until the pods restart.
  A bridge that crashes on the network or on Switch's own database (its pool
  briefly out of connections, say) is tried again after a wait instead of
  staying down until the next deploy.
- **Renaming a channel on a messaging app renames its room.** Slack,
  Mattermost, Microsoft Teams and Telegram now pass a channel's new name to
  Switch, as Discord already did, using what each platform already sends, so
  no app needs reinstalling or new permissions. A room created in Switch
  follows its channel's renames too, taking the name as the platform shows it,
  until someone renames the room in Switch; that name is kept, and the room's
  settings offer the channel's current one. On Telegram, a title changed while
  Switch was stopped is picked up with the next message.
- **Managed agents no longer flip to "Connecting" every few seconds.** A
  controller from a released Switch Console calls its socket dead after 10
  seconds without a frame, and since the server pings every 10 seconds it
  dropped a healthy socket whenever a ping came a moment late. A controller's
  socket is now pinged every 5 seconds. With two switch-core pods, a
  controller reattaching through the other pod was also refused and had to
  open a new connection, because the pod holding the socket noticed it had
  closed only at its next ping. It now lets the socket go as it closes, and
  the other pod takes the connection up, waiting up to 2 seconds for the
  first pod to record the socket going if the controller comes back sooner.
- **Junie in the provider table**, so a managed agent can run on JetBrains'
  Junie CLI; its sign-in command is `junie`.
- **The dashboard's Rooms page and Room groups say when they cannot load.**
  They showed an empty page, or "No groups yet", when the rooms or groups
  failed to load. The rooms graph, which said only "Failed to fetch data",
  now gives the server's reason.
- **The dashboard's New room says why Create is disabled.** Create stayed
  greyed out with no explanation, most often because a room with no bridge
  needs an agent. It now names what is missing, and Agents is marked required
  while no bridge is chosen.
- **A second URL can be typed into a reference.** The dashboard's URL box
  dropped a new line as soon as it was typed, so only a pasted list could hold
  more than one. Creating a reference now also waits for a URL, which the
  server requires, rather than failing after Create.
- **The dashboard's resource pages say when they cannot load.** A list that
  failed showed "Failed to fetch data" over an empty table that said there
  were none, a resource page said "not found" whatever went wrong, and a
  package's contents read as empty. Each now says what failed, with Retry.
- **Smaller fixes on the dashboard's resource pages.** Name, description and
  a document's content can no longer be saved empty. Attaching to several
  rooms, or adding several items to a package, shows the ones that went in
  when others are refused. A package you can't open is counted rather than
  shown by its id. A document that belongs to one room no longer offers
  "Attach to room", which was refused. A transfer no longer reloads the
  browser, and says when there is no one to give the resource to. A failed
  page's Back goes to its own tab. A few errors that read "[object Object]"
  give the reason, and each list loads once when opened, not twice.
- **Dashboard tables no longer scroll sideways by a sliver.** A table whose
  last column has a header menu could be scrolled 23px to the side at any
  width, because the menu button the table hides until the header is hovered
  stuck out past it.
- **A page or section title's buttons cope with a narrow window.** Add
  budget, Create API key and the other buttons beside a dashboard heading
  could wrap onto the title, get clipped, or run past the edge of the page as
  the window narrowed, instead of moving to their own line. Where there are
  several, such as Rooms' four with rooms selected, they now wrap among
  themselves within the page's width, each staying whole. The usage period
  picker, the resources tabs and the sign-out buttons on Your account had
  the same problem; all now give way cleanly.
- **Bulk archive and delete say which rooms they left alone, and why.**
  `POST /rooms/bulk-archive` and `/rooms/bulk-delete` still act on every room
  the caller may change and answer 200, and now add `refused`, each
  `{room_id, reason}` with the reason the route for that one room would give
  ("Room not found" for one that is gone). Before, a room the caller could
  not touch was only left out of the count.
- **Making a workspace or an organization keeps the name rules renaming
  does.** A name is trimmed and must be 1 to 255 characters on one line with
  something visible, for an organization, its first workspace and a
  workspace added to it. A 200 KB or multi-line name was stored, and a long
  random one failed with a server error.
- **Archiving or unarchiving several rooms names each room that was left
  alone, and why**, instead of a count of rooms "you can't change or no
  longer exist".
- **A demoted or removed admin can no longer rejoin as admin with an
  invitation they made earlier.** Demoting an admin, removing anyone, ending
  an org admin's access to a workspace they were in only through the
  organization, and deleting an account revoke the invitations that person
  made there, shareable links included. Accepting an invitation is refused
  while its maker no longer administers the workspace, which covers
  invitations made before this release.
- **Clearing a workspace's message retention takes the caller's own admin
  membership**, as setting it does. An organization admin acting through the
  organization, and the platform operator, could clear a policy they weren't
  allowed to set.
- **The last org admin's row says they can't step down or leave.**
  `GET /gateway/organizations/current/members` answered `can_change_role` and
  `can_remove` true for the organization's only org admin, and confirming
  either ended in a 409. Both are false for them now, with the reason in
  `change_role_blocked_reason` and `remove_blocked_reason`.
- **Two admins leaving a workspace at the same moment no longer deadlock.**
  One stays, as before, and the other is told it can't remove the last admin
  instead of getting a server error.
- **The only org admin is told to make someone else an org admin first.**
  Organization › Users offered them "Step down to Member" and "Leave
  organization", which failed, and the help for leaving a workspace pointed
  back to stepping down. Those actions are greyed with the reason now.
- **A dashboard tab showing one workspace can no longer write into
  another.** The session's workspace is shared by every tab, so a tab left on
  one workspace after another tab switched could create an API key, an
  invitation or a room in the new workspace while still showing the old.
  The dashboard now names the workspace it shows on every write, and
  switch-core refuses a write that names another workspace than the
  session's with "This tab is showing another workspace. Reload to
  continue." Switch Console and other clients that name none are unaffected.
- **The links `!room-url`, `!documents` and `!references` post open in the
  room's workspace.** They now carry `?workspace=`, so someone in several
  workspaces no longer lands in whichever one their browser used last, where
  the room or resource is not found.
- **A section that couldn't load says so instead of looking empty.** The
  room page's packages, references, documents, linked rooms, group and
  participants, the New room form's bridges, groups and agents, an agent's
  options and addressing policy, the Add agent, Add messaging app and budget
  dialogs, the attach pickers, the graphs, People, invite links and the org
  audit log now show the server's reason when their load fails, and never an
  empty state beside it. An agent's options no longer claim Switch has
  forgotten its type when the list of types simply failed to load, and the
  "Public rooms on private channels" warning no longer vanishes when its
  count can't be read.
- **The dashboard follows the session when the server says it changed.** A
  session that ended (signed out elsewhere, expired, or every device signed
  out) now goes to sign-in, and back to the same page afterwards, instead of
  leaving every section saying "Session ended". When the server refuses
  something, the session is read again, so a demoted admin stops being
  offered what they may no longer do.
- **Errors say what went wrong.** A room, agent or resource page that can't
  load now gives the server's reason rather than "Failed to fetch data", and
  adds "This may be in another workspace — switch workspace or check the
  link." when the server can't find it or won't show it. Registering an
  agent, creating or revealing an API key, adding a messaging app and
  unlinking a room no longer show "[object Object]" for an invalid request.
- **A server that doesn't answer is reported.** Requests give up after 30
  seconds (two minutes for creating a room from YAML) with "The server
  didn't answer", where a spinner used to turn for good.
- **A long room or agent name wraps** instead of pushing the page header's
  actions off screen.
- **Ecosystem's "Show owners" is offered only when the server sends owners**
  (the `ecosystem.show_owners` flag).
- **A connector page's Back survives the vendor's sign-in,** leading to the
  agent or settings page that opened it rather than the catalogue.
- **The review of Public rooms on private channels is a Settings page,** at
  `/settings/general/private-channel-rooms`, and its Back leads to General
  rather than out of the dashboard. `/workspace/private-channel-rooms`
  redirects to it.

#### Security
- **A controller's access token works only with the credential it was
  exchanged for.** Tokens now name their credential, and one whose
  controller no longer has it (rotated away, or replaced when another
  controller took the device over) is refused as expired, so only the
  holder of the current credential can exchange a new one. A token issued
  before this release keeps working until it expires, within the hour.
- **Cookie-signed changes must come from Switch's own origins.** Every POST,
  PUT, PATCH and DELETE that carries the sign-in cookie, sign-in itself and the
  change socket are checked against `GATEWAY_PUBLIC_URL`, `FRONTEND_BASE_URL`
  and the sign-in host, or are refused with a 403. Set `GATEWAY_PUBLIC_URL`
  (or `FRONTEND_BASE_URL`, when the web UI is served from another origin)
  before upgrading.
- **Uploaded files are served with headers that stop a browser running
  them**, and Switch web's pages can't be framed by other sites.
- **A failed start exits with code 3**, so a supervisor sees the failure.
- **The OpenCode server-side connector is gone, and with it its blanket
  approval.** It answered every permission request an OpenCode agent made with
  `always`, so whatever the agent asked to do was allowed. Agents now connect
  in through Switch Console or the agent bridge, where their own permission
  settings apply.
- **Only the people in a direct or group conversation decide who is in it.**
  The room routes and the agent tools added agents and people to one from
  outside it, though its platform fixes its members; a DM the bridge adopted
  is writable by every member, so anyone could put their own agent in someone
  else's DM and have it receive their messages. The room routes now refuse
  adding or removing with a 409, as do `invite_agent_to_room`,
  `add_users_to_room` and `remove_agent_from_room`, and a template whose new
  agent joins one is refused before anything is made. Rooms carry
  `can_change_members`, false for one, and Switch Console no longer offers
  it. The people in the conversation still invite and remove agents with
  `!invite-agent` and `!remove-agent`, and a Switch Console chat still
  changes its own through its chat routes.
- **Adding to a package takes being able to read what is added.** Only the
  package owner's reading was checked, and a package lists what it holds to
  everyone who may read it, so someone who could edit a publicly writable
  package could add a private reference or document by id and then read it.
- **A refused agent transfer names the services it uses to its owner only.**
  An admin who tried to transfer someone's agent was told which of the owner's
  connections it was granted, which the owner's service access otherwise
  shows nobody.
- **Sign out of all devices.** Signing out used to clear only that browser's
  cookie, so a copied cookie or a browser left signed in elsewhere stayed
  valid until it expired. The account menu now has **Sign out of all
  devices**, which ends every session the account holds
  (`POST /auth/sessions/revoke`), and the server administrator can do the
  same for anyone (`POST /users/{id}/sessions/revoke`, recorded in the server
  audit log). Changing a password, including a reset made directly in the
  database, and losing the server-admin role also end every session; the
  device that changed its own password stays signed in. Sessions from before
  this release stay valid.
- **Dashboard sessions end 14 days after sign-in.** A session could be
  refreshed forever, so a browser that stayed active never had to sign in
  again. Refreshing or switching workspace now keeps the original sign-in
  time, and 14 days after it the session ends and the person signs in again,
  however active they are. A session still ends after 24 hours without a
  refresh. Sessions from before this release count from when their cookie
  was issued.
- **Registration keys expire.** A registration key made under API keys
  worked until someone deleted it. A new key now expires after 90 days by
  default; when creating it you can choose 1 year instead, or **Never**,
  which warns that the key keeps working if it leaks. `POST /api-keys`
  takes `expires_in_days` (1 to 365, or `"never"`; 90 when left out), the
  key list shows each key's expiry or **No expiry**, and an expired key is
  refused with 401 by the agent API, the MCP server and agent registration.
  Its owner can still reveal it under API keys, to see which key it was.
  Keys made before this release, agents' own keys and the deployment's
  bootstrap key do not expire.
- **Messages with files attached are checked by Switch Trust.** A message with
  a file used to skip the check entirely, typed text included, both from a
  person on a chat platform and from an agent sending files. Now the text is
  checked as any message is, and so is the text inside each file: plain text,
  JSON, YAML, CSV, Markdown, source code and anything else that reads as
  text whatever type or name it is sent with, Word documents (.docx) and
  PDFs. All of it is checked before anything
  reaches the room. If the text or any file is blocked, nothing from the
  message is delivered and the sender is told why. A file whose text Switch
  Trust would redact blocks the message too, since a file cannot be redacted
  safely. Files with no text to read, such as images, archives and other
  binaries, are delivered without a check or a note, since Switch never reads
  their kind. Scanned or encrypted PDFs and files that cannot be opened are
  delivered with a note on the message saying Switch Trust did not check
  them. Only the first
  20,000 characters of a file are checked (and at most 200 pages of a PDF):
  anything past that reaches agents unchecked, and the message carries a note
  saying the rest was not checked. switch-core now depends on `pypdf` to read
  PDFs.
- **Logs no longer carry email addresses.** Signing up, creating a user,
  creating or deleting an API key, seeding the admin account and finding two
  accounts with the same address each logged the person's email. They now log
  the user id. A test fails if a log call passes an email again.
- **Counts and replies no longer name private rooms either.** Beyond the
  room listings below, a reference, document or package's attached-rooms count
  took in every room it was attached to, an agent's detail named every room
  it is in, and removing an item from a package named every room that lost
  it. Each now names, and counts, only rooms the viewer may read; workspace
  admins still see every room. Whoever may manage a resource is still told
  how many rooms they cannot open it is in, without their names, and deleting
  it warns about those rooms too.
- **A refused request is no longer repeated back.** When the gateway or the
  agent API refused a request as invalid, the 422 repeated what was sent: a
  password too short to accept, or the whole body, password included, when
  another field was missing. Registering or editing a Slack, Discord or Teams
  connection with a config that did not fit quoted part of its bot token or
  secret, and on an edit that could be the stored token, which nothing else
  returns. Anything that records error responses (APM, proxies, browser HAR
  captures) could end up holding passwords and tokens. Each error now says
  only where and what is wrong (`type`, `loc` and `msg`), and the agent API no
  longer writes the request body to its log. A script that read `input` or
  `ctx` from a 422 will find them gone. A validation rule that raised its own
  error on the agent API now answers 422 rather than 500.
- **Agents are no longer handed a key that never expires.** Datadog connects
  with an API key and an application key that do not expire and that only
  Datadog can revoke, and an agent granted Datadog was handed both. Switch now
  refuses: Datadog can no longer be connected or granted, and an agent with an
  existing Datadog grant is told why when it asks. A Datadog connection made
  before can still be disconnected; revoke the keys in Datadog if they were
  ever granted to an agent.
- **Service connections start off in a new workspace.** A workspace created
  from now on has every service connection switched off until a workspace
  admin switches each on under Connectors. Workspaces that already had members
  keep every service on by default, as before, along with every switch an
  admin already set.
- **A Google Workspace token is never handed out with more than an hour
  left,** and one Google issues for longer is refused.
- **Withdrawing access says what it could not take back.** Removing a grant,
  disconnecting, or switching a service off for the workspace cannot revoke an
  Atlassian or Google Workspace token already given to an agent, since that
  token is the owner's own. The change now marks those tokens withdrawn and
  its warning names the service and the time until which they may keep
  working: up to an hour for Google Workspace, and up to eight hours for
  Atlassian, whose tokens cannot be asked for shorter. Disconnecting or
  reconnecting Google Workspace is an exception, as GitLab is: Switch revokes
  the sign-in at Google, which ends every token on it, so once that succeeds
  the warning leaves Google Workspace out. A catalog entry says so with
  `revocation_ends_tokens`. Reconnecting the same Google account through the
  same client does not revoke the old sign-in, so the warning names Google
  Workspace then.
- **A template's room params name only rooms its runner can see.** A room
  param checked its value against every room on the server, and `$first` or
  a list of candidates could settle on someone else's private room. That told
  the runner the room existed and could write its name into their new room.
  Now a room the runner cannot read reads as missing.

- **Registering an agent under a parent requires owning the parent.** The
  agent API's `register-known` and `register-known-bulk` accepted any agent as
  `parent_agent_id`, copying its name and settings to the new child. They now
  refuse a parent the registering user does not own, as the dashboard's own
  subagent registration already did.
- **Private rooms stay out of room listings for people who cannot read them.**
  The room link graph, the rooms a document, package or reference is attached
  to, and an agent's `list_all_rooms` now show only rooms the caller may read
  (an agent also sees the rooms it is in). Linking a room to another now
  needs read access to the target, whose name the link shows, including
  links an agent's `create_room` makes. A room's links, outbound and inbound,
  leave out rooms the caller cannot read, for people and agents alike. An
  agent can list a room's participants only from inside the room.
- **Only a workspace admin manages room groups.** Groups are shared by the
  whole workspace and have no owner, so any member could rename, move or
  delete one. Creating, changing and deleting a group, from the dashboard,
  the API or an agent's `create_room_group`, now needs a workspace admin (for
  an agent, its owner). Group room counts, and the rooms
  `get_room_group_detail` lists, now leave out private rooms the caller
  cannot read.
- **Only a workspace admin puts a room in a room group.** A room's group can
  decide who may address an agent, since an addressing policy can admit
  everyone in a group's rooms, so any member who filed a room they could
  write into a group could address that group's agents. Putting a room in a
  group, whether when creating it, from the room's page, from the groups
  page or through an agent's `create_room`, now needs a workspace admin (for
  an agent, its owner). Running a template that makes a room group now
  needs a workspace admin too, and an agent cannot run one, since it runs
  templates without its owner's admin reach. Taking a room out of its group
  still only needs write access to the room.
- **The registration service account can't be made an admin.** Agents added
  with the shared registration token are owned by it and act with its role, so
  making it a workspace admin handed every one of them the workspace, and
  making it an organization admin handed them every workspace in the
  organization. `PATCH /gateway/tenants/{id}/members/{user_id}` and
  `PATCH /gateway/organizations/current/members/{user_id}` now refuse it with
  409, and so does accepting an admin invitation as it; the workspace members
  list says why and the organization's never offers
  it, and an organization whose members come from a WorkOS directory keeps it a
  member however the directory lists it, recording the conflict in its audit
  log.
- **A room made from a template asks the same invite rule as any other.**
  `POST /rooms/from-yaml`, `/rooms/from-template`,
  `/rooms/from-template-document` and the agent tools `create_room_from_yaml`
  and `run_template` put any agent a document named into the new room, so a member could bring
  in somebody else's agent that takes no requests from them, which
  `POST /rooms` and adding agents refuse. They now refuse it with the same
  403 sentence, before anything is made: no room, no group, and no agents a
  template run would have created. An agent provisioning is judged as for
  its `create_room`: as its owner, or as itself where the target trusts it by
  name.
- **Only an agent's owner lets more people address it.** A workspace or
  organization admin could clear any member's agent's addressing policy,
  opening it to everyone, then bring it into their own rooms and give it
  work, acting with the service access its owner granted it.
  `PUT /agents/{id}/addressing-policy` now refuses anyone but the owner a
  policy that lets in someone the current one doesn't: a person, an agent
  (the owner's own included) or the platform, in any room it did not already
  admit them in. An admin may still narrow it, to stop an agent misbehaving,
  and that change is recorded in the workspace audit log as
  `agent.addressing_changed`, with the policy before and after. An agent
  that acts for no person, added with the registration token or left with
  no owner, an admin may open as well, since it lends nobody's service
  access. An agent's detail carries `can_widen_addressing`, which says which
  applies.
- **Only a parent agent's owner registers subagents under it.**
  `POST /agents/register-known-bulk` let a workspace admin register
  subagents under a member's agent, which then sat under it in its working
  directory with keys of the admin's.
- **Names refuse characters that change how they read without showing.**
  Bidirectional controls (U+202A-U+202E, U+2066-U+2069) and zero-width or
  invisible characters (U+200B, U+200E, U+200F, U+2060, U+FEFF) are refused
  with a 422 naming the character when a room, room group, reference,
  document, package, workspace or organization is created or renamed, and in
  a person's name at sign-up, in their profile and when an operator creates
  their account. The zero-width joiners (U+200C, U+200D) are kept, as emoji
  and Persian and Indic names need them. A room "fe-rtl" followed by
  a right-to-left override showed "exe.perls" for "slrep.exe". Agent display
  names refuse them as they refuse other unsafe text (400), and so do room
  and group names in templates and an agent's `create_room`, `update_room`
  and `create_room_group`. Text in any script is kept.
- **A package no longer re-shares someone else's private item.** A package
  handed out everything in it, so a reference or document someone else made
  private after it went in still reached every reader of the package, and
  making the package public shared it with the whole workspace. A package
  now shares only what its own owner put in it of theirs: anything else in
  it that its owner keeps private comes with its `value`, `instructions` and
  content null and `can_read: false` in `GET /gateway/packages/{id}/references`
  and `/documents`. For agents it comes marked `"withheld": true`, and
  `load_internal_documents` refuses it. Its owner and the workspace's admins
  still read it through the package.
- **How an agent is set up on its owner's machine is its owner's and admins'
  to see.** `GET /gateway/agents`, `GET /gateway/agents/{id}` and the agent
  tools `list_agents` and `get_agent_detail` gave everyone each agent's
  `known_agent_options`, which hold the directory its sessions run in, and
  its `oauth_client_id`. To whoever neither owns nor administers the agent
  they are now null, and so is a session's `controller_id`; an agent's
  detail also leaves out sessions in rooms the viewer may not read. Every
  agent is still listed to everyone, with its name, description, type, owner
  and status.
- **Password sign-in locks out after repeated failures.** Ten failed password
  sign-ins with one email address within 15 minutes lock that address out for
  15 minutes; after the first three failures each further one makes the next
  attempt wait (1, 2, 4 seconds and so on). A locked-out sign-in is answered
  429 with `Retry-After` and a message saying when to try again, without its
  password being checked, and a successful sign-in clears the count. An email
  address with no account locks out exactly as one with an account does, so
  the lock says nothing about which addresses are registered. One client
  address may fail 50 times in the window before it is locked out too, as many
  people can share one. The numbers are `GATEWAY_LOGIN_MAX_FAILURES`,
  `GATEWAY_LOGIN_MAX_FAILURES_PER_ADDRESS`,
  `GATEWAY_LOGIN_FAILURE_WINDOW_MINUTES` and `GATEWAY_LOGIN_LOCK_MINUTES`. The
  counts are kept in Postgres (a new `auth_attempts` table, holding digests
  rather than emails or addresses; the same migration adds
  `revoked_sessions`), so they hold across replicas. Whoever runs Switch can
  lift an account's lock at once with `switch-accounts unlock EMAIL`,
  recorded in the server's audit log. Since failures from anywhere count,
  anyone who knows a person's email can pause that person's password sign-in
  for `GATEWAY_LOGIN_LOCK_MINUTES` by failing `GATEWAY_LOGIN_MAX_FAILURES`
  times with it, and keep it paused by repeating that. This is the price of
  stopping guessing spread across many addresses, and it is deliberate: the
  lock never ends a session already signed in, never stops that session
  refreshing, and never refuses single sign-on. To make such a lock cheaper to
  sit out and costlier to keep up, raise `GATEWAY_LOGIN_MAX_FAILURES` or
  shorten `GATEWAY_LOGIN_LOCK_MINUTES`; that also allows more guesses at a
  password. A lock-out's 429 now says that password sign-in for this email
  address (or from this network) is paused, when to try again, that single
  sign-on still works where the server offers it, and, for an email, that an
  administrator can lift the pause sooner. It reads the same for an email with
  an account as for one without.
- **Sign-in lock-outs are counted.** `switch.auth.sign_in_lockouts` counts
  each password sign-in lock-out by `limit` (`email` or `client_address`),
  never the email or the address, once the attempt that reached the limit has
  failed. The main dashboard has a panel for it. Email lock-outs that keep
  arriving with no `client_address` lock-outs beside them look like someone
  keeping one person out on purpose.
- **Behind a proxy, the per-address limits need the proxy trusted.** The
  client address is the one uvicorn resolves: its peer, or the address a
  proxy listed in `FORWARDED_ALLOW_IPS` forwarded for in `X-Forwarded-For`.
  A private, loopback or link-local address is taken to be a proxy's and is
  not counted, with a warning in the log saying so, since it stands for every
  client behind it; only the per-account lock and the deployment-wide sign-up
  cap then apply. The gateway's bundled nginx sends `X-Real-IP`, which
  uvicorn does not read, so set `FORWARDED_ALLOW_IPS` and have your proxy send
  `X-Forwarded-For` to count each client's address.
- **A sign-in takes as long for an email with no account as for one with an
  account.** Password sign-in now always checks one password hash, against a
  stand-in where there is no account or the account has no password, so its
  timing no longer says whether an email is registered.
- **One client can no longer use up everyone's sign-ups.** Self sign-up is
  limited per client address too, to 5 accounts an hour
  (`GATEWAY_SIGNUP_MAX_PER_HOUR_PER_ADDRESS`), in front of the
  deployment-wide `GATEWAY_SIGNUP_MAX_PER_HOUR`, which stays as a backstop. A
  client over its limit is answered 429 with `Retry-After`, reported as
  `signup_refused` with reason `rate_limited`.
- **Signing out ends that session everywhere its cookie was copied.**
  Signing out only cleared the browser's cookie, so a copy of it stayed
  valid for up to a day. Each session now has an id that every refresh of it
  keeps, and signing out (`POST /gateway/auth/logout`) refuses every copy of
  that session from then on, while the person's other sessions stay signed
  in. "Sign out of all devices" still ends them all. A session signed in
  before this release can't be signed out of on its own until it is next
  refreshed, which gives it an id; until then signing out clears the cookie
  as before.

#### Added
- **The dashboard's new layout.** Home, Templates and Connectors on the
  rail; Workspace and Organization settings as areas of their own, each with
  a menu of only the pages you may open, reopening the page you last used;
  and the operator's pages under Platform. Today's pages move into it, and
  their old URLs lead there.
- **The new layout's Home counts the workspace's agents, users and
  rooms.** Each card opens its list, and View graph opens the ecosystem
  graph, which leaves the new rail. A workspace's admins see its totals; a
  member sees the agents they own and the rooms they take part in, marked
  "Yours", and every user. A count that cannot be read shows a dash and why.
- **The new layout's Agents list.** The workspace's agents with their type,
  availability, status, parent, owner and, where agent management is on, the
  device each runs on, newest first. Filter by type, parent (including top
  level), owner, status and device, or search. Rename, transfer and delete
  from a row's menu, which offers only what you may do and says why a
  transfer is blocked; deleting an agent says that its sub-agents become
  top-level. A workspace's admins see every agent; a member sees the agents
  they own, and an empty list says whether the workspace has no agents or
  none of them are yours. `GET /gateway/agents` now reports each agent's
  `status` (`online`, `offline`, or `not_tracked` for an agent that only
  polls) and its `device` with whose device it is, which is named to the
  device's owner and to workspace admins.
- **An agent's page says when you can see the agent but not change it.**
- **The new layout's Platform area is a place of its own.** Its pages span
  every workspace, so, as in Organization settings, the rail gives way to
  the area's menu and the top bar leads back to the workspace. Each of its
  pages refuses anyone but the operator by itself, not only through the
  area.
- **The operator can sign someone out of all their devices.** The Users
  page offers "Sign out of all devices" on every account but your own, for
  a lost device or an account that looks taken over: every session it holds
  ends, Switch Console's included, and the audit log records it. Delete
  account moves into the same row menu.
- **The operator's Users and All workspaces lists can be searched and
  filtered**, by name and email, or by name, slug and organization, with a
  Role or Organization dropdown and a count, in alphabetical order.
- **The new layout's Workspace › Connectors chooses which connectors the
  workspace may use.** Each connector says whether it is enabled here and
  what decided that: the organization's lock ("Set by" the organization, with
  no switch for anyone), the organization's default, the workspace's own
  choice, or the workspace's default. Workspace and organization admins
  switch what is not locked, and a workspace that set its own can go back to
  the default, the organization's where it set one; turning off a connector
  people or agents use asks first. Members see the same page read-only. Each card says whether it
  signs in through the organization's app or Switch's, or what stops anyone
  using it. The workspace's connector list (`GET /workspace/services`) is now
  readable by every member, with the counts of who a switch reaches left to
  admins, and says which setting decides each connector, the organization's
  default, whether the caller may change it, and why it can't be used.
- **The gateway says what the caller may do with every object it shows**, so
  no page works a permission out for itself. Alongside the room, template and
  agent flags already there:
  - references, reference types, documents and packages carry `can_edit` and
    `can_manage`, documents and rooms `can_transfer`, and rooms
    `can_change_members`;
  - agents carry `can_edit_options`, `can_rename`, `can_transfer` with
    `transfer_blocked_reason`, and, on their detail, `can_change_manage_agents`
    and `can_grant_services`; an agent's sub-agents carry them too;
  - workspace and organization members carry `can_change_role` and
    `can_remove`, workspace members `can_receive_transfer`, and organization
    members `can_grant_org_admin`;
  - `GET /tenants/current` carries `can_delete` and
    `can_manage_data_protection` (setting messages to be deleted, listing
    and erasing people: its admins by their own membership), and
    `GET /organizations/current` `administers` and `can_manage_members`;
  - API keys carry `can_reveal` and `can_delete`, machines `can_edit` and
    `can_remove`, managed agents `can_edit` and `can_delete`;
  - messaging apps carry `can_manage` and `can_delete`, installs
    `can_disconnect`, claims on a chat account `can_unlink`, connections
    `can_revoke`, and the operator's list of accounts `can_delete`.
  Each is decided by the same rule its route enforces, and a test holds every
  flag to its route for each kind of caller. A flag says whether the caller
  may, not whether there is anything left to do: an ended install or a revoked
  machine says that by its own status.
- **Link a chat account by tapping a number.** When someone links a chat
  account in Switch Console, Switch's bot sends that account a direct message
  with three numbers and a **Not me** button. Tapping the number Switch shows
  confirms the link, the same proof as posting the code. A wrong number or
  **Not me** cancels the request, and **Not me** on a request to confirm a link
  made before links needed confirming removes that link too. Slack, Mattermost, Discord and Telegram send
  the message. On Telegram, only a bot an organisation runs itself sends it,
  and only to someone who has started a chat with that bot. On Mattermost with
  several replicas, only the replica holding the bridge can send it. Teams,
  and any message that can't be sent, fall back to the code, which still works
  everywhere. An account gets at most three such messages an hour.
  The claim and new-code routes send the message when asked with
  `wants_prompt`, and say on `LinkCode.prompt` whether it went out and, if not,
  why. When it went out, `LinkCode.prompt.link` opens it: Slack's
  `app_redirect` to the app's conversation, the message itself on Discord, the
  bot's chat on Telegram, and the post's permalink on Mattermost when the
  bridge has a `public_url`. A new code retires the previous message's buttons. Slack needs the
  app's Messages tab, which the manifest now turns on, read only: an existing
  app keeps using the code until its manifest is re-applied.
- **The server's administrator can delete someone's account.** The Users page
  has a Delete action (`DELETE /users/{id}`) that removes the account in every
  workspace, with the same refusals as deleting your own. Administrator
  accounts and your own account are refused, and every attempt is recorded in
  the server audit log with its outcome.
- **Transfer ownership.** The owner, or a workspace admin, can hand an agent,
  room, package, reference, reference type, library document or template to
  another member of the workspace (`POST /ownership/transfer`, and a Transfer
  ownership action on the detail pages). Each transfer is audited. An agent
  that uses its owner's service connections, is managed on its owner's
  machine, can manage agents, has sub-agents or signs in with its own OAuth
  client is refused; any other agent gets a new API key that only the new
  owner can see, so it has to be reconnected. Chats and room documents are not
  transferable.
- **Workspaces keep messages for a chosen time.** A workspace admin sets a
  message-retention window on the Workspace page; once an hour, messages older
  than it are deleted with their attachments, and stored files no message
  carries any more are swept. Lapsed invitations, settled approval requests
  and expired install links are deleted 30 days after they end.
- **A workspace admin can erase a person.** The People list on the Workspace
  page erases everything a person sent in the workspace, in every room: their
  messages, the files only those carried, the copies kept for agents, and
  their name on approval answers. It works for people on a chat platform,
  people from a chat app that has since been disconnected, and members who
  wrote from Switch Console. A chat-platform person's identity goes too; a
  Switch Console member keeps their account and can go on writing. The admin
  confirms by typing the person's name, and the request and its outcome are
  recorded in the audit log.
- **A deleted account's messages read "Former member".** Deleting an account
  keeps the messages it sent, so conversations stay whole, but takes the
  person's name off them, off the copies kept for agents and commands, and
  out of the names of the Switch Console chats they were in. Invitations
  addressed to their email are deleted in every workspace, whether or not
  they were still open. Erasing the messages themselves is the workspace
  admin's erase action above.
- **A deleted workspace's audit history goes after two years.** It is kept
  while the workspace exists and for two years after it is deleted, then
  deleted by the hourly retention pass. The server's own record of the
  deletion stays. Deleting audit rows needs the schema owner's connection
  (`DB_OWNER_USER` and `DB_OWNER_PASSWORD`); without it, switch-core logs an
  error at startup saying the history will not be purged.
- **Workspace admins can delete an empty workspace.** Workspace settings has a
  Delete workspace action that asks for the workspace's name
  (`DELETE /tenants/{id}`). It is refused, with what is left by kind and count,
  until the workspace has no rooms (archived ones included), agents, packages,
  references, reference types, documents, templates, room groups, messaging or
  service connections, machines, connectors, skills or other members. Its audit
  history is kept, and the deletion is recorded in the server audit log. The
  server's default workspace can't be deleted. Deleting your account now also
  deletes a workspace you leave empty.
- **Pi is a provider.** Agent definitions, the gateway's provider list and
  advanced configuration accept `pi`, whose owner is told to sign it in by
  running `pi`.
- **The gateway says what the caller may change in a room.** Rooms, in the
  list (`GET /rooms`) and in a room's detail, carry `can_write`,
  `can_manage` and `can_unlink`. Each room a reference, document or package
  is attached to carries `can_unlink`, and a room's documents, listed or
  fetched one at a time, carry `can_remove`. A reference, document or
  package carries `hidden_rooms_count`: for whoever may manage it, how many
  of the rooms it is in they may not read. All are decided by the same
  rules the routes enforce, so a client offers a change only where the
  server would allow it.
- **OAuth catalog entries can opt into MCP identity and unscoped consent.**
  An entry can name a read-only MCP tool that identifies the account. The
  tool takes no arguments and must name one account. Otherwise sign-in fails
  with a fixed reason. Core reads only the input schema's `type` and
  `required`, and refuses a tool that is not `type: object` or names a
  required property.
  It does not check the result against the tool's output schema. If the MCP
  server refuses with a 4xx other than 401 or 429, the message gives the
  status. The identity call reaches only what the outbound policy allows
  (`OUTBOUND_ALLOWED_PRIVATE_HOSTS`). `account_id` can list 2 to 8 paths,
  joined into one id, so two accounts of one person have two different ids. An
  entry whose vendor has no OAuth scopes can leave out `scope`. Its sign-ins
  are always read and write, and it has no access profiles. For a discovered
  server, Core now sends the `resource` that the server advertises. Core
  accepts it only if it is the server's URL, or a parent path on the same
  origin, with no query or fragment.
- **Kiro CLI is a provider.** Definitions, the gateway's provider list and
  known-agent registration accept `kiro`, and an offline Kiro agent tells its
  owner to run `kiro-cli login`. A chat now names the provider of any agent
  registered through a provider's known-agent spec, read from the provider
  table rather than a list of its own.
- **An agent controller can send its agents' operations on its socket.**
  Every operation a controller's agents call was an HTTP request of its own,
  parsed, routed and authenticated with the controller's token, though the
  controller already holds an authenticated WebSocket to the server. The
  socket now takes them as `call` frames and answers each with a
  `call.result` frame carrying the status and body the HTTP route
  (`POST /agents/{id}/ops/{operation}`) would have answered with. A call is
  authorized as that request is: the controller checked against its row, and
  the agent's binding to it. The socket's first frame offers calls
  (`calls.max_in_flight`, 64); a call over that is answered 429
  `capacity_exceeded` without running, so the controller sends it over HTTP.
- **Organizations can follow WorkOS (experimental, off by default).** With
  `ORGANIZATION_DIRECTORY=workos`, an organization an operator links to a
  WorkOS organization (`switch-link-workos`) takes its members, and who is
  its Org Admin, from there: at sign-in, from WorkOS's events every 30
  seconds, and in a full check once a day. A change from WorkOS is applied
  even when it breaks a rule Switch keeps (the last Org Admin, agents left
  without an owner who can act for them), and the Organization page tells
  its admins what is left to fix. With a members service configured
  (`MEMBERS_SERVICE_URL`, `WORKOS_CLIENT_ID`, `WORKOS_REDIRECT_URL`), an Org
  Admin's role changes and removals on the Organization page are made in
  WorkOS too, with the admin's own WorkOS token, which the dashboard gets by
  sending them through the organization's sign-in when needed. Without one,
  making someone Org Admin is done in WorkOS, and taking it away in Switch
  lasts only while WorkOS agrees. Adding someone new is done in WorkOS either
  way. Setup and limits: `docs/old/workos-directory.md`.
- **A reconnect storm is paced instead of taking the pool.** When a pod goes
  away, every agent and controller it held opens a connection on the pods
  left within seconds. On staging (two pods, 1,000 agents, one pod deleted)
  those opens took the whole database pool: requests and the process lease
  timed out with them, and the surviving pod dropped agents of its own. Each
  process now opens at most `AGENT_OPEN_LIMIT` (8) agent and controller
  connections at once. An open that finds no slot within 2 s, which keeps it
  well inside the timeout of the proxy in front, is refused before
  authentication with 503 and `retry_after_s`, its place in the line at the
  pace opens are taking in that process, so the storm comes back as a queue
  spread over what the process can take. A caller that comes back early keeps
  its time. `switch.agent.opens_deferred` counts the refusals, by route.
- **The Helm chart can put switch-core on chosen nodes.**
  `switchCore.nodeSelector` and `switchCore.tolerations` go onto the
  switch-core pods as written, so they can run on a node group of their own,
  such as one kept for load tests. Both are empty by default, which places the
  pods as before.
- **Organizations set up their own connector apps and switch services for
  their workspaces, behind `organization_connector_apps`, off by default.**
  With the flag on (and `service_connections`), the dashboard's Organization
  page gains two sections for organization admins:
  - **Connectors.** An organization saves its own GitHub App, Google client
    or Airtable integration, checked with the vendor as the operator's are.
    Every workspace in the organization then signs in, is issued and is
    refreshed through it rather than the server's. An organization's app
    that stops working makes the service unavailable in its workspaces,
    with the reason, and never falls back to the server's. A workspace's
    service listing says whose app it goes through (`app_source`).
  - **Services.** An organization switches each service on or off for its
    workspaces. Unlocked, its setting applies where a workspace admin hasn't
    set the service themselves; locked, it applies everywhere and workspace
    admins can't change it. Wherever a change leaves a service off, the
    tokens issued for it there are revoked; any a change could not reach,
    the periodic token upkeep revokes within five minutes. A workspace admin can drop their
    own switch (`DELETE /gateway/workspace/services/{service}`) to take the
    organization's setting.

  Every change is recorded in the organization's audit log. The platform
  operator has no say in an organization's apps or services unless they are
  one of its admins. With the flag off, nothing changes: the routes aren't
  mounted and no workspace consults its organization. The migration adds
  two empty tables either way.
- **Google Workspace without Google's yearly security assessment.** A server
  can set `SERVICE_ACCESS_PROFILES='{"google-workspace": "drive-file"}'` so
  sign-ins ask for neither `drive` nor `drive.readonly`. Google counts those
  two as restricted: an External app needs its strictest review before anyone
  outside the organization can grant them, with a security assessment renewed
  every year. With `drive-file`, agents still read and change any Doc, Sheet
  or Slides deck the person can open, by its link, and Calendar as before; in
  Drive they reach only the files and folders they create, so they cannot
  search the person's Drive or read their PDFs and other uploads. Agents are
  given a skill that says so. The setting covers every Google sign-in on the
  server, an organization's own Google client included, so an organization
  with its own Internal client also loses Drive search. Changing the setting
  makes everyone connected before the change reconnect: until they do, their
  connection shows as needing reconnection and their agents get no Google
  Workspace token. With Helm, set `switchCore.serviceAccessProfiles` (and
  `switchCore.disabledServices` for `DISABLED_SERVICES`). Without the setting
  nothing changes.
- **Rooms have schedules.** A schedule posts a message in a room, addressed to
  some of its agents, once or on a cron rule read in a timezone, on behalf of
  whoever last set what it says. It fires whether or not anyone has Switch
  Console open, and each run is posted once however many server processes are
  running; a run missed while the server was down is sent once, late, saying
  when it was for. A schedule whose agents have all left the room is paused
  and the room told. Managed under `/rooms/{room_id}/schedules`, with read
  access to see them and the right to manage the room (its owner or a
  workspace admin) to change them, asked again at each run. Deleting an
  account deletes the schedules it wrote. See `docs/room-schedules.md` (#771).
- **Agents can schedule messages too.** `list_room_schedules`,
  `create_room_schedule`, `update_room_schedule`, `pause_room_schedule` and
  `delete_room_schedule`. One an agent sets up is posted as that agent; the
  agent has to be in the room and its owner allowed to manage it, and it
  changes only the schedules it set up. If it leaves the room they are paused
  and the room told (#771).
- **The `[CONN]` log lines say when a client fell back to the event stream.**
  `/events` takes optional `fallback` and `fallback_close_code` parameters,
  and the `[CONN] opened` and `[CONN] reattached` lines end with
  `fallback=<reason>:<close code>` only when they are present, so a new agent
  runtime whose WebSocket never opened is told apart from a client built
  before the socket. Unknown reasons log as `other` and anything but a short
  numeric close code is dropped.
- **Templates carry packages.** A room in a template takes `packages:`, a list
  of packages that already exist, by `id` or by `name`, attached when the room
  is created. The person running the template must be able to attach each one
  by hand; a package that is missing, ambiguous or not theirs stops the run
  before the room exists. A template never creates or changes a package.
  Capturing a room (`GET /rooms/{id}/yaml`) now lists its packages by `id`,
  so a room built again from its capture gets them back (#910).
- **An agent can read its own addressing policy.** `get_agent_detail` now
  returns `addressing`: the kind of policy (`owner_only`,
  `owner_and_owner_agents`, `anyone` or `custom`) and, when an agent looks
  itself up, its rules with the people, agents and rooms they name. So an
  agent can tell someone who may answer its questions and approvals instead
  of guessing. Another agent sees only the kind.
- **Console hears when your managed agents or machines change.** A signed-in
  user's Console opens one WebSocket per workspace (`/gateway/changes/ws`), and
  switch-core tells it when one of their managed agents or machines changed, so
  Console reads it again instead of polling. A notice names a kind and an id
  and carries nothing else. Notices travel between replicas on the signal bus,
  so a change made through one pod reaches a Console connected to another
  (#717).
- **The Airtable connection.** A person connects Airtable from Switch Console,
  choosing at Airtable's consent screen which bases and workspaces to share,
  and a granted agent reads and updates records and comments in them, as that
  person, through Airtable's MCP server. Each server's operator registers and
  publishes an Airtable OAuth integration and saves it under Connector apps,
  or names it in `AIRTABLE_CLIENT_CONFIG_PATH` (Helm:
  `switchCore.airtableClientSecret`); see `docs/old/airtable-setup.md`.
  Without it, Airtable is listed as not set up. Like Google Workspace, it
  needs `GATEWAY_PUBLIC_URL`: Airtable sends people back to the server's own
  callback. On a server without one, both are listed as unavailable
  (`needs_public_url`), saying why, rather than failing when someone
  connects.
  Airtable offers no read-only sign-in, so every connection can write;
  changing tables and fields is not asked for, and Airtable refuses it.
  Airtable cannot revoke a sign-in, and an integration reaches the bases of
  every grant a person gave it, so a sign-in Switch stops using still works
  and widens their next connection. Disconnecting or reconnecting says so and
  where in Airtable to remove it, as any OAuth service without revocation now
  does rather than reporting a failed revoke.
- **Connector apps set up Airtable.** An app's entry in `GET /connector-apps`
  gains `redirect_uris` (every address to register), `needs_public_url` and
  `scopes`. The dashboard's Connectors page walks Airtable's Builder Hub, with
  its redirect URL to copy and the scopes to tick, and saves only once the
  operator confirms the integration's support details are set: no check can
  see whether it is published, so a passing one says so. Saving an app
  answers with its checks too, so the page can show them. A passing Google
  Workspace check now says it can't see the redirect URI either: Google
  compares it only when someone signs in.
- **The dashboard says when a GitHub App can only read.** On Connectors
  (Platform → Connectors in the new layout), a GitHub App without write
  permissions reads "Agents can read only", naming what it lacks. On an
  agent's Service access, a write grant on such an App shows why it gets
  nothing, and granting GitHub offers Read and push disabled with the reason.
- **A server chooses where each connector's sign-ins come back, and
  Atlassian's can come back to the server.** `SERVICE_SIGN_IN_REDIRECT` maps
  a service to `loopback` (Switch Console, on the person's computer) or `core`
  (the server's own callback,
  `<GATEWAY_PUBLIC_URL>/gateway/service-connections/<service>/flows/callback`),
  as JSON such as `{"atlassian":"core"}`. A service it does not name comes
  back as before. A service, or a way back, that the catalog does not list
  stops the server. `core` without `GATEWAY_PUBLIC_URL` is a warning at
  startup: the service signs in through Switch Console where its entry lists
  loopback; otherwise it cannot be connected until `GATEWAY_PUBLIC_URL` is set.
  Atlassian now offers both, through Switch Console unless the server names
  `core`; before naming it, each Atlassian site's admin must allow-list the
  callback. Switch registers its own callback with a vendor only where
  sign-ins use it, so a server that names `core` for Atlassian, or stops
  naming it, registers a new client there, and everyone reconnects Atlassian
  once. A server that does not name Atlassian registers what it did before.
  Starting a sign-in also answers `callback_url`: the server's callback when
  the browser comes back through it, null otherwise. With Helm, set
  `switchCore.serviceSignInRedirect`, and restart all replicas together to
  change it.
- **Datadog connects again, by signing in at your Datadog site.** People pick
  their Datadog site (US1, US3, US5, EU1, AP1, AP2 or UK1) and sign in to
  Datadog, where its consent page's Full access connects for reading and
  writing and Limited access for reading. Switch registers its own client at
  each site people use, so nothing is set up on the server. Agents granted
  Datadog get the owner's access token, which lives an hour and is renewed by
  Switch, and call the MCP server at the connection's site. Sign-ins come back
  to Switch Console; a server may name `core` for datadog in
  `SERVICE_SIGN_IN_REDIRECT` once an admin of each Datadog organization has
  allow-listed the server's callback under MCP OAuth Redirect URLs in
  Organization Settings. Datadog cannot revoke a sign-in for Switch, so
  disconnecting says to remove it in Datadog under Personal Settings,
  Authorized Apps. The account is the Datadog user signed in to, named by
  their email. A Datadog connection made with keys reads as needing to be
  connected again and is never used; disconnecting it forgets the keys, which
  only Datadog can revoke. `GET /gateway/service-connections` answers
  `sign_in_choices`, what a sign-in asks people to pick first, and a
  connection made in a way its service no longer offers reads
  `needs_reauthorization`.
- **An OAuth connector can take a pasted token or keys in place of its
  sign-in.** A catalog entry may list `auth.paste`: a token, or keys, each
  with the fields a person pastes and the MCP headers they go in.
  `PUT /gateway/service-connections/{service}/paste` connects with one, at
  the site picked for the sign-in. Switch checks the credential with an MCP
  `initialize` at the service's MCP server before storing it, names the
  connection by the account where the credential may read it, and connects
  at the write level: an agent granted it reaches what the credential
  allows. Switch neither asks for nor stores when the credential ends; it
  checks it again at every token request, and a credential the vendor
  refuses marks the connection as needing a new one (`token_refused`). A
  pasted credential is handed to the session host with no `expires_at`, to
  use for an hour at a time. The services list says what each service takes
  pasted (`paste`), what a pasted connection reaches (`access_note`), and why
  a connection must be reconnected (`reconnect_code`, `reconnect_reason`).
- **`ALLOW_NON_EXPIRING_KEYS`** (off by default) lets a connector offer a
  pasted credential that never expires, such as API and application keys,
  and hand it to agents. Such a key can only be revoked at the vendor. Off,
  it is not offered, and a connection made with one while the setting was on
  must be reconnected another way. Connectors that connect with a key alone
  stay refused either way. With Helm, set `switchCore.allowNonExpiringKeys`.
- **Datadog takes a pasted personal access token, or API and application
  keys, in place of its sign-in.** Either is pasted at the site picked for
  the sign-in and checked at Datadog's MCP server there. A token goes to it
  as a bearer and ends on the date set when it was made; give it `mcp_read`,
  `mcp_write` for writes, and `user_access_read` to have the connection
  named by its Datadog user rather than by the token's public part
  (`ddpat_…`). Keys go in `DD_API_KEY` and `DD_APPLICATION_KEY`, never
  expire, and are offered only with `ALLOW_NON_EXPIRING_KEYS` on. An agent
  granted Datadog on such a connection reaches what the token or keys
  allow, and the Datadog skill says so.
- **A Datadog connection made with keys before Datadog asked for a site is
  connected again, not filled in.** Its site sits only inside the keys
  Switch keeps, so nothing reads it from there: the connection reads
  `needs_reauthorization` with the `reconnect_code` `choices_missing` and
  says "Datadog was connected before it asked for a site. Connect it again.",
  whether or not the server allows keys that never expire. Its grants are
  kept and left out of sessions, and a token request or a new grant is
  refused with the same sentence. The same holds for any connection made
  before its service asked for a choice it now needs.

#### Changed
- **The dashboard, and what Switch tells people, use Switch's own words.** A
  computer that runs agents is a device, not a machine; an outside service is
  a connector, and a chat app a messaging app, not a connection; a person is a
  user, with "member" kept for the role; and nothing calls Switch a server.
  Dashboard labels are in sentence case. **Register Agent** is now **Add
  agent**, **Register messaging app** is **Add messaging app**, and the API
  keys page lists **Keys for adding agents** and **Agent keys**. The same
  words reach the errors, refusals and status the server sends to the
  dashboard, Switch Console and chat, and messages that sent people to
  "Settings, Connections" in Switch Console now point to **Connectors**, where
  that page is. Text written for agents still names their tools, such as
  `list_machines`, and Switch Console's own cloud-machine messages are
  unchanged for now. A dashboard test fails on the old words, naming what to
  write instead.
- **Admins step down and leave from their own row.** The workspace and
  organization members pages offer changing your own role and leaving, while
  another admin remains; the last one is refused, as before. Leaving the
  workspace your session is on moves the session to your other workspace, or
  to none, as deleting a workspace does, rather than leaving it on one you
  left.
- **A room's own document is changed in its room.** `PATCH` and
  `DELETE /documents/{id}` refuse one with a 409, and its library flags say no.
- **Revoking an invitation that has already ended is refused** with a 409,
  rather than rewriting when, and by whom, it ended.
- **An addressing rule that can never let anyone in is refused when it is
  saved**, with a 422 naming the rule and why: one that names no rooms or no
  room groups, or lets in no people, no agents, not the owner and not the
  platform. Next to other rules it changed nothing while looking as if it did,
  and a policy of only such rules shut the agent off, its owner included.
  Policies already saved are left as they are.
- **Removing a member hands what they own to an admin.** Their rooms,
  packages, references, reference types, library documents and templates in
  that workspace stayed theirs, though they could no longer reach them, and
  were only cleared when their account was deleted. They now pass to the
  admin removing them, or, when the removal comes from the organization's
  directory or from an operator who is not a member, to the workspace's
  longest-standing other admin. The same happens in a workspace an
  organization admin reached only through that role, when they lose it. Each
  is audited as an ownership transfer. Chats, a room's own documents and a
  template whose name the admin already uses, in any workspace, stay as they
  were, and a member who owns agents still can't be removed
  until those are transferred or deleted.
- **`link-account` and `unlink-account` work from anywhere, without a room.**
  The bridge that hears them answers them itself. They used to create a room
  for whatever conversation they were typed in, which on Slack meant a stray
  room, holding every agent when typed in a direct message, and an answer that
  couldn't be posted. On Slack the answer now goes only to the person who ran
  the command, in any conversation, and the slash command no longer posts a
  "Running" message showing the code to the channel. Console's Slack
  instructions now lead with `/link-account CODE`. When the apps of several
  Switch servers share a channel, only the server the code was issued on
  answers a code typed there: one with no link waiting for the account, or no
  link to drop, says nothing instead of contradicting it. A slash command or a
  direct message to the app is still always answered.
- **The owner-only refusal speaks to both readers.** Someone whose chat account
  isn't linked, addressing an agent that takes instructions only from its
  owner, is told that the owner can let them in, as well as how to link the
  account if they are the owner. When the owner already has a linked account
  on that platform, the sender is almost certainly someone else, and the reply
  leaves out linking entirely.
- **One role runs a workspace: owner merges into admin.** Every workspace
  `owner` becomes an `admin`, and every admin now manages every member, other
  admins included, as well as everything an owner could. A workspace always
  keeps at least one admin: demoting or removing the last one is refused
  (409), and so is deleting the account of the last admin of a workspace
  others are in. Two admins demoting each other at once can't both succeed. A
  client that still asks for `owner`, in an invitation or a role change, gets
  `admin`. The organization issue `workspace_without_owner` is now
  `workspace_without_admin`. The migration is not expand-only: until every
  replica runs this release, an older one creating a workspace writes `owner`,
  which the new check refuses, and an older one sees former owners as plain
  admins with no last-admin rule. Roll every replica together.
- **Only the owner or a workspace admin can change a reference's, reference
  type's, package's or library document's visibility.** This tightens
  permissions: before, anyone with write access could, so on a publicly
  writable resource any member could make it private and lock everyone else
  out of it and the rooms that use it.
  Editing its other fields still needs only write access, as it does for rooms.
- **Unlinking a resource from a room is for those taking part in it.** It
  took write access to the room, which on a publicly writable room, the
  default, is everyone's. It is now for the room's owner, people in it (in
  Switch Console or through a claimed platform account), owners of agents in
  it, and workspace admins, whether or not they may write to it. The
  dashboard shows it as an "Unlink" button rather than a bin, since nothing
  is deleted. Attaching still takes write access.
- **A room's own documents are deleted by their creator, the room's owner or
  an admin.** Anyone who could write to the room could delete them. A
  document an agent made counts as made by the agent's owner.
- **Usage telemetry tells people from bots.** Slack, Discord and Mattermost
  posts from an integration (an app, a bot account, a webhook that isn't
  Switch's own) were counted as people. The bridge now marks them: message
  events report such posts as `sender_kind = bot`, the period counts report
  integrations as `bot_identity_active` apart from people. An app's post on
  Discord or Mattermost also no longer answers a request card or wakes an
  agent following the conversation, as already on Slack.
- **Usage telemetry follows Switch Cloud.** Every event now carries
  `deployment_kind` (`switch_cloud`, `managed_by_console` or `self_hosted`),
  so Cloud can be charted on its own or left out. New events cover its funnel:
  `account_created` (sign-up, a first single sign-on sign-in, or an admin),
  `signup_refused` with the reason, `workspace_created`, and a cloud machine
  being requested, becoming ready (with how long a new one took to first
  become ready, however many attempts that took), failing (with the reason),
  its owner starting (`cloud_machine_started`) or stopping it
  (`cloud_machine_stopped`), Switch waking it because its agent was addressed
  or placed (`cloud_machine_woken`), and Switch putting an idle one to sleep
  (`cloud_machine_idle_stopped`). Machine events are sent only once their
  change is committed.
- **Usage telemetry counts each finished day, week and month.** The daily
  snapshot's `*_7d` counts are a trailing week, so a chart adding them up
  over a week counted a room once for every day it was active. New
  `usage_day_counted`, `usage_week_counted` and `usage_month_counted` events
  are sent once per finished UTC day, ISO week and calendar month, with that
  period's distinct active rooms, people and accounts (Switch Console chat
  included), integrations and agents, and its messages and turns, dated to the
  period's middle. Summed at the matching interval each is the real figure.
  None is dated before the server was installed or telemetry was switched on:
  a period that ended before then isn't sent, and one that began before is
  dated no earlier and says `is_partial`. A server that was off sends the
  periods it missed, up to 35 days back, when it next runs.
- **Agent telemetry says connection where it meant one.**
  `agent_session_started`, `agent_session_ended` and the
  `first_session_started` milestone, which measured an agent coming online,
  not a coding-agent session, are replaced by `agent_connected`,
  `agent_disconnected` and `first_agent_connected`. `agent_disconnected` says
  `normal` for a close Switch made on purpose (the agent deleted, its key
  re-issued, moved onto an agent controller, its controller revoked) and
  `room_claimed` for a room that couldn't be served, and is dated, and its
  duration measured, to the last connection closing. The new
  `first_agent_session` milestone is the first session a host reports. A
  deployment that already passed either milestone claims it at startup
  without reporting it.
- **Workspaces belong to organizations. Upgrade by replacing every pod, and
  downgrade the database before rolling back.** Every existing workspace gets
  an organization of its own, and its owners become the organization's admins.
  An organization admin administers every workspace in it without being added
  to each. A release from before organizations doesn't know about organization
  admins: if old and new pods serve together during a rolling update, or after
  a rollback that keeps the new database, an owner removed from a workspace by
  an old pod is still the organization's admin and can come back into it. So
  for this release, replace every switch-core pod at once rather than rolling
  them, and to roll back, first downgrade the database to the revision before
  `238c68b7306e` (`alembic downgrade 238c68b7306e-1`), then start the older
  release.
- **Messages no longer queue for the database's NOTIFY lock.** Postgres
  lets one transaction that sends a `NOTIFY` commit at a time, and the
  triggers on `messages` and `agent_events` sent one from every message's
  transaction, so the whole deployment stopped near 300 messages a second
  however many pods or vCPUs it had. The router now writes without them and
  announces its rows once they have committed, through one announcer per
  process that sends everything queued since its last send in a single
  transaction (`announcer.py`). Same channels and payloads, so pods of the
  previous release and this one hear each other during a rolling update; the
  migration is expand only. A reader re-checks its rooms, and the agent
  event listener forgets the heads it was told, every 20 to 30 seconds, so an
  announcement lost with a process that died right after its commit costs a
  delay, not a message. Signals go through the same announcer.
- **The statements every message write costs run on asyncpg directly.**
  Taking the room's lock, reading its head, storing the agents' own events
  and reading the room's agent members again under the lock go straight to
  asyncpg on the transaction's connection (`db/raw.py`), as the delivery
  reads do, rather than through SQLAlchemy's execution.
- **The two reads behind every delivery run on asyncpg directly.** A
  stream reads an agent's events, and counts its unread messages, for every
  event it delivers, and under load SQLAlchemy's work around each statement
  cost more than Postgres took to run it. `db/raw.py` runs a statement
  SQLAlchemy compiled once on the session's own asyncpg connection, in its
  transaction and under its tenant, with SQLAlchemy's type conversions and
  timed into `db.query.duration` as every other statement is.
- **Pods start in seconds again with many rooms.** Every process checks at
  startup that each room has its clients, under a lock that lets one
  process at a time through, and read each room on its own to do it. With
  tens of thousands of rooms that took about 100 seconds, so processes
  starting together were restarted while they waited. Rooms are now read a
  thousand at a time.
- **Idle agents behind a controller cost the database far less.** A
  controller stream's pass, including the one after every idle interval,
  read each of its agents' events in a session of its own; it now reads all
  their heads in one query and reads only the agents with something new. And
  each process's 30-second re-check of controllers held by another process
  read every agent's rooms with a query of its own, which grew with
  processes times agents; it is now one query per controller.
- **A delivery to an agent behind a controller takes two database
  transactions instead of four.** The controller's stream read the heads of
  all its agents to find the work, again after delivering, and again before
  waiting. It now reads them once a pass, and an event that arrives after
  that read wakes the stream for the next pass.
- **A controller keeps its socket when a delivery pass cannot get a
  database connection.** When a pod was too busy to hand its streams a
  connection within the pool timeout, the controller's stream ended and its
  socket closed, and every agent on it reconnected, which needs more of
  what was short. The pass is now tried again after a short wait, doubling
  to 5 seconds, and the socket closes only if it is still failing after a
  minute.
- **Switch's own reader is woken only by commands.** The process that holds
  a workspace's admin client read every row of every room to find the
  `!command` rows it answers. A new row's announcement now names its type,
  and that reader is woken for command rows only and reads only those, from
  a partial index on them. Its warnings for tags nobody can answer are
  already posted by the process that writes the message.
- **The heads-up for tagging an agent that isn't in the room comes from the
  process that wrote the message, and costs nothing when every name tagged
  is one of the room's agents.** The admin's consumer, which reads every
  message in a workspace on one process, checked each message with an `@`:
  two database sessions and a lookup for every name tagged. Under load that
  one process fell behind the rest. The check now runs once a message has
  committed, on whichever process wrote it, and only when the message tags
  a name that is none of the room's agents (a role, a person, an agent not
  in the room). The warnings read as before.
- **The server spends less CPU on its event loop and on finding the agent
  sending a message.** It now runs on uvloop wherever uvloop is installed,
  which is every platform but Windows. Finding the actor of the agent
  sending a message no longer looks through every client's actor, and
  compiled mention patterns are kept per name. In a CPU profile under
  message load the event loop's own work was about 15% of a pod's CPU and
  the actor lookup about 3%.
- **Creating a room or an agent no longer looks through every running
  client.** Every process keeps an actor for every client, and finding a
  workspace's admin, or the actor of an agent registered in another process
  a moment before, read all of them. Each is now found from an index of the
  running clients by type and by agent. While 10,000 agents were being
  created, these lookups took about 11% of a process's CPU in a profile.
- **Each database transaction costs the server a little less.** Binding the
  workspace to a transaction built and compiled the same statement every
  time; it is now sent to the driver as it is. And timing who holds a pooled
  connection worked out the borrower's name and a short stack on every
  checkout; the name is now kept per function, and the stack is written out
  only for a hold long enough to log.
- **Usage analytics read the database far less per message in a large
  workspace.** With usage reporting on, each message looked up its room's
  platform and member counts, its sender and the agent's runtime, each kept
  for five minutes in caches of at most 10,000 entries. Quiet rooms missed
  every time, and with thousands of agents the caches evicted what they were
  about to be asked again. A room's facts are now kept for fifteen minutes,
  a sender and an agent's runtime, which do not change, for an hour, and up
  to 50,000 of each.
- **A post's first checks are kept until a signal says they changed.**
  Every post checks that its agent is in the room and that no budget
  covering it has run out, and a controller relaying it checks the
  membership again: two transactions per post. Each process now keeps those
  answers as it keeps a controller token's rows. Triggers on `room_agents`,
  `rooms` and `usage_budgets` signal every change, so an answer is kept while
  the signal connection listens and for `AGENT_AUTH_CACHE_TTL_SECONDS`
  otherwise. A refusal is never kept. `ROOM_ACCESS_CACHE_MAX_ENTRIES`
  (20,000) bounds what is kept.
- **An agent's stream reads in one database session per pass, and pooled
  connections are no longer pinged before use.** A pass that delivered a
  message opened a session for each of its reads, six pool checkouts and six
  transactions, and the pre-ping added a transaction to every checkout. The
  reads of a pass now share one session, for an agent on its own socket and
  for each agent an agent controller serves. `DB_POOL_PRE_PING` now defaults
  to `false`: after a database restart the first query on each pod fails, along
  with any query running at the time, and the pool then replaces every
  connection it held. Set it to `true` behind
  anything that drops idle connections. In a load test of 300 agents at 10
  messages a second on 2 pods, CPU per message fell by a quarter and database
  transactions per message by more than two thirds. At most half of a pod's
  pool goes to streams' passes at once, so requests still get a connection
  when the pod's CPU is saturated.
- **A cloud machine can move to another instance type and keep its disk.**
  The hosted controller now launches every new instance of a machine as the
  instance type in its `gateway.json`, at the same moment it already moves the
  machine onto the configured image, and `upgrade --gateway-config` moves a
  stopped machine onto both. Changing `instance_type` therefore resizes
  existing machines as well as new ones; a machine that only stops and starts
  keeps its instance and type. `allowed_instance_types` is no longer bound to
  the controller's state database, so it can change while machines exist, and
  `status` and `list` report `instance_type_allowed` for each machine. A
  database bound before this release is accepted and rebound on first start,
  as long as `allowed_instance_types` has not changed in the same deploy.
- **The Helm chart runs switch-core as a ServiceAccount of its own.**
  It is `<release>-switch-core` (`switchCore.serviceAccount`) where it used to be
  the namespace's `default`, which every pod that names no account shares, so
  anything trusting switch-core's identity, such as the distributed Teams app's
  federated credential, trusts switch-core alone. `create: false` with a `name`
  runs it as an account made elsewhere. A Teams app whose federated
  credential trusts `default` stops getting tokens after this upgrade: add a
  credential for `system:serviceaccount:<namespace>:<release>-switch-core`
  first, and remove the old one once the new pod is up.
- **Agents and controllers are pinged every 10 seconds instead of every 2.**
  A connection is now declared dead after 30 seconds without a beat, up from
  6, so a client that goes away holds its room slot and shows online for up to
  30 seconds. The interval is advertised on every open, so clients follow it
  without an update. The agent auth cache now gives each entry a random 80 to
  120% of `AGENT_AUTH_CACHE_TTL_SECONDS`, so entries filled together after a
  restart do not all expire together, and that setting must stay below 25
  seconds (the 30 second heartbeat TTL, less the jitter) or startup refuses it.
- **Following the conversation is described the same way everywhere, and the
  chart can turn it on.** The feature added in 0.31.0 is off unless
  `follow_the_conversation` is among the enabled feature flags
  (`FEATURE_FLAGS_ENABLED`, or `switchCore.featureFlags.enabled` in the Helm
  chart). The Switch skill and the agent runtime's instructions no longer tell
  agents that a message without their name can never reach them: a person's
  follow-up can, while other agents' chatter still does not. The chart lists
  the flag and, while it is on, sets `FOLLOW_THE_CONVERSATION_WINDOW_SECONDS`
  from `switchCore.followTheConversation.windowSeconds` (default 300).
- **Agents name room groups by path.** `create_room` and `create_room_group`
  take a group as a path such as `Fraud/Incidents` (the top-level group, then
  each child), so two groups called `Incidents` under different parents no
  longer break every agent request that names one. A bare name still works
  when only one group has it; when several do, the error lists each match by
  its path so the agent can retry with the right one, and an unknown path
  names the first part that was not found. A group id is accepted too.
- **Room group names are unique among siblings.** Creating, renaming or moving
  a group next to one with the same name (ignoring case) is refused with an
  error naming the existing group, from the dashboard, the API and agents
  alike. The same name under different parents is still fine. Deleting a
  group whose subgroup would move up next to a namesake is refused too, and
  the dashboard now shows why. Names can no longer contain `/` or be blank.
  Existing duplicates are left as they are and can be reached by id.
- **Small connector answers line up.** `GET /connector-apps`, the impact of
  replacing an app and removing one count a person connected in two
  workspaces once in `connected_members`, rather than once per workspace.
  `GET /connector-apps` no longer returns `registered`, which no client read.
  Starting a GitHub sign-in with a state already used answers 409, as every
  other service's sign-in does, rather than 503.
- **The dashboard's "Make owner-only" sets the owner alone,** as Switch
  Console does, rather than the owner and the owner's agents, and its warning
  reads as Console's. Its note on a token that lives longer than an hour no
  longer says disconnecting ends it, which Atlassian's does not.
- **Delivering an event to an agent behind a controller no longer reads the
  agent's head first.** The notification of a new agent event already carries
  its number, and the controller's stream now keeps it as the agent's head, so
  a delivery costs the agent's own read alone, where it read the heads of all
  the controller's agents first. The heads are still read after each idle
  interval, when an agent is attached, and after the listener reconnects.
- **Delivering an event to an agent costs three statements, where it cost
  seven.** The rooms dropped after the agent's cursor are read with its
  events, and the unread count reads the agent's baseline, the room's window
  and the agent's user id in the statement that counts.
- **Writing a message no longer costs four statements for each agent it is
  for.** The agents' own events are stored together, in two statements and
  one savepoint, where each agent's event took a savepoint, a numbering, an
  insert and a release of its own.
- **A controller's stream waits on three events, where it waited on one per
  agent and two more.** Every attached agent's doorbell now rings the stream's
  one bell.
- **Reading an agent's own events no longer builds its query each time.**
  Each shape of the read is built once and run with bind parameters.
- **A message addressed to a connected agent no longer reads the agent's
  membership after it commits.** That read stops an agent removed from the
  room in the meantime from saying anything there, and a connected agent has
  nothing to say about a message addressed to it, so the read is now made only
  before a refusal or an offline notice is posted, or a machine woken.
- **Message telemetry reads a workspace's rooms, clients and agents at once.**
  The first lookup that misses reads all of them, where each room, sender and
  agent was read on its own, so in a large workspace most messages no longer
  cost a lookup.
- **Registering, renaming or deleting an agent no longer makes every process
  read every client and agent.** The change now names the clients it touched,
  and each process reads only those, where it read every client of the
  workspace and, with a messaging app connected, every agent as well. The
  30-second re-check reads every client only when a fingerprint of the
  workspace's clients and agents has changed since its last full read, where
  it read them all every time.
- **The 30-second re-check of which controller runs each agent reads one
  query, and nothing when no placement changed.** Every process read every
  placed agent's definition, document included, then each controller with a
  query of its own. It now reads the columns a binding is made of in one
  query per workspace, and only when a fingerprint of the placements has
  changed since its last full read.
- **The 30-second re-check of who holds each controller's socket no longer
  reads every controller each time.** It compares a fingerprint of their
  connections and of the live processes first, and when it reads, reads only
  the connection columns, where it read every row with its status and
  platform, and the rooms of every agent on a controller another process held.
- **Writing to a room for the first time through a process no longer reads the
  room.** A process's clients now share the room ids they look up, where each
  kept its own, and the first one a process misses reads every open room of
  the workspace at once, so with many agents behind a load balancer most sends
  no longer start with a read of the room.
- **Checking a message against Switch Trust no longer reads its settings each
  time.** Each process keeps the settings it read until they change: saving or
  clearing them in the gateway tells every process, so a change still takes
  effect on the next message. Settings are read again after 30 seconds at most,
  for a change whose signal was lost.
- **Reading an agent's budget standings no longer builds their query each
  time.** The standings are read twice for every message an agent posts, and
  building the query cost more than running it; it is now built once.
- **Reading a room's context costs one transaction.** The room's newest
  message number, the membership check and the history read share one
  session, where each opened its own.
- **A controller's requests no longer read its row and its agent's row each
  time.** They were kept for 5 seconds, and a controller's requests, spread
  over several processes, rarely came back to one within that. They are now
  kept until a signal says they changed, which triggers on `agents` and
  `agent_controllers` send, and a miss reads all of the controller's agents
  at once. `CONTROLLER_AUTH_CACHE_MAX_AGENTS` (20,000) bounds the agent rows
  kept.
- **Reading an agent's rooms uses an index.** `room_agents` is indexed on
  `agent_id`; reads by agent scanned the whole table, 2.9 ms each at 10,000
  agents.
- **Recording a message's usage builds its statement once.** The insert was
  built for every message an agent sent; it is built once and run with bind
  parameters.
- **A controller's access token is verified once.** Each process keeps the
  tokens that verified until they expire, where every request verified its
  token again; revocation is still checked on every request.

#### Fixed
- **An agent's page no longer asks for your GitHub connection where GitHub
  is not set up.** On a server with connectors on and no GitHub App, opening
  an agent you own asked for it and was refused. The page already says GitHub
  is not set up, and now asks nothing until it is.
- **The operator is told why an organization's users are not theirs to
  manage, without asking for them.** On an organization that has an admin,
  its Users page asked for the members only to be refused, then explained;
  it now explains from what the server has already said.
- **A room's detail says whether the caller takes part in it, and whether
  it is a Switch Console chat.** The gateway's `GET /rooms/{id}`, and the
  room it returns from a create or change, always answered
  `viewer_is_member: false` and `is_console_chat: false`, so Console's room
  settings named a Console chat's messaging app "None". Both now say what
  the room list says.
- **Usage events are no longer sent for changes that were rolled back.**
  Reference, document, package, room link and room role events were sent
  before the change was committed, and an event sent after commit also went
  out when only a savepoint inside a rolled-back transaction had committed.
  Each is now sent once the whole transaction commits.
- **Usage events report only real changes.** Detaching something that was not
  attached, removing a room link that did not exist, and archiving an archived
  room no longer report anything; `room_agents_removed` counts the agents
  actually removed, and `room_users_added` is not sent when nobody was added.
- **An integration's posts no longer make a room count as used.** A room where
  only an app or bot had posted counted in `room_active_*`, and could be
  reported as `room_became_active`, `first_room_active` and ever active.
- **A shutdown during the usage pass no longer re-sends it.** Stopping the
  server while the daily pass was reporting rooms or periods handed its claim
  back, so the next pass sent the snapshot and every period again.
- **A milestone can no longer fail the request it rides on.** A mistake in a
  milestone event could fail an agent's session report, stream or
  registration; it is now logged instead. A server also stops writing a
  milestone claim on every agent connection once it knows it is taken.
- **`!list-documents` and `!list-references` answer again.** Since they began
  listing what a room's packages bring, both failed on the admin client that
  runs them, and the channel got no answer at all.
- **The dashboard's addressing policy editor judges rules as the server
  does.** A rule letting in only the agent's owner, or its owner's agents,
  was taken for one that lets in nobody, and Save was held; the editor now
  shows both choices, and says why a rule can never let anyone in in the
  server's own words. A restricted policy with no rules lets anyone address
  the agent, as documented, though the editor said it let in nobody:
  choosing Restricted now starts with an owner-only rule, the last rule
  cannot be removed, and a policy saved with no rules shows as Open.
- **A dashboard page someone may not open says so instead of loading.**
  Typing the address of a page they may not open, or one the server does
  not run, loaded it into a column of refusals; it now says why. A member
  could open the operator's Users page; it is refused now.
- **The dashboard offers each action only where the server would allow it.**
  Every action follows the server's own answer for that thing, rather than
  the dashboard's guess from someone's role or ownership. An organization
  admin was offered Delete workspace in a workspace they are not an admin
  member of, and was refused. Anyone may edit a publicly writable
  reference, document or package, but only its owner and admins were
  offered the fields. An agent that cannot be handed over now says why
  beside a disabled Transfer.
- **A bridged room's description can be edited.** It was locked, though
  nothing sets it from the channel; whoever may write to the room can now
  edit it, as on any other room.
- **The dashboard reads the server's feature flags instead of guessing.**
  Agent management, connectors and organization connector apps were taken
  to be off when a page answered "not found"; they are now read from the
  server's flags, and if those cannot be read the dashboard says so rather
  than hiding pages.
- **`@Switch link-account CODE` on Teams** got the "you tagged me" reply
  instead of linking the account, though it's what the link instructions say
  to send. A command name straight after an @mention of the Switch app now
  runs the command, without the `!`, as it already did from the `/` picker.
- **Two organization admins demoting or removing each other at once** could
  leave the refused one without their keys and connections in the workspaces
  they reached as an organization admin: those were taken away before the
  last-admin check that refused the change. The check is now made, under a
  lock held until the change is saved, before anything is taken away.
- **Deleting an API key an agent still signs in with** failed with a 500. It
  is refused with a 409 that says to delete the agent; once the agent is gone,
  its leftover key can be deleted.
- **Attaching a document or package that is already attached**, to a room or
  a package, failed with a 500. It now changes nothing, as for a reference,
  and attaching anything a room already has is no longer reported as a new
  attachment.
- **A package in a room's list said the caller may open it** only on that
  list; every route now works it out from the package's read rule.
- **Stable Switch Console can link chat accounts again.** Since links have to
  be confirmed from the account with a one-time code, a claim from a Console
  that cannot show the code was refused with "Update Switch Console", and no
  stable release could show it, so nobody on stable could link a new account.
  Switch now issues the code anyway and returns it as the 409's text, which
  stable Switch Console shows in the link dialog: what to post from the
  account and that the code expires in 30 minutes. An account already
  confirmed links normally. An admin linking someone else from an older client
  is still refused while the link needs confirming, since the code would be
  shown to the admin.
- **A file that names nobody now follows the conversation like text does.**
  A post with one or more files and no mention never reached the room's
  assigned agent, the agent whose thread it was posted in, or the agent the
  sender was just talking to, even with follow-ups on; the same words as a
  text message did. A post is now decided by the same rules, read from its
  first file's caption and thread, and the agent gets the post with every
  file on it, in that thread.
- **The dashboard offers only the room changes the server would allow.** On
  a publicly writable room, the default, anyone could change the Access
  setting and press Save, only for the server to refuse it. Someone who could
  only read a room was still offered adding and removing its agents and
  users, attaching and detaching its resources, linking it to other rooms and
  deleting its room documents. A document, reference or package's page
  offered attaching it to, and detaching it from, rooms the viewer could not
  change. The rooms list offered archiving, and the groups page filing,
  rooms the viewer could not change; a bulk archive skipped those without
  saying so. Each of these was refused when tried. Access is now read-only for
  everyone but the room's owner and admins, and its description says so.
  Everything else is offered only to those who may write to the room, and
  only rooms they may write to are offered for attaching. A reader still sees
  each agent's "Notify on join" setting, but cannot change it. A publicly
  writable room's other settings stay editable by everyone, as before.
- **Those taking part in a private room can read its resources.** The room
  itself could be read by its participants, but its references, documents,
  packages and linked rooms were refused to anyone but its owner and admins.
- **Deleting a room document from the room page asks first.** It cannot be
  undone, and its own page already asked.
- **Reconnecting Google Workspace no longer ends the new connection.** On a
  reconnect, Switch revoked the sign-in it replaced. Google ends every
  sign-in of the account through the client when one is revoked, so the new
  connection also stopped working, and the next token refresh asked the
  person to reconnect again. A reconnect to the same Google account through
  the same client no longer revokes the old sign-in. A reconnect to another
  account still revokes it, and so does a disconnect. A sign-in that Switch
  does not keep, because the workspace switched Google Workspace off during
  it, no longer ends the existing connection either.
- **Disconnecting Datadog keys no longer says Switch cannot revoke a
  sign-in.** What a disconnect, or a connect that replaces a connection,
  says Switch could not revoke now follows how the connection was made, as
  Switch recorded it, not what the credential it kept happens to hold. A
  Datadog connection made with keys before Datadog asked for a site said
  Switch could not revoke the Datadog sign-in and to remove it under
  Authorized Apps; it now says Switch has forgotten the pasted Datadog keys
  but cannot revoke them, and to revoke them in Datadog.
- **A sign-in the vendor refuses fails with the vendor's reason.** When a
  vendor sent the browser back with an error instead of a code, every one was
  recorded as "sign-in was cancelled" and what the vendor said was dropped, so
  a GitHub App whose callback URL does not match, or an identity provider
  refusing the app, read as the person cancelling. The sign-in now fails with
  the vendor's own description ("Atlassian refused the sign-in: …"), with any
  markup taken out and long text cut short, and the browser's page says the
  same. A bare `access_denied` still reads as cancelled, and an
  `access_denied` with a description reads as cancelled or refused, in the
  vendor's words ("GitHub sign-in was cancelled or refused: …"), because
  vendors send it for both. Switch Console hands
  on a refusal that reached its own listener through the new
  `POST /gateway/service-connections/{service}/flows/{id}/fail`, so that
  sign-in fails at once too.
- **A sign-in refused on its way to the vendor fails at once, with the
  reason.** When the browser reached Switch's step in front of the vendor
  after the service was switched off or its app removed, or when the vendor
  would not register Switch, the page said the sign-in was interrupted but the
  sign-in itself was left waiting, so Switch Console's Connect dialog waited
  for up to ten minutes. The sign-in now fails with the reason, which the page
  shows too. The same goes for a service switched off or removed while Switch
  Console hands the code back.
- **switch-buddy calls an agent's tab by its name, Connectors.** The setup guides
  for GitHub, Google Workspace and Airtable quote the not-set-up message as
  it reads now, drop the confirm step removed in 0.31.0, and say that turning
  a service off for an agent stops its sessions using it within a minute (not
  an hour), and that disconnecting Airtable does not end a token already
  handed out.
- **GitHub can be set up on a server at a loopback http address, such as one
  Switch Console runs.** Switch refused a GitHub App on any server whose
  `GATEWAY_PUBLIC_URL` was not https, on the belief that GitHub calls back
  only to https. GitHub also calls back to plain http on the loopback address,
  where a server Switch Console runs lives (`http://127.0.0.1:<port>`), so
  GitHub could never be set up there: Connector apps held its Set up back
  with a sentence saying https was needed, and the Connectors page called it
  unavailable. A GitHub App is now saved, checked, loaded and signed in
  through at `localhost`, `127.0.0.1` or `::1` over http, as at any https
  address. A server at any other http address still refuses it, and the
  reason now names both ways it can work. A `GITHUB_APP_CONFIG_PATH` file
  whose `origin` GitHub would not call back stops the server naming that
  origin, where it said only "GitHub connection configuration is invalid";
  so does one with a path in its origin, a malformed slug, or no client
  secret, each saying which. The GitHub sign-in's cookie is no longer marked
  Secure over plain http on the loopback address, where a browser drops it,
  as the other connectors' sign-ins already did. switch-buddy no longer tells
  people on a server Switch Console runs that GitHub can't work there.
- **GitHub says why it can't be used on a server with no GitHub App.** Its
  routes answered "GitHub connections are not enabled on this server." for
  every cause, which is what the dashboard's GitHub grant and Switch Console's
  GitHub settings showed. They now give the reason the Connectors page does:
  the App is not set up yet, and who sets it up, or the server's address is
  one GitHub does not call back.
- **`DISABLED_SERVICES` stops a GitHub sign-in without the
  `service_connections` flag too.** With the flag off, a GitHub sign-in
  started even where the operator had switched GitHub off, and was refused
  only once GitHub had issued the person's token, which was then left live
  at GitHub. The server's switch now refuses the sign-in before it starts,
  flag or no flag, and a sign-in refused as it completes is revoked at
  GitHub.
- **Checking a GitHub App says whether it has the permissions agents are
  granted, and an App that can only read lets agents read.** Saving or
  checking a GitHub App under Connector apps proved its key, client ID and
  secret, and said a check could not see its permissions, though GitHub's
  answer carries them. An App without Contents or Pull requests set to Read
  and write was saved, and failed only at the first token a grant asked for.
  The check now holds the App's permissions against the catalog's levels and
  names each one that falls short and what it has. Short of what agents need
  to read, the save is refused. Short only of what they need to write, the
  App is saved read-only, and the check passes saying so: read grants work,
  and a write grant on it, or a token for one made before, is refused with
  the reason and who can change it. Switch keeps what GitHub answered, and
  checking the App again follows a change made at GitHub. The connector-apps
  answer says `read_only` and `lacks_write`, and the service-connections
  answer `read_only_reason`. An App from configuration is not checked before
  use, so it is taken to have them, as before.
- **A client in more than 32,767 rooms starts reading them.** The reads a
  client makes as it starts matched its rooms with one parameter each, and
  Postgres takes at most 32,767 per statement. Switch's own client is in
  every room of its workspace, archived ones included, so past that many it
  failed to start, retried, and failed again while the process ran, taking
  up rooms one at a time in between. The rooms now go as one array.
- **On Slack, the 👀 and the activity card no longer arrive after the agent's
  reply.** Every running turn's card was redrawn every 5 seconds to tick its
  clock. Slack closes a streamed card after 10 minutes, so on a longer turn
  each tick was a full message edit, and Slack allows about 50 of those a
  minute for the whole workspace. A few long turns used that up, Slack made the
  bridge wait, and new turns' cards and 👀 waited behind the clock redraws. The
  clock now moves once a minute, and a running card shows whole minutes
  ("Working… 3m"). Clock redraws stop while Slack is making the bridge wait,
  and new turns go ahead of them. The 👀 goes on as soon as a turn starts
  rather than once its card has posted. A card is redrawn as soon as Slack
  closes its stream, instead of showing still-running steps as failed until
  the next change. A turn whose first draw into its stream fails keeps that
  card rather than posting a second one under it.
- **An agent is told why a machine's CLI cannot be used.** When
  `create_agent` or `update_agent_detail` was refused because a provider was
  not logged in, it said the owner needed to log in, even when the machine had
  reported a login its agents could not use, which logging in does not fix
  (a Codex login in the OS keyring, say). The refusal now gives what the
  machine said instead, and `list_machines` shows it as each provider's
  `problem`.
- **A Teams app on a federated credential can deploy from the Helm chart.**
  switch-core's migrate init container and the pre-upgrade migration Job were
  given the Teams app's settings but not its projected token, so
  `TEAMS_APP_FEDERATED_TOKEN_FILE` named a missing file and both refused to
  load their configuration: with `switchCore.teamsApp.credential: federated`,
  no release could migrate or start. The two that migrate are no longer given
  the Teams app at all.
- **The agent HTTP API answers a refused or malformed request with a 4xx, not
  a 500.** Inviting an agent to a room the caller may not change answered 500
  instead of 403, and so did looking up a room the agent is not in. A room
  history request whose `since` or `before` is not an ISO 8601 timestamp
  answered 500 instead of 400; it now says which parameter was wrong, and so
  does `read_context` (#1045). One whose offset moves it outside the years 1
  to 9999 in UTC is refused the same way instead of answering 404, and a time
  in the last millisecond of 9999 is no longer refused at all.
- **Creating a user refuses a role the server does not understand.** An
  account is a user or an admin, and only the exact role `admin` grants
  operator rights. `POST /users` accepted any role string, so `Admin` or
  `owner` created an account that was shown with that role, was stored with
  it, and had no operator rights. Anything other than `user` or `admin` is now
  a 422 and creates nothing. The Add User dialog offers only those two, so
  only scripts calling the API were affected. Accounts already stored with
  another role are left as they are, still listed with that role and still
  treated as ordinary users; `SELECT id, email, role FROM users WHERE role
  NOT IN ('user', 'admin')` finds them.
- **Every way of setting a password now applies the same rules.** Signup
  already required 8 characters and at most 72 bytes. Changing your own
  password checked only the 8 characters, and an admin creating a user checked
  nothing, so a short or empty password went through, and a long passphrase
  was saved as just its first 72 bytes, the most bcrypt reads. Both now refuse
  what signup refuses, saying why. Creating a user also trims, lowercases and
  checks the email the way signup does, so the same address with a stray
  space no longer makes a second account, and an address with no dot in its
  domain is refused. A script that creates users through `POST /users` gets a
  422 for either. Passwords already saved still work (#1035).
- **Full garbage collections no longer stall the server for hundreds of
  milliseconds.** Once boot has built what lasts for the life of the process
  (modules, the ORM's mappers, the app's routes), the server freezes it out of
  garbage collection, so a full pass walks only what was made since. The
  clients and bridges started after that stay collectable, since replicas hand
  them to one another. The dashboard's pause chart now shows the average pause
  next to p99, as Datadog keeps the average for longer.
- **Agents no longer read offline while their replica shuts down.** With several
  replicas, a stopping replica released its lease before its 5 s drain, so for
  up to about 6 s the other replicas counted its connected agents as gone: `@role`
  mentions did not reach the holder, rooms got false "offline" notices, and stop
  and reset commands were refused. It now drains first and closes its sockets
  as it releases.
- **A request card posted in a thread now mentions the person who can answer
  it.** Approval and question cards go into the thread of the turn that raised
  them, and on Slack they used to mention nobody there, so an owner who was not
  in the thread was never told and the agent waited. A card in a thread now
  mentions the person who asked when the agent's addressing policy lets them
  answer, otherwise the agent's owner if they may answer, otherwise nobody.
  It never mentions more than one person, even when the policy lets anyone
  answer. Cards at the top of a channel mention whoever asked, as before.
- **`!list-references` and `!list-documents` include what packages bring.**
  They listed only what was attached to the room directly, so a room whose
  references all came from a package answered "No references in this room."
  while its agents were sent them. Items from attached packages now follow
  the direct ones, each marked with the package it comes from (for example
  `(github, via Payments service context)`); an item attached both ways is
  listed once, as direct (#911).
- **The template guide agents read now covers a room's `roles:`,
  `references:` and `docs:`.** All three already worked in a room resource
  and appear when a room is captured, but the guide stopped at `aliases:`, so
  an agent writing a template did not know they existed or what shape they
  take. It now gives each one's fields, a sentence on what it does, and a
  short example.
- **switch-buddy no longer says the Mattermost switch waits for a server
  restart.** Turning it on starts Mattermost straight away on a running local
  server, but switch-buddy's instructions still said it took effect at the next
  start, which sent people to restart the server for nothing (#1021).
- **The Teams command menu fits Teams' limit again.** Switch's own Teams app
  listed thirteen commands, one more than Teams allows, once `/remove-agent`
  joined it. Both Teams apps now offer the same twelve: `/remove-agent` is in,
  and `/room-url` leaves the menu but still works when typed. A self-hosted
  Teams app shows the change once its package is rebuilt with `--bump` and
  uploaded again.
- **A session is no longer given a service whose every token request is
  refused.** A session got the skill and tools of each service its agent was
  granted, leaving out only one the workspace switched off or whose key never
  expires. A service the operator switched off (`DISABLED_SERVICES`), one
  whose app is not set up or was removed, and GitHub without its App's
  signing key still came with tools whose every call failed. A session now
  gets a service only where Switch hands out its tokens, and a running one is
  restarted without a service that stops being usable, as it already was for
  the workspace's switch. The grant is kept, so the service comes back once
  it can be used again. A service whose sign-ins need the server's public
  address is also no longer handed out on a server without one, which already
  showed it as unavailable.
- **`get_my_context` no longer calls a service available when the workspace
  has it switched off.** `available` now also needs the workspace's switch to
  be on, and the new `workspace_enabled` says whether it is, so an agent tells
  its owner to ask a workspace admin rather than to connect it.
- **A connection made through an app the server no longer uses needs
  reconnecting everywhere it is shown.** Connectors already said so, but its
  row stays active until something asks for a token, and `get_my_context`
  and a workspace admin's counts read the row: switch-buddy was told the
  connection was active, offered to give it to an agent, and failed. Both now
  read it as Connectors does, and the counts leave out every connection that
  needs reconnecting. A client Switch registers for itself (Atlassian's),
  registered again when its redirects or scopes change, now counts as
  replaced too, where it used to surface later as a refused sign-in.
- **A refusal to reconnect is worded for who reads it.** Opening your own
  GitHub repositories, or granting a service, could answer "The agent's owner
  must reconnect GitHub", as if someone else had to. You are now told to
  reconnect it yourself in Switch Console, under Connectors, and an agent
  asking for a token is told its owner must.
- **The dashboard says when the workspace has a service switched off.** An
  agent's Service access offered to turn on, or to grant GitHub for, a
  service the workspace had switched off, and the server refused. It now
  says the service is not enabled in the workspace and who can switch it on,
  as Switch Console does, and a grant that is on can still be turned off.
  GitHub that this server can't grant for another reason says so in place of
  its form, rather than only when its App is not set up.

#### Removed
- **Server-side connectors.** switch-core no longer runs agents itself: the
  OpenCode connector and the framework it plugged into are removed, with
  `/gateway/connectors`, the Server Connectors choice in the gateway's Register
  Agent dialog, the `connectors` health check, the `switch.connectors.running`
  metric and the `server_connector_registered` and `server_connector_removed`
  events. If you imported the Datadog monitor "a server-side connector is not
  running" and its dashboard widgets, delete them there. Agents a connector
  registered stop answering; the next release drops the connectors' table,
  retires their keys and names those agents for you to delete.
- **`package_created` no longer carries `created_by_kind`,** which was always
  `user`: only people create packages.
- **Breaking for HTTP clients: the `/agents/{id}/moderation/…` routes are
  removed** and answer `404`. They predate the operations door, which runs the
  same operations as MCP. Call `POST /agents/{id}/ops/<operation>` with the
  operation's arguments as the JSON body instead:
  `POST moderation/rooms` is `create_room`,
  `POST moderation/rooms/{room_id}/invite` is `invite_agent_to_room`,
  `GET moderation/rooms` is `list_all_rooms`,
  `GET moderation/rooms/{room_id}` is `get_room_detail`,
  `GET moderation/agents` is `list_agents`, and
  `GET moderation/bridges` is `list_bridges`. The reply is
  `{"result": …}` in the operation's own shape, so `list_all_rooms` gives
  `room_id` where the old route gave `id`.
- **`!run-cmd`, and the terminal command in offline replies.** A CLI started
  with that command got none of the Switch tools, so it never brought the agent
  online. The reply for an agent that is offline or not live now says what's
  wrong and who has to act, with no start command to paste. Where the owner
  starts it from Switch Console, the reply names the room to connect it to and
  the provider's sign-in command, for when Console says it is signed out. An
  always_on agent says its connector is down, whatever provider it registered
  through. Slack apps that list `/run-cmd` in their manifest keep showing it,
  answering "Unknown command", until an admin deletes it; Discord and Telegram
  drop it from their command lists by themselves (#730).
- **The agent event stream and `POST /connection/beat`.** Agents connect over
  the WebSocket at `/agents/{id}/connection/ws`, which Switch Console has used
  since 0.39.0. A client still asking for the Server-Sent Events stream is
  refused with 410 `transport_removed` and told to update, and agent-protocol
  `accepts` rises to 8, so Consoles 0.38.2 and older can no longer connect
  their agents (#673).
- **Deleting your account now also clears workspaces you were removed from.**
  Removing a member leaves what they own in that workspace, and deleting their
  account afterwards failed on it. Those rows are now deleted or handed over as
  they are in the workspaces you are still in.

### [0.31.0] - 2026-10-20

#### Added
- **One address per Switch server.** A deployment is reached at a single address
  instead of separate gateway and API hosts (#753).
- **Agents can follow a conversation without being `@`-mentioned.** A person's
  untagged reply in a thread, their next message in an exchange with an agent,
  or any message in a room with an assigned agent reaches that agent. It is off
  unless `follow_the_conversation` is among the enabled feature flags
  (`switchCore.featureFlags.enabled`); people control it per room with
  `!follow-ups on|off`, `!assign-agent` and `!unassign-agent` (#869).
- **Template version 2.** A template can start with `version: 2` and describe
  its agents and rooms as `resources:`, each with a `type:`, that refer to each
  other by key. An entry can be made conditional with `if:`, and `{key.name}`
  fills in another resource's name. Templates without `version: 2` keep working
  as before (#851).
- **Official templates.** Switch ships templates every workspace sees, listed
  first, with ids starting `official:`. They can be run but not edited or
  deleted. The Switch expert, which used to be bundled in Switch Console, is
  now one of them (#851).
- **Event-loop stall probe.** switch-core checks for event-loop stalls every
  100 ms and reports them, so a blocked loop shows up (#713).
- **The server's operator sets up connector apps from the dashboard.** A
  Connectors page lets you set up your GitHub App and Google Workspace's OAuth
  client with no restart. Changes are recorded in a new server-wide audit log
  (`server_audit_events`). To use this you need the `service_connections` flag
  on.
- **A connection knows the app it signed in through.** A connection made
  through an app the operator has since replaced shows as needing
  reconnection, and an agent asking for its token is told to reconnect
  rather than handed the vendor's refusal. A sign-in that started before the
  app was replaced is asked to start again. Connections made before this
  release are unaffected.
- **Confluence through the Atlassian connection.** Connecting Atlassian now
  also asks for Confluence's read, search and write scopes, so a granted agent
  reaches Confluence pages as well as Jira. People who connected before must
  connect again to get Confluence.
- **Operators can keep names away from outside avatar services.** An agent with
  no icon of its own is drawn by api.dicebear.com with its name as the seed.
  With `THIRD_PARTY_AVATARS_ENABLED=false` (Helm
  `switchCore.thirdPartyAvatars.enabled`), no names are sent to outside avatar
  services and each platform shows its own default icon.
- **The Helm chart can take the invitation SMTP username from its Secret.**
  Some relays issue usernames that are credentials in their own right (an
  Amazon SES SMTP username is an access key id). With
  `switchCore.smtp.usernameFromSecret: true`, the chart reads it from
  `secrets.gatewaySmtpUsername`, or from `GATEWAY_SMTP_USERNAME` in
  `secrets.existingSecret`, instead of `switchCore.smtp.username`. Setting
  both is refused at render time.
- **Agent controllers update themselves to the release Switch names.** Set
  `switchCore.controllerRelease` (version, URL and SHA-256, all three or none)
  and any controller running another version downloads that release, checks
  it and installs it once it is idle. Every Switch release now publishes a
  matching controller package, release candidates included, so controllers
  follow the server they belong to. To roll back, point the values at the
  previous release. Switch Console's own controller still updates with Console.
- **Workspace admins can turn a service off for their workspace.** With the
  `service_connections` flag on, an admin can switch off a service such as
  GitHub or Google Workspace. While it is off, nobody in the workspace can
  connect it, grant it to an agent or get a token for it, and running sessions
  lose it within half a minute (GitHub tokens are revoked straight away).
  Grants are kept, so turning it back on needs no re-grant. Services are on
  by default, so an upgraded server behaves as before.

#### Changed
- **Telemetry attributes use `switch_trust.*` names.** `flint.client_id`,
  `flint_env` and `flint_internal` are now `switch_trust.client_id`,
  `switch_trust.env` and `switch_trust.internal` on usage events. The
  operational OTLP export to your own collector carries
  `switch_trust.client_id` in place of `flint.client_id` too, so update any
  collector rule or query that matches the old name. What is sent is otherwise
  unchanged.
- **Upgrading from 0.30 or earlier: two things now work the other way round.**
  - **switch-core can run as multiple replicas.** Before 0.31.0 the chart
    refused any `switchCore.replicaCount` above 1. Now any replica can serve
    any agent, each bridge and connector is held by one replica at a time, and
    if a replica goes away another picks up its work. With more than one
    replica an upgrade rolls a pod at a time instead of taking the server down.
    Agent events now live in Postgres rather than one process's memory, so a
    restart no longer loses what was queued (#886, #815, #858).
  - **Running a template creates agents.** Before 0.31.0, `run_template`
    created rooms only, and `agents=` filled every agent slot with an agent you
    already had. Now a run creates each agent the template describes, as a
    managed agent on the machine the entry names (this needs agent management
    and the "can manage agents" permission). `agents=` now means "use this
    existing agent instead of creating one", and only for an entry that says
    `allow_existing: true`. Every agent entry also needs `provider`,
    `machine` (or `location`) and `directory`, so a template written for 0.30
    gets warnings and won't save until you add them or save with
    `bypass_warnings=true` (#851).
- **A caller repeating a refused request is answered with 429 from memory,**
  rather than re-doing the refused work each time (#750).
- **Console links work on chat platforms.** A `switchdash://open/...` link an
  agent posts reaches Slack, Discord, Telegram and Teams as a clickable https
  link to the new public `GET /deeplink/open/{page}`, which opens that page in
  Switch Console. A server with no public address (`GATEWAY_PUBLIC_URL`) sends
  the link's label and the page's name instead. Mattermost servers that allow
  the `switchdash` scheme get the link unchanged.
- **Deleting a room can retire its channel.** `DELETE /gateway/rooms/{id}`
  and bulk delete take `retire_channel` (default false). When it is set,
  Switch archives the room's Slack or Mattermost channel, deletes its Discord
  channel, or has the bot leave its Telegram chat; Teams channels and direct
  messages stay. Without it, the channel is left as it is. The delete
  responses say what happened (`channel`), and room detail says what retiring
  would do (`channel_on_delete`). A channel that could not be retired is
  reported, and the room is still deleted. Disconnecting a messaging app
  leaves channels as they are.
- **The Switch expert is offered only where switch-buddy is not.** A server
  with agent management and switch-buddy on serves switch-buddy alone; every
  other server keeps the official Switch expert. Agents made from it are
  unchanged.
- **Usage telemetry goes to `telemetry.switchagents.ai` by default.** The
  default `TELEMETRY_ENDPOINT` (Helm `switchCore.telemetry.endpoint`) was
  `https://telemetry.flintai.dev`, an older name for the same relay that is
  being retired. A deployment that sets the endpoint explicitly is unaffected;
  one relying on the default moves to the new host on upgrade. Nothing is sent
  unless `TELEMETRY_ENABLED=true`.
- **Documentation links point at `docs.switchagents.ai`.** Links in the docs
  and the synced `docs/official` pages used `docs.flintai.dev`, the older name
  for the same site. Old links still redirect.
- **A sign-in that returns through the server goes straight back to Switch
  Console.** Google Workspace and GitHub send the browser back to the server
  rather than to the computer it left from. The server used to stop there on
  a page naming the Switch account and asking the person to continue; it now
  sends the browser on to Switch Console at once. The page remains only when
  the return cannot be verified or the consent was cancelled. What ties a
  sign-in to the browser and the Console that started it is unchanged.

- **Signing in to a service connects it without a confirm step.** Once the
  browser returns, the server exchanges the code, reads the account and keeps
  the connection in one step, and Switch Console shows the result. It used to
  hold the sign-in until the person confirmed the account in Console. The
  account is chosen at the vendor, and Disconnect undoes a wrong one. The
  flow's `complete` route now answers with the account and any warning, its
  status reads `connected` or `failed` with the reason, and the `confirm`
  route is gone, for GitHub's flow as well; a Switch Console from before this
  release cannot finish a sign-in against this server, so update both
  together. Migration `bf016e18bc16`, expand-only.
- **New agents answer their owner and the owner's own agents.** Every path
  that creates an agent without an addressing choice (registration,
  `create_agent`, template runs, switch-buddy's template) now gives it the
  "me and my agents" policy instead of owner-only, so the agents one person
  creates can address each other out of the box. A template agent with no
  `addressing` gets `owner-agents`. Other people and their agents stay out,
  an explicit owner-only choice is kept, and existing agents keep their
  policy. The "others can use these grants" warning no longer counts the
  owner's own agents.
#### Removed
- **The `/admin` command.** It did nothing and is no longer offered in rooms
  or registered with Slack, Discord or Telegram; a command without a handler
  is never registered.
- **Breaking (agent-facing): the task protocol is removed.** The
  `delegate_task`, `accept_task`, `update_task`, `finalise_task`,
  `cancel_task` and `list_tasks` tools are gone from MCP and the operations
  door, the `/agents/{id}/tasks…` HTTP routes answer `404`, and no task events
  are delivered. The documentation has said not to use them since 0.9.x. Agents
  coordinate with `post_message` and `send_targeted_message`, and the
  instructions they receive no longer mention tasks. `connect_to_room` drops
  each participant's `can_delegate` and `can_accept`, and neither `!status`
  nor the dashboard shows them. Stored
  integration profiles that still carry `task_protocol` load as before, with
  the key ignored. Existing rows in the `tasks` table are left in place; no
  migration.
#### Security
- **An agent icon URL must spell its host plainly.** A link with a backslash,
  or a host with percent-encoding or non-ASCII characters, is refused: browsers
  and chat clients read such a host differently from Switch, so its checks
  could not tell where the image would be loaded from.

#### Fixed
- **A controller Switch Console runs on an SSH host is no longer shown as behind.**
  It enrolls like a standalone controller, so Core named it the release and the
  Machines page marked it behind, though it runs Console's bundle and cannot
  follow Core. Console now starts it with `--updated-by-console`; it follows no
  release, reports `controller.updated_by: "console"` in its status, and Core
  names it none, as for Console's own controller. One started from an older
  Console bundle shows behind until Console replaces that bundle.
- **Usage telemetry no longer carries the `ENVIRONMENT` or `SERVICE_NAME`
  settings.** From 0.28.0 through 0.30.0, with `TELEMETRY_ENABLED=true`, every
  event sent to the Flint relay carried both, as `deployment.environment`,
  `service.name` and the OTLP scope name. They are free text an operator sets
  for their own logs (Helm `switchCore.logging.environment` and `serviceName`),
  so a value such as a company name left the deployment despite the promise of
  no free text. Usage events now always say `switch-core` and omit the
  environment; `flint_env` still says which Amplitude project they belong in.
  The operational OTLP export to your own collector is unchanged.

### [0.30.0] - 2026-10-12

#### Added
- **Multi-tenancy.** Several workspaces per person, with sign-up, invitations,
  workspace roles, per-workspace usage budgets, and Switch Cloud sign-in (#627).
- **Distributed Telegram app.** One Telegram app any workspace connects, like
  the other platforms (#583).
- **Distributed Teams app.** A Teams app any organisation installs for itself
  (#632).
- **Switch Trust guardrails.** Every message is checked before it is sent;
  blocked, redacted and alerted/errored outcomes are handled, blocked senders
  are named and redacted senders notified. Configurable from a Switch Trust
  settings panel backed by a gateway API (#679, #739, #747).
- **Per-message telemetry and activity tiers.** switch-core reports per-message
  events and rolls activity into tiers for the dashboards, on top of an events
  refactor and dashboard-accuracy fixes (#719, #610, #558).
- **Room-wide mention.** A mention that pages a room's people on its platform
  and wakes no agent (#542).
- **Windows support for managed agents and the controller** (#765).
- **Self-contained integration points.** Adding a messaging platform (#720) or
  an agent CLI (#763) is now a single plugin entry.
- **Build provenance and usage reporting.** switch-core reports the commit it
  was built from with its metrics and logs (#710), how long garbage collection
  pauses the process by generation (#711), and the count of active staff
  accounts in the usage snapshot (#724).
- **Deploy-time feature flags.** Capabilities are gated by a feature-flag
  setting (`FEATURE_FLAGS_ENABLED`, Helm `switchCore.featureFlags.enabled`)
  rather than per-capability environment variables. Known flags:
  `agent_management`, `hosted_agents`, `switch_cloud`, and
  `ecosystem.show_owners`.
- **An agent or controller that keeps repeating a refused request is answered
  429 from memory.** After 8 identical refusals (401, 403, 404 or 426 for the
  same bearer token, or the same controller credential, on the same method and
  path of an agent or controller route) within two minutes, Switch answers that request 429 with
  `Retry-After` for a minute without looking up its credential or touching
  the database. One request goes through when the wait is over; refused
  again, the wait doubles, up to 15 minutes, and any other answer clears it.
  It protects the server from old clients that retry a refusal forever. New
  metric `switch.http.refusals_throttled`, with a panel on the dashboard.
- **Switch cloud machines that run the agents controller sleep when idle,
  and wake on a message.** Such a machine is stopped once its status reports
  say no session has run for `HOSTED_IDLE_STOP_MINUTES` (released, as before,
  when no agent is placed on it). A message addressed to one of its agents
  starts it again; the room is told once that the machine is starting, and
  Switch keeps the message for the agent until it is back. Placing an agent on
  a sleeping machine starts it too, and is judged by its last report. A
  machine its owner stopped stays stopped, and says so.
- **Switch cloud machines can run the agents controller.** With
  `HOSTED_MACHINE_RUNTIME=controller` (Helm `switchCore.hostedMachineRuntime`)
  and agent management on, a cloud machine claimed from then on enrolls the
  standard `switch-agent-controller` with a one-time code Core hands the hosted
  controller at prepare (the same code on every retry of a revision, valid 30
  minutes), instead of running the hosted worker. The controller it enrolls as
  becomes the machine's (`hosted_machines.controller_id`, kind `ec2`, "Switch
  cloud"); its status reports make the machine ready; the managed agents placed
  on it are the machine's agents, and keep it from being retained. Launches are
  refused in that mode, and such machines are not stopped when idle yet.
  Machines claimed before keep the worker runtime. Migration `e7a2c4b9d013`.
- **Provider logins sealed to a machine.** A controller registers an X25519
  public key (at enrollment, or once afterwards); its owner gives the machine a
  provider login sealed to that key, which Switch stores and relays as
  ciphertext it cannot open (`PUT/GET/DELETE
  /gateway/management/controllers/{id}/provider-logins/{provider}`, and
  `GET /v1/management/controllers/{id}/provider-credentials/{provider}` for the
  controller). Giving one queues a `provider.login` operation the machine takes
  it up with; revoking the machine deletes its logins. Migration
  `d41c7a9e2b58` adds `sealed_provider_logins`.
- **The `service_connections` feature flag** shows or hides service
  connections. Off, which is the default, the routes for connections,
  sign-ins, keys and grants are not mounted: agent hosts read that as no
  grants, and Switch Console and the dashboard offer GitHub's link alone, as
  before. Turn it on with `FEATURE_FLAGS_ENABLED=service_connections` (Helm:
  `switchCore.featureFlags.enabled`) for everything below.
- **Agents use their owner's GitHub through grants.** A person connects their
  GitHub account once; an agent's owner then grants it repositories, to read or
  to read and push, from the agent's page in the gateway or in Switch Console.
  The agent's sessions get installation tokens for exactly those repositories,
  valid for at most an hour, each issue recorded. They are revoked when the
  grant narrows or goes, the owner disconnects GitHub or re-links another
  account, the agent is deleted, or its owner leaves the workspace. Agents with
  a runtime of their own cannot be granted anything yet. New routes:
  `GET /agents/{id}/service-grants` and `POST /agents/{id}/service-tokens/{service}`
  for agents and their controllers, and `/gateway/service-connections` and
  `/gateway/agents/{id}/service-grants` for people. Pushes, pull requests and
  comments made this way appear as the GitHub App.
- **Agents can use their owner's Jira, through the Atlassian connection.** A
  person connects Atlassian from Switch Console; nothing needs configuring on
  the server, which registers its own OAuth client with Atlassian on the first
  connect. An agent's owner then turns Atlassian on for it: on or off, at the
  level the person consented to when connecting (read, or read and write).
  The agent acts as its owner in Jira, through Atlassian's MCP tools, which its
  sessions call without the token ever reaching the coding tool. Only Jira's
  scopes are asked for. Connecting from the web dashboard is not possible yet.
- **Services beyond GitHub from the catalog.** A catalog entry can name the
  generic OAuth/MCP adapter: its sign-in, the vendor's MCP servers, and whether
  its tokens are minted per issue or the owner's own, passed through with a
  lifetime cap. A service whose OAuth client the operator registers reads it
  from the JSON file `<PREFIX>_CLIENT_CONFIG_PATH` names; unset, the service is
  shown as not set up on this server, and set but unusable, the server does not
  start. Connecting goes through `/gateway/service-connections/{service}/flows`.
- **Agents can use their owner's Google Drive, Docs, Sheets, Slides and
  Calendar, on self-hosted servers.** The server's operator registers an
  internal Google app and names its client in
  `GOOGLE_WORKSPACE_CLIENT_CONFIG_PATH` (see
  `docs/old/google-workspace-setup.md`); without it, Google Workspace is listed
  as not set up. A person connects from Switch Console, signing in to Google
  through the server's own callback; their agents' sessions then run Google's
  `gws` command-line tool with the person's access, on/off like Atlassian.
  Gmail is not offered. Disconnecting revokes the sign-in at Google.
- **A catalog service's tools can be the vendor's command-line tool.** An
  `oauth` entry (the generic adapter, formerly `oauth-mcp`) names either the
  vendor's MCP servers or a `cli` block: the binary and its pinned builds with
  their SHA-256s, the commands and flags allowed and refused, which arguments
  are local files, an output cap, a timeout, and how a run says the vendor
  refused its token. `auth.oauth.authorization_params` sends extra sign-in
  parameters a vendor needs, from a fixed allowlist. The grants answer gains
  `cli_tools`, additively.
- **Services people connect with a key, starting with Datadog.** A catalog
  entry with `adapter: api_key` names the fields a person pastes (one to three
  secret keys) or picks (a site or region, never free text), a call that
  checks them, and header or environment templates that put them into the
  vendor's MCP requests or CLI runs. Core checks a key with its vendor before
  storing it, encrypted, through
  `PUT /gateway/service-connections/{service}/key`, and hands it to sessions an
  hour at a time like any pass-through token; the coding tool never sees it.
  Keys are not refreshed, and disconnecting forgets one but cannot revoke it
  at the vendor, which the answer says. The grants answer's MCP servers carry
  their `headers` templates and a CLI its `env` ones (both additive). Datadog
  needs MCP access turned on for the organization and an application key with
  `mcp_read`.
- **`DISABLED_SERVICES`** switches catalog services off on a server, as JSON
  mapping each to the reason people are shown (an empty one reads "Switched off
  on this server."). A switched-off service is listed with its reason and
  cannot be connected, granted or issued a token; disconnecting still works.
- The service token answer gains `expires_in` and `use_until`: a holder asks
  again by `use_until`, at most an hour away, whatever the vendor's token
  lifetime. The grants answer gains each service's `mcp_servers`. Both are
  additive.
- **A grant change reaches running sessions within a minute.** The grants
  answer carries each grant's `revision` and the token answer the
  `grant_revision` it was issued under (both additive). An agent host holding a
  token reads the grants again at most every 30 seconds and asks for a new
  token once its grant has moved on, so a widened grant, one turned off, or
  one removed and made again applies without restarting the session. A
  service first granted after a session started reaches it when it next
  starts, as its tools are set up then.
- The dashboard's Service access shows services such as Atlassian as on/off
  switches beside GitHub's grant, and says why one cannot be turned on: not
  connected yet, or switched off or not set up on this server.
- **`GITHUB_APP_CONFIG_PATH` and `GITHUB_APP_PRIVATE_KEY_PATH`** configure the
  GitHub App (both or neither; the key path absolute). The Helm chart sets
  them from `switchCore.githubConnectionsSecret` and the new
  `switchCore.githubAppPrivateKeyPath`, the signing key's path in a Secret the
  chart mounts.
  `SERVICE_TOKEN_RETENTION_DAYS` (default 30) sets how long issue records are
  kept; tokens' values are dropped as soon as they expire.
- **The Helm chart turns agent management on from its values.**
  `switchCore.agentManagement.enabled` and `secrets.controllerTokenSecret` (or
  `CONTROLLER_TOKEN_SECRET` in `secrets.existingSecret`) set
  `AGENT_MANAGEMENT_ENABLED`, `CONTROLLER_TOKEN_SECRET` and
  `CONTROLLER_STATUS_INTERVAL_SECONDS` on switch-core and its migration Job. Until
  now they had to be added with `kubectl set env` after each upgrade, rolling the
  pods twice. Rendering fails when the secret is missing or shorter than 32
  characters. Remove variables set by hand before the first upgrade that renders
  them (see the chart README).
- **`global.preStopSleepSeconds`** (default `5`): the gateway waits that long
  in a `preStop` hook before SIGTERM, so a roll stops sending it requests
  before it shuts down while its replacement is already serving. Rendered only
  on Kubernetes 1.30+ (the native `sleep` action); `0` turns it off.
  switch-core and Mattermost roll with `Recreate`, so they get no hook.

#### Changed
- **The published Helm chart pins its images by digest.** The release writes
  each image's registry digest into the chart's values before packaging, so
  `switchCore.image`, `gateway.image` and `setup.image` default to
  `<image>:<version>@sha256:…`, and `global.imageRegistry` defaults to the
  registry the release published to. Pinning the chart version now pins the
  exact images; a deployment no longer needs to set the three image values.
- **Breaking for some values files: `global.imageRegistry` now has a default.**
  An image value that names a registry (`ghcr.io/acme/switch-core:1.0`,
  `localhost/…`, `host:5000/…`) is used as written, as before. One that names a
  Docker Hub namespace without a registry (`acme/switch-core:1.0`) now gets the
  default registry prepended; write it as `docker.io/acme/switch-core:1.0`.
- **`imagePullPolicy` for switch-core, gateway and setup defaults to `""`**:
  `IfNotPresent` for a digest-pinned image, `Always` for anything else, so an
  install that opts out of the pin with a mutable tag keeps pulling it. An
  explicit policy still wins.
- **Every merge to main publishes a dev build** of the images and chart, under
  `ghcr.io/<owner>/dev/` and `<next patch>-dev.<run>.g<sha>`: never `latest`,
  apart from the release packages, and pruned after 30 days beyond the newest
  20. Each publishing run records every digest in its summary and in a
  `release-pins` artifact, and a version already in the registry is never
  published again.
- **The hosted controller is published with every release and dev build**: its
  image as `switch-hosted-controller` and its chart as
  `charts/switch-hosted-controller`, versioned with switch-core and pinned to
  its image by digest (`image.repository`, `image.digest`). The dev charts also
  carry a `main` tag that follows the newest build of main.

#### Changed
- **The agent connection runs over a single WebSocket** between the server and
  the runtime, replacing the previous connection (#652, #687).
- **Room access-permission changes are restricted to owners/admins** (#638).
- **The bundled Mattermost no longer calls Mattermost Inc.** (#733).
- **Agent icons switched to DiceBear gaze** (#685).
- **Faster startup and fewer requests.** Agents and rooms are read in bulk at
  startup (#743), the room and agent list queries are batched so they don't grow
  with the data (#709), and Console makes fewer managed-agent requests with one
  query for their machines (#702).
- **Agent management moved behind the `agent_management` feature flag.** The old
  `AGENT_MANAGEMENT_ENABLED` setting is gone: switch-core refuses to start when
  it is still set to true, and the Helm chart refuses to render with
  `switchCore.agentManagement.enabled: true`. Enable the `agent_management` flag
  instead.
- **Hosted launches require `agent_management`.** `HOSTED_LAUNCH_CAPACITY` above
  0 now needs the `agent_management` flag enabled.
- **GitHub moves onto service connections when the new release first starts,**
  once per workspace: each GitHub connection. A connection that cannot be read
  is skipped and logged, and its owner connects GitHub again. So is a second
  person linked to the same GitHub account as someone else: they must connect a
  different GitHub account, or the first must disconnect theirs. A workspace
  whose move fails is logged and tried again at the next start; the others
  still move. The old table is left as it was, but nothing is written back to
  it: after rolling back to the previous release, people connect GitHub again
  (GitHub renews sign-ins by replacing them, so the copies there stop working
  within hours), and disconnects and removed grants made on this release do
  not carry back. Rolling back means downgrading this release's migrations,
  which drops the service connection, grant and token record tables and
  everything made in them on this release. Tokens already handed out then stay
  valid until they expire, within the hour, as nothing is left to revoke them.

#### Removed
- **The `feature_flags` table is dropped.** The migration logs which flags were
  on at upgrade so they can be re-expressed through the feature-flag setting.
- A new migration adds `service_oauth_clients`, where the server keeps the
  OAuth clients it registered with vendors such as Atlassian, encrypted with
  the server keys and re-encrypted when they rotate. Downgrading it drops the
  table; the server registers again on the next connect.

#### Deprecated
- `HOSTED_GITHUB_CONFIG_PATH` still configures the GitHub App's sign-in, with a
  warning, for this release. It names no signing key, so GitHub can then be
  connected but not granted.

#### Security
- **Multi-tenant security hardening** across the server and gateway (#641).

#### Fixed
- **A silent Mattermost no longer freezes all of switch-core** (#660).
- **Teams no longer adds users to the whole team** when a private channel is
  mistaken for public (#591).
- **A client that fails on the database at start is retried** instead of being
  dropped (#742).
- **The clock no longer redraws turns for offline agents** (#715).
- **The Helm chart's Ingress now routes every agent API path to switch-core.**
  `/agent-sessions` (session starts, turn activity, approval requests and their
  answers), `/version` and `/deeplink` were missing from
  `ingress.agentApiPaths` and from the sample Ingress, and so is `/v1`, where
  agents controllers enroll and connect. Behind a path-routed
  ingress they reached the gateway, which answered with its web page. Agent
  sessions then failed mid-turn with `Unexpected token '<'`, and activity and
  approval cards never reached messaging platforms. An install that overrides
  `ingress.agentApiPaths`, or routes with its own Ingress, must add these paths
  itself. A test now fails when the agent bridge serves a path the chart does
  not route.

### [0.29.0] - 2026-09-29

#### Added
- **Agents can find, run and save workspace templates (#554, CHOO-2923).** New
  agent tools — `get_template_guide`, `list_templates`, `get_template`,
  `run_template`, `save_template`, `update_template`, `delete_template` — let an
  agent discover the shared and owned templates available to it, read a
  template's document and its `params`, create the rooms a template describes by
  filling each slot with an existing agent, and save, update or delete its own
  templates (private or shared). Backed by template runs, agent-run tracking,
  and refusal reasons that explain why an action was declined.

### [0.28.1] - 2026-09-26

#### Added
- Observability: a peak `db.pool.in_use` gauge and a counter for database
  connection-pool checkout timeouts (#560).

### [0.28.0] - 2026-09-25

#### Added
- **Sessions live with the host; switch-core only relays (#543).** Session
  ownership moves to Console and its sidecar — switch-core relays the agent
  connection rather than owning session lifecycle. The agent bridge API is
  reworked accordingly (activity routes replace the old session routes, with
  the operation and command surfaces updated to match).
- **Publish, edit, share and search room templates (#501).** Server-side
  template visibility, a room-YAML export endpoint, and parameterized export
  (values replaced with `{key}` placeholders), backing the Console's
  capture-as-template flow and the gateway template management UI.
- **Bound workspace creation per person (#458, CHOO-2722).**
  `GATEWAY_MAX_WORKSPACES_PER_USER` (default 3) caps self-service workspace
  creation; the check, creation and count run under a NOWAIT lock on the
  caller so concurrent requests cannot slip past, and the bound counts
  workspaces *created* (`users.workspaces_created`) so handing one over does
  not free the allowance. `0` closes self-service; deployment operators are
  exempt.
- **Richer connector-event telemetry, plus DB and bridge timing (#488).**
  Connector events gain a failure reason and a `duration_ms`, and server-side
  DB/bridge lifecycle timing is recorded.
- **Multi-tenancy phase 1 — tenant isolation enforced in the database.** Every
  request and every unit of background work now binds a tenant onto its session,
  the schema is scoped to a tenant, and row-level security enforces the boundary
  under a restricted database role whose only exemption is the tenant-resolution
  lookups. Tenant admin is split from the deployment-operator capability, and a
  session with several memberships can select which tenant it acts as.
- **Distributed messaging-install protocol.** A collaboration app can be
  installed into a workspace and later ended through a first-class lifecycle
  (`messaging_installs`, install/end routes, and the tenant-routing lookup),
  inbound platform events are routed to the installing tenant and handled exactly
  once, and `MESSAGING_PUBLIC_URL` is configurable separately from the gateway's
  public origin.
- **Workspaces, invitations and members.** Gateway routes to manage a workspace,
  its invitations and its members, backed by an invitations table and the lookup
  that resolves an invitation to a tenant.
- **Datadog observability (#491).** OpenTelemetry metrics, a liveness/readiness
  split (only the database gates readiness), log export, and a shipped Datadog
  dashboard and monitor set. Tracing is not yet wired.
- **Product-usage telemetry for switch-core (#487).**
- **Template registry (#421)** — server-side storage and API for room templates.
- Index on `rooms.group_id` (#404).

#### Fixed
- Removing a bridge or agent now deletes its clients and their room memberships
  in one transaction, so client rows are no longer orphaned when a client had
  ever joined a room (#525, CHOO-1492).
- Removing an agent from a room no longer stops message delivery to the rest of
  the room (#412).
- A failed bridge read is no longer mistaken for an empty bridge list (#515).
- The gateway refuses to delete a bridge an install created, and refuses to
  remove a member who still owns agents in the workspace.
- The gateway requires `GATEWAY_OIDC_SCOPES` to include `openid` and no longer
  500s on a userinfo hiccup (#418).
- Migration lock waits are bounded, and the deploy job runs through boot's path.
- A log context token is never restored in a context that did not create it
  (#428).
- Dependency: `pyjwt` 2.12.1 → 2.13.0 (#508).

#### Security
- Room message bodies are delivered to an agent inside `BEGIN`/`END SWITCH
  MESSAGE` markers carrying a per-message nonce. Any room participant writes the
  body, and it previously sat as plain text directly under the `[Switch] …
  addressed you …` header, so it could spell out a convincing header of its own
  — or its own trailing `read_context` notice — and be read as something Switch
  said. The nonce cannot be predicted, so the frame cannot be closed early or
  reopened; sender display names are collapsed to a single line for the same
  reason (#527).

### [0.26.0] - 2026-09-09

#### Added
- **Multi-tenancy groundwork (phase 0).** Tenant scoping across the backend, and
  the tenant id plus request context are now stamped on every log line.
- **Typed `params` block in rooms YAML** with `{var}` interpolation, so room
  definitions can be parameterised (#402).
- **An agent can read any room it is a member of without connecting to it**
  (CHOO-2628) — a new agent operation. (Reaches agents once the runtime and
  connector plugins that expose it are released; the server side ships here.)
- Users can change their own password in the gateway (#323).

#### Fixed
- **OIDC account linking hardened.** A verified OIDC identity is linked to its
  account by email; multi-issuer and null-issuer collisions are handled rather
  than guessed, duplicate emails no longer resolve silently, legacy identities
  are backfilled and matched case-insensitively, and the race is retried with
  savepoints (CHOO-2624).
- **Agent bootstrap-key and registration hardening** — resilient bootstrap-key
  seeding across admin changes and legacy migrations, retired key hashes are
  revoked and keys retired rather than deleted, a config fault is no longer
  misreported as a bad token, and the deployment-wide registration token is
  scoped to a non-admin owner (CHOO-2624).
- A Postgres server that fails over without closing the connection is now
  noticed by the notify listener (CHOO-2622).
- The setup job stays authenticated to the gateway (CHOO-2622); Helm applies the
  secret and CA bundle before the migration that needs them.

### [0.25.0] - 2026-09-06

#### Added
- `GATEWAY_OIDC_REQUIRE_EMAIL_VERIFIED` (default true) makes the OIDC
  `email_verified` check configurable, so a deployment whose IdP addresses are
  authoritative (e.g. Okta directory-provisioned users that never report the
  claim as true) can opt out. The relaxed check logs a warning on every login
  naming the claim value, so it is never silent (#387).

#### Removed
- **Matrix is gone.** Following the 0.24.0 move to a Postgres message store,
  switch-core no longer runs or talks to a Matrix homeserver: the Tuwunel
  service, the `matrix-nio` dependency, and all `MATRIX_*` configuration are
  removed, and the Helm chart drops the tuwunel deployment, service and PVC. The
  standalone compose no longer ships a Tuwunel service. Ships a migration
  (`drop_matrix_columns`) that drops the now-unused Matrix columns (#380).

#### Changed
- **`stack-compose` contract → speaks 2** (accepts 1). The published standalone
  compose no longer carries the `tuwunel` service or the `MATRIX_*` environment
  variables; Switch Console's local-server mode drives the new shape (#380).

### [0.24.1] - 2026-09-06

#### Changed
- The one-time history backfill now carries a bounded amount of each room's
  history — 50 messages per room, newest first, instead of walking every room
  to its start (an unbounded migration that could never finish on a busy,
  long-lived channel and ran at boot with switch-core waiting on it). Override
  with `--messages-per-room` (`0` restores the old full walk). A capped room is
  marked backfilled and reported as `capped`, not `incomplete` (#379).

### [0.24.0] - 2026-09-06

#### Security
- Mattermost connections verify TLS by default; disabling it is now an explicit
  opt-in (#294).
- OIDC logins are bound to the identity provider's `(iss, sub)` pair rather than
  email, so a changed or reused email address can no longer take over an account
  (#291).
- Room roster changes are gated on room membership, not on a resource's
  write-visibility (#292).
- Room-scoped resource endpoints now require access to the room (#293).
- Agent registration and re-registration are confined to the owner's tenant, and
  re-registration cannot overwrite an agent owned by someone else (#290).

#### Changed
- **Internal message transport moved to Postgres `LISTEN`/`NOTIFY`.** The
  message/notify path and event cursors are served from Postgres instead of
  Matrix, which is kept alongside for now. Ships a database migration
  (`message_notify_and_cursors`) (#363).

#### Added
- Agents render under their human display name on every collaboration bridge,
  defused so an agent still never sees its own echo (#330).

#### Fixed
- `!command` now resolves `@mentions` and runs code-wrapped commands, matching
  `/command` behaviour — both had broken once agents gained autocomplete user
  groups (#313).

### [0.23.0] - 2026-09-03

#### Performance
- **Matrix I/O no longer runs inside a database transaction.**
  `add_agents_to_room`, `remove_agents_from_room` and `delete_room` each held a
  connection-pool slot open across a fan-out of Matrix invites/kicks (up to 10s
  per call), a major contributor to pool exhaustion under load. The three now
  read short, commit, then do the Matrix work holding nothing — ordered so
  Matrix membership can never exceed what the database records (a crash leaves
  an under-privileged, repairable agent, never one silently reading a room
  Switch has no record of) (#354).
- **Per-client sync-cursor writes are staggered.** With one Matrix client per
  participant (hundreds in a single process) and the throttle interval equal to
  the sync long-poll, every client persisted its cursor in the same instant on
  an idle instance — a periodic burst of concurrent one-row transactions that
  starved the pool and cost heartbeats their connection. A sync that carried
  nothing durable no longer earns a write, and the writes that remain no longer
  align (#357).

#### Changed
- On the collaboration bridges, a turn that ends on an error now renders as the
  stall it is — the reason is shown as why the turn stopped, not streamed as an
  in-progress step under a spinner (#356).

### [0.22.1] - 2026-09-02

#### Performance
- **Agent Bridge no longer holds a database connection while doing other
  work.** Under load the connection pool could be exhausted by slots checked
  out and left idle in transaction, which surfaced as `QueuePool limit ...
  connection timed out` and, because heartbeats share the same pool, as
  fleet-wide agent loss. Three fixes: a request never takes a second pool
  checkout while holding one (targeted messages to owner-only agents were the
  common trigger); the message path collapses six checkouts to one on an
  internal room and two on a bridged one; and authentication is taken off the
  heartbeat path via a single outer join plus a narrow in-process cache of
  resolved credentials (#351).

#### Added
- New operator settings for the above: `AGENT_AUTH_CACHE_TTL_SECONDS` and
  `AGENT_AUTH_CACHE_MAX_ENTRIES` tune the credential cache (set the TTL to `0`
  to disable it), and the opt-in `DB_IDLE_IN_TRANSACTION_SESSION_TIMEOUT`
  (default off) turns a leaked idle-in-transaction slot into a loud error. All
  three are exposed as Helm chart values (#351).

#### Fixed
- Rejoin the two Alembic migration heads left by the parallel 0.22.0 merges, so
  `alembic upgrade head` is unambiguous again — deploys from main were failing
  on the two heads (#351).

### [0.22.0] - 2026-09-02

#### Added
- Agents can carry an optional human display name, stored on the agent and
  surfaced over the agent protocol (agent detail) and the gateway (#326).
- **User-defined external reference types.** Reference types are no longer a
  closed set of four. Any signed-in user can define one — slug, display name,
  agent-facing instructions, value hint and a read/write visibility pair,
  exactly like a Reference — from the new **Reference types** tab under
  Resources, or over `POST /references/reference-types`. The four built-ins
  (Google Drive, Confluence, GitHub, Jira) stay in code, cannot be edited or
  deleted, and win any slug collision. Agents see the types their owner can
  read, via `list_reference_types`; each entry now also carries `value_hint`
  and `origin` (`builtin` or `user`). A type's visibility gates who may *pick*
  it, never delivery of its instructions for a reference already attached to a
  room — the attachment is the grant.
- **`list_all_references` lets an agent discover references across the whole
  instance.** Until now an agent only saw the references attached to its
  current room. The result is scoped to what the agent's owner may read.
  Three optional filters narrow it — `name_contains`, `type` and `owner_name`
  — and they are ANDed. Each row carries the reference's metadata but never
  its `value`. When the caller is connected to exactly one room, each row also
  reports `attached_to_current_room`. An agent can therefore find a reference
  and attach it in the same turn.

#### Changed
- **A reference value must now carry at least one URL.** An empty `urls` list
  was already rejected, but an absent `urls` key silently validated to an empty
  list and was stored. It is now a 400. Existing rows still read fine; the
  failure appears the first time someone saves one — including a no-op save
  from the reference detail page. Find them before upgrading and give each a
  real URL:

  ```sql
  SELECT id, type FROM "references"
  WHERE value->'urls' = '[]'::jsonb OR NOT (value ? 'urls');
  ```
- **`GET /references/reference-types` now requires a session** and returns
  401 without one. It was the last unauthenticated route on the references
  router; the set it returns is per-caller now, so it cannot be answered
  anonymously.

#### Fixed
- Discord: create the room on the first command, not only on the first message
  (#341).
- Deeplinks: replaced the handoff page with a branded two-state design (#339).

#### Performance
- Agent bridge: take the sequential scan off the heartbeat path and size the DB
  pool for it, backed by a new index on `agents.api_key_id` (#344).

### [0.21.1] - 2026-09-01

#### Fixed
- Slack: normalize typed command mentions so commands addressed with a typed
  `@agent` are recognized (#316).
- Slack: resolve agent mentions that crossed a workspace boundary (#327).

### [0.21.0] - 2026-08-25

#### Added
- The gateway's **registration keys** page can now search agent keys, and its
  table fills the page height rather than being capped short (#177).
- Switch's commands appear in Teams' `/` autocomplete picker. The shipped
  manifest moves to schema v1.29 and declares `supportsTargetedMessages` plus a
  second command list with `triggers: ["slash"]`. The two surfaces disagree
  about the slash — the picker prints it and inserts the bare name, while the
  mention menu inserts a title verbatim — so the lists carry the same commands
  spelled for their own surface. A command picked from the picker is sent
  privately to Switch and needs no `@`-mention.

#### Fixed
- A Slack turn triggered by another app's post — a workflow, a scheduled summary
  — is handled as an ordinary request: `bot_id` was read as "nobody asked", so
  the 👀 went on the thread root (which in such a channel need not be a message)
  and Slack answered `message_not_found`. The message that asked is now
  remembered whoever sent it; a mark Slack cannot place is recorded as
  unmarkable rather than retried every progress report; and the warning names
  the message, not just the channel. A workflow-triggered turn still gets the
  status message and mark but no card, since Slack will not open a session
  addressed to an app (#288).
- A Teams message that merely began with a slash is no longer swallowed as a
  command. Pasting `/Users/ada/notes.md` came back "unknown command" instead of
  reaching an agent. `/` is not Switch's prefix — it opens paths, dates and
  fractions — so an unknown `/name` is now read as text. `!` is Switch's own,
  so `!list-agent` still answers that it is a typo.
- An agent no longer answers Switch's own notices. A system message — a
  command's result, "Added X to this room", the guidance shown when someone
  tags the app itself — is output, not a request for a reply, and the marker
  saying so was honoured by the admin client but not by agents. Two ways in: a
  direct room addresses its agent with every message, so running
  `/list-agents` in a 1:1 chat had the agent start a session to respond to its
  own roster; and any notice that lists the agents present writes each `@name`,
  which tagged all of them. Such a message now arrives as ordinary unaddressed
  context on every platform.

#### Added
- `just teams-app-package` builds the Teams app package an operator uploads.
  Every route into a tenant wants a `.zip` — the Developer Portal's Import app,
  Upload a custom app, the admin centre — and none of them takes a bare
  `manifest.json`, so the guide's "now zip these three files" was a step people
  had to get right by hand. It also writes the app id into the three places it
  has to match, checks the limits Teams enforces without explaining them, and
  exits non-zero naming any placeholder left in, so a null app id cannot ship
  quietly.

#### Changed
- The shipped Teams app manifest declares `supportsChannelFeatures: tier1`.
  Teams requires it of any manifest at schema v1.25 or later whose bot takes
  the `team` scope and refuses the upload without it — a validator rule, not a
  schema one, so the package validated cleanly against the published schema and
  was still rejected. The package builder now checks the same rule.
- The shipped Teams app manifest moves to schema v1.27. It was written at v1.19
  on the reasoning that older schemas upload most reliably; the tenant we
  actually run on is on v1.27, which settles that better than the reasoning
  did. Nothing is removed between the two and the required fields are
  identical, so it is a version bump rather than a rewrite — and v1.25 raised a
  command list's cap from ten entries to twelve, so the menu gains
  `/list-switch-agents` and `/room-url`.

#### Fixed
- A Teams posts channel no longer fills with *"This message has been deleted."*
  Teams substitutes that for any deleted message and keeps it in the post, so
  an agent's status line — posted, moved as the conversation went on, and
  removed at the end — left one behind per move and per turn. Talking to an
  agent produced a column of them. The status is now posted once, stays where
  it is, and is edited to `✓ Done · <elapsed>` when the turn ends, as it
  already was on Mattermost for the same reason. Threads-layout channels delete
  cleanly and are unchanged.
- An agent addressing a Teams user by name produces a real mention again,
  rather than flat text that notifies nobody. Teams offers a *display* name on
  an inbound activity, and that was taken as the person's handle — so someone
  was filed under `Louis Amaudruz`, space and all, while the matcher that turns
  `@name` back into a mention stops at the first space. It looked for `Louis`,
  the directory held `louis amaudruz`, and the two could never meet: anyone
  whose handle contained a space was permanently unmentionable. A display name
  is now traded for the one-word principal name the directory holds, and the
  matcher recognises the names it knows however many words they run to, so
  people already stored the old way work without being renamed.
- Concurrent writes to a bridge's learned `connection_config` no longer lose
  each other. The Teams bridge records a channel's team the first time it sees
  that channel, each from its own session, so a burst of new channels was a
  burst of read-modify-writes on one JSONB value: measured, eight concurrent
  writes landed two. A dropped entry is exactly the state that makes Graph
  refuse that channel's subscription after the next restart. The row is now
  locked for the update, which also stops the serviceUrl writer clobbering it.
- The Graph notification endpoint compares its `clientState` in constant time.
  It is the only control that authenticates a notification's origin, and a
  plain `!=` on a secret leaks its prefix through timing.
- Repairing a placeholder username costs one lookup per person rather than one
  per message. It runs on every inbound message on every bridge, and the common
  case — a stored name that is already fine — was still opening a session and
  querying.
- A Graph read of a Teams channel that fails is retried later instead of being
  believed forever. The name and layout of a channel are read together and
  cached, and a failure was cached with them — so one blip, or a permission
  granted a minute after the bridge started, left that channel nameless and
  threaded as a posts channel for the life of the process. Learning a channel's
  team now also discards anything read against the previous one, since a read
  made against the wrong team is exactly the read Graph refuses.
- The rejection an inbound Teams activity gets when it is addressed to the
  wrong app id names the audience the token carries — and now reads that back
  out of a signature-verified decode rather than an unverified one. The
  signature had in fact already been checked by the time this ran, so nothing
  was exploitable, but quoting an unverified claim in the message explaining
  why a caller was rejected is a habit worth not having.
- Teams channel capture no longer dies at a restart for any channel outside the
  connection's configured team. A Graph subscription names the team as well as
  the channel, and the team is only ever carried on an inbound activity — held
  in memory it was lost on restart, and those channels fell back to the
  configured team, where Graph answers "Channel is not present in the team".
  Nothing recovered it: refilling the map needs an activity from the channel,
  and without capture Teams delivers only messages mentioning the bot, so
  addressing an agent — the normal way to use the room — never arrived. The
  mapping is now persisted the way the Bot Connector endpoint already was.

#### Added
- Teams accepts `/command` as well as `!command`, and the setup guide carries
  the app-manifest snippet that puts the commands above the compose box. Teams
  has no server-registered slash commands: a manifest command list types the
  text and the bot parses it, so the two prefixes are the same thing by the
  time Switch sees them — but people arriving from Slack try `/` first, and
  until now got nothing.

- The Helm chart can publish and route the Microsoft Teams bridge listener. The
  Teams adapter serves Bot Framework activities and Graph change notifications
  from its own HTTP server on port 3978, separate from the API on 8000, and
  nothing in the chart exposed it — so a Teams bridge could create channels and
  post while receiving nothing back, looking healthy throughout. Set
  `switchCore.teamsBridge.enabled=true` to publish the container and Service
  port, and `switchCore.teamsBridge.ingress.mode` to say how the two callback
  paths are routed: `dedicated` renders a second Ingress carrying only those
  paths on their own host and certificate, so Microsoft can reach them while the
  gateway stays internal; `shared` adds them to the chart's managed Ingress;
  `external` leaves the routing to you (see `samples/ingress.example.yaml`).
  Off by default, because bridges are created at runtime and the chart cannot
  detect one.
- The Teams Ingress supports sitting behind a CDN or reverse proxy: leave its
  `host` empty and TLS off, and it renders a host-less rule that answers
  whatever `Host` arrives. That is the shape needed when the public name belongs
  to something upstream, and it is the only option that needs no domain of your
  own — the setup doc carries the CloudFront recipe, including the two settings
  (forward query strings, do not cache) without which Graph's subscription
  handshake fails. Empty `host` with TLS enabled is still rejected, since a
  host-less rule cannot carry a certificate.
- The chart now refuses to render a Teams bridge that nothing can reach —
  enabled with no routing mode, `shared` without a managed Ingress, or either
  managed mode without a hostname. Publishing the port without a route is the
  silent half-failure the rest of this work exists to prevent, so it is a
  render-time error rather than something found days later.
- `helm test` checks the Teams listener, running Graph's own validation
  handshake against the Service. It proves the listener is bound and the port
  published; it runs in-cluster, so it deliberately does not claim anything
  about public reachability, and says so.
- Post-install notes print the exact `public_base_url` to paste into the bridge,
  and warn when its Ingress has TLS disabled — Graph only calls HTTPS it trusts.
- The Helm chart has a `README.md`, covering which of Switch's three network
  surfaces have to be reachable from where. Only the Teams listener needs the
  public internet; every other bridge connects outbound.
- Registering a bridge that would contend with an existing one for a host
  resource is refused, naming what clashed. Teams is the case that has one: its
  inbound listener needs a TCP port, and a second bridge on the same port failed
  to bind inside a background task, was dropped from the running set, and never
  retried — surfacing much later as `Bridge not running: <id>` with no stated
  cause. Adapters declare this by implementing `exclusive_resource`; those that
  only dial out declare nothing and are unaffected. The same check runs at
  startup, so rows predating it get a clear error instead of a bind failure.
- Bridge credentials are verified before a bridge is saved. Adapters start in a
  background task whose exceptions are logged and swallowed, so credentials that
  the platform rejects used to be stored, reported as success, and surface hours
  later as an unrelated-looking failure. Registering a Teams bridge now asks
  Azure for both tokens it will need first, and a refusal comes back as a 400
  carrying Microsoft's own explanation — which names the mistake outright,
  including the client secret **value** vs secret **ID** mix-up. Adapters opt in
  by implementing `verify_credentials`; the default still accepts anything,
  because an adapter that cannot check cheaply should not pretend to.

#### Changed
- A Teams bridge is five fields instead of nine. The `clientState` shared secret
  and the Graph encryption certificate, public key and private key are generated
  when the bridge is created rather than asked for: they are values the operator
  invents rather than gets from Microsoft, and asking meant an invented secret,
  an `openssl` invocation, and three PEM fields whose only symptom when pasted
  wrong is channel capture that silently never decrypts. Supplying your own
  through the API still wins, all three or none. Existing bridges are untouched,
  including any left without encryption material.
- The Teams Graph private key is no longer typed into a plaintext form field.
  The gateway decides which inputs to mask by matching the field name against
  `token|password|secret|api_key`, which `encryption_private_key` does not match;
  generating it removes the field from the form entirely.
- `docs/bridges/TEAMS_SETUP.md` rewritten. It now walks through Azure setup
  value by value and says where each one comes from, documents the deployment
  and public-ingress requirements (previously absent), and adds verification and
  troubleshooting sections keyed to the errors these failures actually produce —
  starting with the client secret **value** vs secret **ID** mix-up, which
  surfaces only as an opaque `AADSTS7000215` at the first Graph call.

#### Fixed
- Following an "Open in Switch Console" link no longer strands the browser tab.
  The gateway answered the click with a bare `302` to the `switchdash://`
  deeplink; the browser hands that to the desktop app without loading a page,
  so the tab kept whatever it last rendered — on Teams, Defender's Safe Links
  interstitial, still saying "Verifying link . . ." after Switch Console had
  opened, which reads as a link that hung. It now serves a page that opens the
  app, tries to close itself, and — since browsers only let a script close a
  window a script opened — otherwise says the handover worked and the tab can
  be closed.
- A Graph permission granted while the bridge is running takes effect on the
  next call instead of within the hour. An app's roles are stamped into its
  access token when it is issued, so consent granted afterwards is invisible
  for the token's lifetime — Graph keeps answering `Authorization_RequestDenied`
  on a permission the operator can see plainly granted in Azure, which sends
  them back to look at it again. A `401` or `403` from Graph now discards the
  cached token and retries once with a fresh one. Once, and only when the token
  was old enough to have missed the grant, so a genuine denial costs one extra
  round trip rather than looping.
- A person recorded under a Teams id gets their name back on their next
  message. Switch files someone under the name it is first given, and Teams
  often gives none — a 1:1 activity carries no sender name — so its own id went
  in and then read as that person's name in room titles, on their Matrix
  account and in every agent reply addressing them. Resolving names properly
  helped only people met afterwards; this repairs the records already written,
  without a migration. One-way by design: an id becomes a name, never the
  reverse, and one name never replaces another.
- A Teams channel with no name in its activity is looked up in Graph rather
  than falling back to its id, so an auto-created room is called something a
  person recognises instead of `19:7641f9de326b4…`. Cached, including the
  "asked and could not say" case.
- An agent's first message in a Teams channel opens a post and everything it
  says next joins that post. It used to open a fresh one each time, so an agent
  introducing itself produced a column of one-line posts rather than a
  conversation.
- An agent answering in a Teams channel replies inside the post it was asked
  in. A channel is a list of posts rather than a stream, so posting at the root
  opens a new conversation — the question sat in one post and the answer
  appeared as a fresh one below it. A reply that names no thread now goes to
  the post the bridge last saw that channel speak in. Per channel, so two
  conversations at once in the same channel can still cross; Teams offers no
  better signal on an untied reply, and the wrong post beats a new one every
  time. Chats and group chats are unaffected.
- Teams messages are rendered for Teams. Shared bridge code emitted Slack's
  `<@id>` mention form on every platform, so a Teams user was told they had
  tagged `<@28:11111111-…>`; an `@name` was inert text, because Teams needs
  `<at>` markup *and* a matching entity and the adapter emitted neither, so an
  agent could never notify its owner; and single line breaks vanished, because
  an Adaptive Card text block follows Markdown in treating one newline as
  whitespace. Outbound bodies were also being rendered twice — callers of
  `send_message` render first by contract, and Slack and Teams rendered again,
  which Slack's real conversion has been quietly suffering.
- A Teams sender with no name attached is looked up rather than filed under
  their id. Teams omits the sender's name from some activities — 1:1 chats
  especially — and the raw `29:…` id became that person's name in the room
  title, on their Matrix account and in every reply addressing them. The
  directory and the message paths now also agree on one handle (the local part
  of the principal name) instead of storing a principal name from one and a
  display name from the other. Existing records keep the name they were
  created with.
- Directory search matches on user principal name, so confirming a claim finds
  the person who was just picked from the list. It searched display name and
  mail only, then re-searched by principal name to confirm — a 404 for anyone
  whose mail differs from their UPN or who has none. `User.ReadBasic.All` is
  also now documented; without it the search fails and nobody can link an
  account at all.
- The "Open in Switch Console" link no longer renders as empty brackets on
  Teams. Teams strips a link whose scheme is not http(s) — label included —
  and the console deeplink is `switchdash://`. Teams now declares that, so the
  URL is rewritten to the gateway redirect as it already was for Discord and
  Telegram, and a deployment missing `GATEWAY_PUBLIC_URL` is told at startup.
- Adding a room to a bridge no longer answers `500` when the platform refuses
  to create the channel. Graph says exactly what is wrong — which permission is
  missing, which value it will not take — and that sentence went to the log
  while the operator got an unhandled exception. Platform refusals are now
  `BridgeOperationError`, the counterpart to `BridgeCredentialError` for
  everything after the credentials are accepted, and room creation returns a
  `502` quoting the platform. Registering a bridge only proves it will issue a
  token, so this class of failure always surfaces after setup has reported
  success. Only the Teams adapter raises it so far.
- A Teams channel subscription that fails is retried instead of leaving capture
  dead until someone restarts the process. Graph validates a notification URL
  by calling it, and the bridge asks for its subscriptions seconds after
  binding its port — behind a load balancer that is precisely when nothing
  answers yet, so the first attempt after *every* restart was refused and the
  restart that broke capture was also the only thing that could fix it. The
  retry backs off to a few minutes and says so when capture recovers; repeats
  of an unchanged failure are quiet, but a change of reason is not.
- Binding a room to a collaboration channel that already exists now establishes
  message capture for it. Capture was only ever set up as a side effect of
  *creating* a channel, so a room pointed at an existing one — on creation, on
  linking a bridge to an internal room, or on moving a room between bridges —
  heard nothing but the messages that @mentioned it. Invisible on bridges whose
  capture is one bridge-wide stream, and on Teams it survived only until the
  next restart happened to reconcile it.
- A Teams activity rejected for the wrong audience says which audience it
  carried and which one the bridge expects. The rejection is almost always the
  Azure Bot resource and the registered app registration having different app
  ids, and the message it replaced — `Audience doesn't match` — named neither,
  so the one fact needed to fix it was the one fact not logged.

### [0.20.0] - 2026-08-24

#### Added
- Each agent gets a mentionable **Discord role**, so its `@name` autocompletes
  in the composer and arrives as a real pill rather than plain text that only
  looks like one. The roles are minted empty and permissionless — mentioning one
  notifies nobody — and an inbound `<@&…>` resolves back to the agent's name
  before the addressing layer sees it. A Discord role carries no metadata, so an
  agent's role is the one named exactly after it: a role made by hand is adopted
  rather than duplicated, and one that has members is never deleted. Off with
  `agent_roles: false`, and it turns itself off, saying why, on a server missing
  Manage Roles or at Discord's 250-role cap (CHOO-2316).
- Discord puts **👀 on the message an agent is answering** for as long as its
  turn lasts. The posted status says an agent is busy; the reaction is what says
  which message it is busy with, and an agent answering two people at once marks
  both and clears both together. Needs the bot's Add Reactions permission;
  without it the bridge warns and posts no reaction rather than faking one
  (CHOO-2316).

#### Fixed
- A Discord command argument naming someone picked from the composer's `@` menu
  is resolved to their name instead of being refused. Both the slash and typed
  `!` forms branch off before the translation an ordinary message gets, so an
  agent or person chosen from the menu arrived as raw `<@&…>` / `<@…>` markup
  and was rejected as "not a single name" — quoting a string the invoker never
  typed. Newly reachable because an agent's name now autocompletes, but the
  typed form was wrong before that too (CHOO-2316).
- Disconnecting a messaging app no longer fails with a 500 when a room member
  has already left. Deleting a bridge kicks every client of every room it had,
  and one that had already left answered a 403; "already not a member" is now
  treated as done, while every other failure — permission denials included —
  still raises (CHOO-2344).
- An addressed **auto-session agent that is offline** now asks its **owner** to
  open Switch Console — the person who can actually bring it online — instead of
  telling the whole room to run a terminal command. The reply threads off the
  triggering message, names the asker as the reason (dropped when they are the
  owner), and the connect command names the agent it was generated for, so a
  directory holding several agents answers `select_agent` on its own (CHOO-2344).

### [0.19.0] - 2026-08-22

#### Added
- Telegram marks the message an agent is working on with **👀**, and clears it
  when the turn ends — in groups, channels and 1:1 chats alike, with no
  administrator rights needed. Outside forum topics Telegram has no threads, so
  the mark goes on the last thing a person said, which is what the agent is
  answering. A chat with reactions switched off loses the mark, not the turn
  (CHOO-2314).
- Telegram setup docs now spell out that BotFather shows the bot token **once**,
  and what to do if it was not saved (CHOO-2314).

#### Known limitations
- **Telegram cannot autocomplete an agent's name.** Slack's per-agent user
  groups have no Telegram equivalent: `@` autocomplete offers only real chat
  members, there is no user-group concept, and every agent posts through one
  bot. Real per-agent autocomplete would need a Telegram bot account per agent
  (CHOO-2314).
- Mattermost marks the message an agent is working on with **👀**, added when the
  turn opens and removed when it ends. Inside a thread the mark goes on the
  reply that asked rather than the root it hangs off, and an agent handling two
  messages at once clears both together instead of leaving the first marked for
  good. The reaction is added by the agent's own bot, so two agents on one
  message read as two marks naming who is on it. Documented alongside it:
  Mattermost has no equivalent of Slack's native progress card, and Switch does
  not approximate one (CHOO-2317).
#### Changed
- The gateway's **Docs** button opens the published documentation at
  `docs.flintai.dev` rather than the GitHub repository (CHOO-2313).

#### Fixed
- Slack's native agent-session card could vanish from a workspace and never come
  back until the pod was replaced. A burst of Slack rate limits was being counted
  as the app being unfit to host sessions and tripped the permanent give-up after
  three in a row; throttling now makes the bridge stand down for the `Retry-After`
  Slack sent rather than counting against it, and a give-up over an unrecognised
  error expires after ten minutes instead of lasting the life of the process
  (#276).
- A stale or hand-deleted Slack agent card no longer turns cards off for the
  whole workspace. A status update arriving just after a card is torn down — or a
  user deleting the card by hand — wrote to a message that was gone, and three in
  a row tripped the same permanent give-up. Such a card is now forgotten: the
  turn falls back to the posted status message and the next turn opens a fresh
  card. A step that failed to land is also no longer recorded as the card's
  current step (#283).

### [0.18.0] - 2026-08-21

#### Added
- Each agent gets a Slack **user group**, so its `@name` autocompletes in the
  composer and arrives as a structured mention rather than plain text that only
  looks like one. A single app still fronts every agent; the groups are minted
  empty (mentioning one notifies nobody) and exist only to be mentionable.
  Inbound, a `<!subteam^…>` mention resolves back to the agent's name before the
  addressing layer sees it — including a name folded into a legal handle — and
  outbound mentions render as the same pill. Slack owns the objects, so the
  id↔name maps are rebuilt by reading them back, and only groups carrying
  Switch's marker are adopted (CHOO-2277).
- An agent's turn is mirrored onto **Slack's native agent-session status** — the
  streamed "in progress / complete" indicator Slack renders for an app — pinned
  to the message being worked on. It needs the app's `assistant:write` scope;
  without it the bridge says so rather than failing silently (CHOO-2277).

### [0.17.3] - 2026-08-19

#### Fixed
- The Mattermost bridge now bridges the channels a new bot is already a member
  of. A bot's websocket opens only after Mattermost has added it to the team's
  default channels, so it never witnessed its own joins — the first agent on an
  instance bridged nothing, and creating a second adopted Town Square and
  Off-Topic late and attributed to the wrong action. Current membership is now
  reconciled on connect rather than relying on live join broadcasts alone
  (CHOO-2203).

### [0.17.2] - 2026-08-18

#### Fixed

- The collaboration-bridge runtime status is delivered where the reply is. When
  an agent was addressed at channel level its reply opened a thread on the
  triggering message while the status line stayed at the channel root, so the
  two landed in different places. Adapters can now opt into anchoring the status
  on the triggering message; Mattermost takes it — where a thread is a side
  panel, a status left at the root is the one nobody opens. The typing indicator
  is reported against the trigger's actual location (channel vs thread) rather
  than the status's, so it shows where the person who addressed the agent is
  watching (CHOO-2173).

### [0.17.1] - 2026-08-16

#### Fixed

- Agent avatars no longer show a bright square on Slack's dark message list. A
  generated avatar is a transparent DiceBear PNG and Slack composites it onto
  white; newly generated icon URLs now name Slack's resting dark surface as the
  background instead. Only newly generated URLs change — an icon already stored
  keeps its URL (#239).

### [0.17.0] - 2026-08-16

#### Added

- Agents can carry a custom icon. Switch stores a per-agent `icon_url` — a link,
  never image bytes — accepted at registration and set, changed or cleared
  through a dedicated `set_agent_icon` operation and `PUT /agents/{id}/icon`; it
  is reported on the agent summary and detail. The Mattermost bridge fetches the
  icon and re-uploads it as the bot avatar. Because Switch itself dereferences
  the URL, it is validated to an absolute `https` address with no embedded
  credentials and refused when it names a local, private, loopback or
  link-local host (CHOO-2171).

#### Fixed

- An agent joining a room greets it again. The greeting fires when an agent
  notices its own arrival, and since 0.9.0 it never did: auto-accepting the
  invite began recording the room as joined a moment before the join arrived
  over sync, so the arrival was read as one already handled. Every room an
  agent is invited to went ungreeted, on every connection, regardless of the
  per-connection greeting toggle. Whether the arrival has been announced is now
  tracked separately from membership, which the bridge needs recorded as early
  as possible. Departing a room resets it, so being added back greets again.
- `just test-integration` runs again. Its wiring had drifted behind
  `RoomService`, `ProtocolService` and `AgentClient`, so every test errored
  during setup — unnoticed, because the suite is excluded from the default run
  and from CI. It is the suite that would have caught the greeting regression.
- The bundled-stack **setup image** links the seeded Mattermost admin to its
  owner, so a freshly seeded managed deployment comes up already knowing which
  chat account the owner is — owner-only addressing then works without the owner
  linking an account by hand first (CHOO-2172).

### [0.16.0] - 2026-08-15

#### Added

- A Switch user can claim their messaging-app account as their own, linking a
  Slack / Mattermost / Teams / Discord identity to their Switch login
  (`external_user_claims`). Claiming searches the platform's own user
  directory, so someone can be recognised before they have ever posted —
  previously Switch only learned of a person when they first spoke, which left
  a freshly connected workspace with nobody to pick. Each platform is searched
  in its own way: Slack filters a paged listing, Mattermost and Discord have
  server-side search, and Teams queries the directory through Graph. Telegram
  has no directory a bot may search at all, so there the list falls back to the
  accounts Switch has already seen and says why it is narrower — a smaller
  answer rather than a refusal, since refusing would leave owner-only
  addressing unusable on the platform for people Switch already knows. Claims
  are not exclusive: several Switch users may claim the same account, so nobody
  can keep the real person from being recognised by claiming it first
  (CHOO-2137).
- An addressing rule can name the agent's **owner**, or **any agent that owner
  runs**, rather than a list of identities. Both resolve when the message
  arrives, so they survive connecting a new workspace, recreating a bridge,
  registering another agent, or the agent changing hands. The second is what
  lets one person's manager agent keep dispatching their own workers under an
  owner-scoped policy — that is the owner acting through a program, where
  someone else's agent is not (CHOO-2137).
- `GET /agents` reports each agent's `addressing_policy`, which until now was
  only on `GET /agents/{id}`. So "which of these agents answers only its owner"
  is one list read rather than a read per agent — the shape a client needs to
  ask that at all, instead of a request storm (CHOO-2137).

#### Changed

- A messaging app declares **whether its user directory can be searched**
  (`directory_search_supported`, beside `channel_creation_supported`). False
  for Telegram, where a bot can only name people who have messaged it. Read
  from the adapter class, so it is answerable before a connection of that type
  exists — which is when a client has to decide whether asking someone to pick
  themselves out of a directory is a question worth putting (CHOO-2137).
- **Disconnecting a messaging app now removes the identities Switch made for
  it** — the app's own Matrix client and the puppet behind every person Switch
  saw on it. They were left behind, and the app's own client is not merely
  untidy: its Matrix name was derived from the app's type and display name, so
  disconnecting an app and connecting one named the same failed outright on the
  leftover (`duplicate key value violates unique constraint
  "clients_matrix_user_id_key"`). The name now carries a random tail as well,
  because deleting the row is necessary but not sufficient: the homeserver has
  no call for removing an account, so the old Matrix user is still there, and
  adopting it would mean logging in with a password Switch no longer holds —
  shared-secret registration reports an existing user as success without
  applying the new one, which reads as a working connection that can never
  connect. Abandoned homeserver accounts are logged on removal rather than
  passed over in silence (CHOO-2137).
- **An agent pings its owner, not a handle typed into its config.** The
  per-agent `notify_user` option is gone; who to @-mention when an agent needs
  input is now the agent's owner, resolved through the messaging account that
  person has claimed on the platform the room is bridged to. A handle only ever
  means something on one platform — the same person is one name on Slack and
  another on Telegram — so a single configured string was at best right in one
  room, and on Discord and Teams it went out as plain text that notified nobody
  while looking like it had. An agent with no owner, or an owner who has linked
  no account there, now **says so in the nudge** instead of posting a line with
  the mention silently missing: a ping that reaches no one and an agent that
  never asked look identical otherwise. Existing `notify_user` values are
  ignored rather than migrated, and drop out of an agent's options the next
  time they are written (CHOO-2137).
- **Newly created agents are owner-only by default**: only their owner may
  address them, from any room, and no agent unless the owner says so. The
  default is applied where every registration path converges, so it holds
  for Switch Console, the gateway, the agent bridge, the configure skill and
  bulk subagent registration alike. Existing agents are left open — the default
  is not applied retroactively, since that would mute every agent whose owner
  has not yet claimed an identity. Server-side connector agents opt out: they
  are services a deployment offers everyone, not one person's assistant
  (CHOO-2137).
- In-room commands are subject to the addressing policy, not just messages —
  `!reset`, `!interrupt` and `!compact` drive an agent as surely as a mention
  does, and previously reached a restricted agent from anyone in the room. A
  command naming the agent draws the same one-line refusal; a room-wide command
  is declined quietly rather than producing a refusal from every restricted
  agent present (CHOO-2137).
- `send_targeted_message` reports a target whose policy forbids the sender as
  `not_permitted`, rather than as "live" for a message that will never move it.
  The message is still sent and the target still declines it in the room: a
  refusal belongs where the request was made, not only in the sender's account
  of it, and the same request should not succeed or fail depending on which
  tool carried it — a plain `@name` was never blocked. `delegate_task` remains
  the exception and fails at the sender, because a task is a row somebody is
  expected to work rather than something a room can decline (CHOO-2137).
- An agent that refuses a sender because its owner cannot be identified says
  so, and points at linking the account in Switch Console — rather than giving
  the owner the generic refusal from their own agent (CHOO-2137).

### [0.15.0] - 2026-08-14

#### Added
- Telegram collaboration bridge, at parity with Slack, Mattermost and Discord
  (CHOO-1686). A single bot backs every agent — Telegram has no per-message
  identity override — so an agent is named at the head of its messages, beside a
  stable colour derived from that name, which is the closest thing to a
  per-agent avatar Telegram allows. Inbound arrives by long polling, so no
  public ingress is needed. Chats cannot be created by a bot, so a Telegram
  connection declares that up front and rooms are provisioned when the bot is
  added to a chat. Multi-file messages post as a
  single album, and outbound Markdown is converted to Telegram's HTML subset
  rather than its stricter MarkdownV2. See `docs/bridges/TELEGRAM_SETUP.md`.
- One-click install links for a bridge, offered on the operator dashboard and
  built by the adapter (`install_links`); empty for platforms installed through
  their own admin UI. Telegram supplies one, for groups: pick the group, confirm,
  done. It asks for **no permissions at all** — a bot posts and deletes its own
  messages in a group as an ordinary member — so adding the bot no longer means
  promoting it by hand. Setting a Telegram bridge up is now one BotFather setting
  (Group Privacy off, once per bot, before the bot is added anywhere) and then a
  link per group. Channels are added from their Administrators screen, and get no
  link: that would need Telegram's `admin=` parameter, which not every client
  implements, and the ones that do not open a chat with the bot instead — a link
  that works for some people is worse than a documented step that works for all
  of them. The dashboard's **Add to a chat** dialog says so: alongside the links,
  a bridge can supply an `install_note` naming the chats no link reaches and the
  route they take instead, so a missing button is never all the operator sees.
- A bridged chat is told what the bridge can see in it, and told again whenever
  that changes — so promoting the bot confirms itself and retracts the earlier
  warning, and a demotion does not pass unmentioned. Visibility is settled per
  chat rather than inferred from the bot's global privacy setting, which is what
  made an administrator bot report a fault it did not have. A chat the bridge can
  only see mentions in — no admin, privacy mode on — is a supported way to run
  and is disclosed as one: a notice in the chat, and a warning naming each such
  chat at startup. Where the answer rests on the global setting rather than on
  admin status it is taken on trust and logged as such: Telegram reads that
  setting when the bot joins and no API call reports which value a given chat
  got, so a bot that predates the change is still filtered and only a re-add or a
  promotion fixes it.

- Whether a messaging-app connection may create channels is now declared rather
  than discovered by failing, in two parts: what the platform can do at all
  (Telegram cannot — the Bot API has no call for it) and what an operator
  permits this connection to do, set when the app is registered and changeable
  afterwards. The second can only narrow the first. A deployment can therefore
  withhold channel creation from Slack or Teams as well, for a bot that holds no
  such permission or an organisation that would rather channels were made by
  people. The answer reaches everyone who acts on it: the room forms in the
  dashboard and Switch Console stop offering the option and say which reason
  applies, `list_bridges` carries `can_create_channels` so an agent can choose a
  bridge that works, and a refused create is a `400` naming what to do instead.

#### Fixed
- Creating a room on a bridge that cannot make channels returned "Internal
  Server Error". The adapter's explanation — make the chat on the platform, add
  the app, Switch adopts it — was thrown away at four of the six doors into room
  creation, because `NotImplementedError` subclasses `RuntimeError` and every
  caller catches only `ValueError`. It is now a `ValueError` subclass, so the
  message survives to the caller as a 4xx. Opening a DM is governed the same way.
- Telegram admin notices reached the chat as Markdown source, `**` and backticks
  included. They are written in Switch Markdown like every other body but were
  handed to the API without the conversion, and everything goes out with
  parse_mode HTML. Two notices were also written with single-asterisk emphasis,
  which no platform's converter recognises — Slack bolded them by accident and
  Telegram italicised them.
- The "Open in Switch Console" link on Telegram no longer disappears, and can no
  longer take its message with it. It is a `switchdash://` URL and Telegram
  renders only `http(s)`/`tg:`: the client dropped the link and kept the label,
  or the API rejected the whole message. An unsupported scheme is now posted as
  tap-to-copy text, and the bridge warns at startup when a platform that only
  renders web links is running without `GATEWAY_PUBLIC_URL` — which is what
  makes the link real, in the Telegram app and on Telegram Web alike.
- A Telegram message Telegram rejects is retried unformatted whatever the
  reason. The retry only fired when the error contained "parse", so a rejection
  worded any other way — "unsupported URL protocol" among them — lost the entire
  message to a single log line.
- A Telegram command that needs an argument is usable from the `/` menu.
  Telegram sends a command the instant it is tapped, with no chance to type one
  and no way for a bot to declare that one is wanted, so `/invite_agent` always
  arrived bare — and answering with its usage line left retyping the whole
  command by hand as the only way through, which is what the menu was for. The
  bot now asks for what is missing, with Telegram's own reply prompt so the
  composer opens ready, and runs the command when you answer. Giving the
  argument up front skips it; the prompt is one-shot, so talk that continues
  under it stays ordinary chat.
- The no-agents notice advertises `/invite_agent` on Telegram, the only spelling
  Telegram will register and therefore the only one its command menu offers. It
  named the hyphenated form, which the client will not autocomplete. All three
  forms are now listed.
- The Telegram brand icon renders correctly in Switch Console's dark theme. The
  plane was a hole punched through the disc rather than a white shape, so it
  showed the background through it and came out black.
- Bridge row action icons line up down the column again. A row carries one icon
  or two depending on whether its platform offers an install link, and the pair
  was not anchored to the same edge as the single, so the delete buttons sat at
  different positions on different rows.
- Telegram links are built from the username the Bot API reports rather than the
  one in the bridge's config. A configured name that is not the bot's resolves to
  whichever account does own it, so every link opened a chat with a stranger —
  and the mismatch was already detected and then ignored, with the wrong value
  used anyway. The bot's own name wins and the correction is logged.
- The "add to a Telegram group" link is withheld from a bot BotFather has barred
  from groups. Telegram answers such a link by opening a chat with the bot, which
  from the outside is indistinguishable from a link that does nothing; the reason
  is logged with the setting to change instead.
- The group install link no longer asks to be an administrator, which made it
  unusable for the groups most people have. Telegram builds that picker from
  groups the person already administers, excluding basic groups — promoting a
  bot in one converts it to a supergroup — so for anyone whose groups are all
  basic it offered nothing to pick and Telegram opened a chat with the bot
  instead, reading as a link that did nothing. Admin was only ever bought for
  the privacy-mode exemption, and turning Group Privacy off in BotFather buys
  the same thing once per bot rather than once per group. Promotion remains
  documented as the repair for a single chat that was added before that setting
  was changed, and the bot asks for it in the chat when it applies.
- A room follows its Telegram chat when the chat is reissued a new id, which
  Telegram does silently whenever a group becomes a supergroup. The room was
  left bound to the old id, so nothing anyone typed reached Switch again while
  sends kept working — Telegram forwards those — leaving a bridge that looked
  alive and was deaf. Adapters now report the change (`CollaborationAdapter`
  gains `set_channel_migration_handler`) and the room is re-pointed, or the
  refusal is logged with the id to re-point it at by hand.

### [0.14.0] - 2026-08-14

#### Added

- `opencode` is a registerable known agent type, alongside `claude-code` and
  `codex`. It carries its own option set — auto-session, working directory and
  notify-user — rather than borrowing another type's, and the start-session
  command it shows in a room passes the prompt as a flag, since OpenCode reads
  its first positional argument as a directory to open.

#### Fixed

- The OpenCode server-side connector no longer hangs when the OpenCode server
  raises a tool permission request. The connector's event loop ignored
  `permission.updated`, so no reply was ever sent, the session never went idle,
  and the response stream blocked forever. Permission requests are now answered
  automatically — this connector reports tool calls after the fact and performs
  no pre-invocation mediation, so there is nothing for a prompt to gate.
- The Mattermost bridge no longer litters a channel with "(message deleted)"
  placeholders while an agent works. Mattermost's web client shows that
  placeholder for any message removed while it is on screen — a permanent
  delete looks no different to it, and no server setting turns it off — so the
  agent's status line is now retired by editing it into a "✓ Done · 2m14s"
  marker rather than being deleted, and it no longer moves down the channel to
  follow the conversation (each move was a delete of its own). The marker
  carries nothing else: it stays in the channel permanently, so it is kept to
  the fact that the turn finished and how long it took.

### [0.13.2] - 2026-08-12

#### Fixed
- `read_context`'s own documentation no longer tells agents to page by passing
  `oldest_timestamp` back as `before`. The first is epoch milliseconds and the
  second is parsed as ISO-8601, so following it raised instead of paging.

### [0.13.1] - 2026-08-11

#### Fixed
- The first message bridged from a channel member is no longer dropped when that
  member's puppet had joined the room in an earlier run (#199). `wait_joined`
  only resolved on a join it observed live, so a puppet already in the room from
  a previous process never satisfied the wait and the send was skipped. It now
  checks current membership up front and returns immediately when the puppet is
  already joined.

### [0.13.0] - 2026-08-10

#### Added
- The Discord collaboration bridge registers native slash commands (`/…`) that
  map onto the same in-room command dispatcher as typed `!` commands, giving
  Discord the interaction surface Slack already had. One
  implementation, two entry points: a slash invocation is reassembled into the
  same positional `@token` string the `!` handlers already parse. Argument shapes
  come from a new shared `Command.args_spec` in the command registry — validated
  up front, so a malformed spec names the offending command and fails in CI
  rather than taking the bridge down at startup — and registration is
  guild-scoped. Requires the `applications.commands` OAuth2 scope: a bot invited
  without it runs but answers only `!`-prefixed commands.

#### Changed
- **Breaking (agent-facing):** `read_context` returns
  `{threads, truncated, oldest_timestamp}` rather than a bare list of thread
  groups, and every entry carries a `kind`. Both connector skills
  are updated.

#### Fixed
- `read_context` seeks to a `before` window via the homeserver's
  `timestamp_to_event` rather than paging over everything newer to reach it,
  and falls back to a scan with its own page budget when the server cannot
  answer. Previously the walk shared the read budget, so a window
  deep in a busy room returned empty however small a `limit` was asked for.
- `read_context` now pages the homeserver instead of reading a single
  `/messages` page, so agents see the whole room rather than the last slice of
  it. `before` pages backwards into older history rather than
  filtering one page, and the response reports `truncated` and
  `oldest_timestamp` so a shortened read can never pass as a complete one. Room
  joins now appear in the timeline as `kind: "room_join"` entries. The
  `GET /agents/{id}/rooms/{id}/history` endpoint, which read the result as a
  flat message list when it has always been thread groups and so returned no
  events at all, is fixed with it.
- Discord no longer silently drops outbound messages over its 2,000-character
  limit. Both send paths caught the 400, logged it, and returned
  `None`, so the message never reached the channel; text is now split on line (or
  word) boundaries, reopening a fenced code block across the break so a torn fence
  doesn't render the remainder as plain text. `help`, at 2,063 characters, had
  been failing to post as `!help` for as long as the command list has been this
  long.
- The "no agents in this channel" notice now gives each platform its own invite
  syntax instead of one Slack-shaped `/invite-agent @agent-name` line.
  Discord names the argument as a field (`/invite-agent agent:agent-name`), and
  Mattermost and Teams — which register no slash commands — no longer point at a
  command that does not exist.
- Outbound `@name` mentions on the Slack bridge resolve to real `<@U…>` mentions
  from the `external_users` table, primed at startup and topped up as puppets are
  created. The name→id map was previously filled only as a side effect
  of resolving an inbound sender, so it was empty after every restart and whether
  a person was actually notified depended on whether they happened to have posted
  since — otherwise the mention went out as plain text. Matching is now
  case-insensitive, and app/bot rows, whose `B…` id cannot form a valid user
  mention, are skipped.
- The first message from a channel member the room does not yet know is no longer
  dropped. Provisioning the sender's puppet only *invited* it; the
  join landed asynchronously from the puppet's own sync loop while the triggering
  message was relayed immediately, and a send issued before the join is rejected
  by the homeserver — a failure that was then swallowed.
  `_ensure_user_in_matrix_room` now blocks on a new `ClientBase.wait_joined()`
  (bounded by a 30s timeout) after inviting, and returns `None` rather than
  relaying into a room the sender is not in; inbound relay failures are logged as
  errors instead of silently skipped. This hit app/bot senders every time — they
  key on `bot_id` and are never pre-warmed by a join.

### [0.12.4] - 2026-08-09

#### Added
- Cross-artifact version compatibility, part 1 — every artifact declares what it
  is and what it speaks. `artifacts.yaml` is the one authored
  registry of contract revisions; per-language modules are generated from it and
  CI fails if they are stale or hand-edited. switch-core reads its own release
  version, discloses it and its ranges on authenticated surfaces only (the
  `connection_state` frame, the 409 refusal body, the gateway session response,
  and an authenticated credential-scoped `GET /version`), and records what each
  client declared. **Nothing acts on the declarations yet** — a client that
  declares nothing connects exactly as before.
- The authentication surface is now **frozen**: never versioned, permanently
  backward-compatible, and excluded from `gateway-api`, so a client can always
  authenticate far enough to be told what is wrong.

#### Fixed
- The agent-protocol check no longer defaults a silent client to the server's own
  version. It defaulted to agreement, and since no shipped client ever sent
  `?protocol=`, the check had never once fired. Absent now records as unknown —
  and still connects.
- A protocol refusal names which side is behind. It always said "update the
  Switch agent runtime", which for a client ahead of the server sent the user to
  downgrade the side that was already right.
- The compatibility check is a range overlap rather than exact equality. The two
  numbers are equal today, so nothing changes yet.
- `SWITCH_VERSION` is required by the standalone compose instead of defaulting to
  `latest`, which silently floated the whole stack to whatever had most recently
  been published.
- The Helm chart no longer claims a version it has not been at for months. The
  real one is stamped at package time; the file now says `0.0.0-dev`.
- Refreshed the stale switch-core version in `uv.lock`, which the release
  procedure never re-locked.

#### Security
- Bump core Python dependencies (cryptography, aiohttp, starlette, mcp,
  pydantic-settings, joserfc, python-multipart) to current releases.

### [0.12.3] - 2026-08-07

#### Added
- Collaboration bridges expose a workspace/home deeplink so a client can open
  the messaging app's workspace from the gateway.

#### Security
- Admin-gate every collaboration-bridge write: updating and deleting a bridge
  were ungated, so any authenticated user could toggle agent greetings or delete
  a bridge (which cascades into deleting every room on it) — now admin-only
.

### [0.12.2] - 2026-08-07

#### Changed
- The collaboration-bridge runtime indicator now follows the agent: it moves to
  the foot of the conversation and into the thread the triggering message belongs
  to (instead of staying where the turn opened), and the agent — not the bridge
  watching traffic — decides when it moves (new `anchor_event_id` on the
  runtime-state protocol), so it no longer jumps below a human's message before
  the agent has been handed it.

#### Fixed
- Runtime-indicator robustness: serialise refresh vs repositioning, and don't
  strand the indicator when a turn ends mid-move.
- Discord: delete an agent's messages through the same webhook that posted them
.
- Agent bridge: clamp a resumed cursor to the in-memory buffer head on heartbeat,
  so a connection no longer silently skips events up to a stale cursor after a
  switch-core restart.
- Agent bridge: write the legacy room-binding row only for connectionless
  (MCP-transport) callers, so a connection-backed `connect_to_room` no longer
  leaves an unread, never-cleaned binding row behind.

### [0.12.1] - 2026-08-05

#### Security
- Retire the unauthenticated `/collab` bridge-admin API (#120).
- Re-scan and bump dependency CVEs (#123).
- Local stacks are secure by default: published ports bind to `127.0.0.1`
  (`SWITCH_BIND_ADDR=0.0.0.0` is now an explicit opt-in for network exposure),
  `.env.example` ships every secret blank, and `just init-env` generates strong
  random credentials — no more `admin/admin` reachable on `0.0.0.0` (#122).

#### Fixed
- Enforce one session of an agent per room: `connect_to_room` now refuses with
  HTTP 409 when another session of the same agent already holds the room, and a
  takeover evicts and reports the displaced session — instead of silently
  stranding a session in a room whose events go elsewhere (#109).

### [0.12.0] - 2026-08-04

#### Added
- Codex registered as its own gateway known-agent (connector_type "Codex") with
  a Codex-flavored "no live session" command, instead of falling back to Claude's
  builder (#91).
- `cancel_task` agent operation — a requester can abandon a task it delegated,
  recording the reason and notifying the room; served on both the MCP server and
  the HTTP front door (#79).

#### Changed
- `list_participants` now includes each participant's `status` and `alias` (both
  null when unset) (#79).

### [0.11.0] - 2026-08-03

#### Added
- Agent bridge push transport (design + Stages A & B): a sequenced,
  non-destructive per-agent event buffer plus a push connection with SSE
  delivery (`GET /agents/{id}/events`, one `POST /connection/beat` for liveness
  and cursor), replacing long-poll's destroy-on-read queue; presence becomes a
  union of heartbeat and live connection, and connection status is derived from
  what a connection observes rather than a declared `connection_model`. Backward
  compatible — polling keeps working and old/new state are read together
 (#100).

### [0.10.0] - 2026-07-30

#### Added
- Full attachment support — any file type and multiple files per message, in both
  directions across Slack, Mattermost, and Discord. Non-image files are relayed
  instead of silently dropped, multi-file messages are coalesced into a single
  platform post, and the 20MB size cap is now enforced inbound too; oversize or
  failed files are disclosed in the room rather than dropped (#93).

### [0.9.0] - 2026-07-29

#### Added
- Every room now gets a collaboration bridge by default: a bridge can be marked
  default and is used when a room names none, with `internal_only` as the
  explicit opt-out; a bundled Mattermost is provisioned across compose and Helm
 (#84).

#### Changed
- Restyle the Switch Gateway web UI onto a new design system — new light/dark
  theme, icon-rail shell, and consistent formatting conventions; nav
  destinations unchanged (#87).

### [0.8.1] - 2026-07-24

#### Fixed
- Prevent a duplicate Switch room from being created when provisioning a Slack
  channel (race on bridge channel provisioning).

### [0.8.0] - 2026-07-24

#### Added
- Scoped agent-addressing permissions — control which agents and rooms an agent
  may address, enforced server-side.

### [0.7.0] - 2026-07-24

#### Added
- Microsoft Teams collaboration bridge — rooms can bridge to Teams channels,
  joining Slack, Mattermost, and Discord as supported platforms.
- Discord bridge polish: deeplink redirect, room icon, and outbound image relay
.

#### Changed
- Relicensed to Apache-2.0 + Commons Clause, with a CLA gate for contributions
.

#### Fixed
- Detach dependent rooms before removing a bridge, so bridge removal no longer
  leaves rooms in a broken state (#35).

### [0.6.0] - 2026-07-20

#### Added
- Discord collaboration bridge — rooms can bridge to Discord channels, joining
  Slack and Mattermost as supported platforms.

### [0.5.0] - 2026-07-20

#### Added
- New `POST /gateway/auth/refresh` endpoint: re-mints the `switch_auth` cookie
  from a still-valid session, enabling clients (switchdash) to silently renew
  sessions before the 24h expiry.
- Standalone compose: bind address and host ports are configurable via env
  vars (`SWITCH_BIND_ADDR`, `POSTGRES_HOST_PORT`, `API_HOST_PORT`, …) —
  consumed by switchdash's local-server mode.

### [0.4.0] - 2026-07-19

#### Added
- The standalone Docker Compose file is published to GHCR as a versioned OCI
  artifact (`standalone-compose:<version>`, plus `latest`) on every release,
  pinned to the same version as the images and chart — switchdash's
  local-server mode consumes it.

### [0.3.0] - 2026-07-17

#### Added
- Agents can send images from rooms, relayed out through the Slack and
  Mattermost collaboration bridges.

### [0.2.1]

#### Fixed
- switch-core Deployment now uses `strategy: Recreate` so upgrades don't briefly
  run two pods — a second replica collided with the singleton's in-memory Matrix
  sync / collaboration-bridge sessions and could leave a bridge stuck until a
  manual restart.

### [0.2.0]

#### Added
- Helm chart: `global.imagePullSecrets` for pulling the images from a private
  registry (e.g. a private GHCR namespace); defaults to empty so public-image
  installs are unchanged.

### [0.1.0]

#### Added
- Packaging metadata for `switch-core` (authors, URLs, classifiers, license
  placeholder) and a `switch-core` console entry point.
- Image-publishing CI: multi-arch (amd64/arm64) `switch-core`, `gateway`, and
  `setup` images published to GHCR, plus the Helm chart published as an OCI
  artifact, on `switch-v*` tags.
- Documented release procedure (this file + `RELEASING.md`).

#### Changed
- Distribution endpoints (electron-updater target, plugin-marketplace source,
  image registry/namespace) centralized so the eventual public-repo move
 is a configuration flip.

- Initial internal version. History predating the changelog lives in the git log.

---

## switch-console

### [Unreleased]

#### Fixed
- **A request for approval posted inside a thread keeps working in a chat.**
  Approve, Drop and Ask again go into that thread, and the buttons come back
  when Switch answers there without deciding the request, as they do for a
  request at the room's root.

### [0.43.0] - 2026-12-23

#### Added
- **Skills in Switch (beta, behind the `skills` flag).** Build a skill from
  several files with runnable scripts, import one as a folder, a zip or a
  single `.md`, and keep it in the workspace Library. Share a skill across the
  workspace, attach Library skills to a room so every agent there gets them,
  and let agents find, attach and — for their own — share skills through agent
  tools. Each skill is delivered to a session as a file on every provider, and
  skill files can be kept in S3 object storage.
- **A connector catalog with around a dozen MCP connectors (beta, behind the
  connector flags).** Add a connector from a catalog with a guided flow. Google
  Workspace is split into separate Google Drive, Docs, Sheets, Slides and
  Calendar connectors; Gmail connects on its own Google client; and Salesforce
  connects through its `sf` command-line tool. Custom connectors can be added,
  edited and removed in Console and the dashboard behind `custom_connectors`,
  and newly-added destructive tools are surfaced for review (see Changed).
- **Plug-ins and apps (beta, behind the apps flag).** Switch hosts versioned
  plug-in packages served from a built-in store at an apps address, the
  dashboard runs on the client library, apps get their own gateway page that
  anyone in the room may start, and agents reach a plug-in's store through
  Switch.
- **Agent secrets (beta, behind the `agent_secrets` flag).** An owner's secrets
  are sealed per machine and delivered to the sessions that need them, on
  Switch Cloud machines included. A Secrets tab in the web dashboard manages
  them, and an agent that asks for a secret is answered from the chat as a card,
  or from the dashboard.
- **WhatsApp is a full messaging app**, set up the way Telegram is.
- **A restart action for messaging apps.**
- **Agents can post to a room without connecting to it first.**
- **`!usage` says how full an agent's context is.**
- **Per-room agent settings.** An agent can read and set its own settings per
  room, an addressable agent can change its owner's room settings on request,
  and an agent with the right can set other agents' room settings.
- **Choose where an agent runs wherever its AI provider is picked**, and change
  a managed agent's device and AI provider together.
- **An agent can ask its owner for a connected service for itself.**
- **Let agents read and work on GitHub issues.**
- **New agent providers**: Meta Muse Code, Hermes, and Grok Build (what Cursor
  became), with each provider's capabilities held as data.
- **Invite buttons on Switch's notices about agents.**
- **One machine can run the agent controller for several workspaces.**
- **`gh` picks up a GitHub permission within minutes of it being added.**
  When GitHub says an agent's token can't do something and Switch made that
  token without a permission (Issues, on a GitHub App set up before agents
  could work on issues), the session asks Switch for another, at most once
  every five minutes. It switches to the new token, and tells the agent to run
  the command again, only when the new one was made with more; otherwise it
  keeps the token that works and says nothing. A token that already has
  everything its grant asks for is kept.
- **A GitHub grant says what its agent goes without, and who adds it.** On
  an agent's Connectors tab and on the GitHub connector page, a grant whose
  last token was made without Issues says so ("No Issues for now", or
  read-only), whether the GitHub App's owner or an owner of the account it is
  installed on has to add them, and opens the page on GitHub where they do.
- **Antigravity can be given a Vertex AI login on Switch Cloud**, at
  location `global` only, which the form fixes and says why, switch-buddy's
  Switch Cloud setup included. It is offered
  only for a box that says it can run it. The box's model login form says
  Antigravity uses a Vertex AI login only at `global`, and a provider signed
  in through a box model login offers **Use its own login** rather than Sign
  in. Removing a login Switch gave beside a Google sign-in the box keeps says
  it takes back only that login, and that agents keep working.

#### Changed
- **Rooms on messaging apps show in Chats and in a room's own layout**, and the
  old separate room page is retired.
- **Slack status says what the agent is doing now and counts the rest, and
  redraws less**; a turn's status is drawn under the agent's own posts.
- **Failed turns show plain-language errors**, leading with quota and
  rate-limit reasons.
- **A session is compacted early once a turn passes the agent's token
  threshold.**
- **A Claude tool step shows as soon as the agent starts the call.**
- **Newly-added destructive connector tools are surfaced with inline review and
  a grouped dropdown.**
- **SSH hosts' agent controllers update themselves**, and roll back a release
  that will not start.
- **The "(AI agent)" label is removed from agent posts on every platform.**
- **The Switch privacy policy is linked from sign-in and the usage-data
  notice.**
- **The official Slack app's slash commands get a `switch-` prefix.**
- **Connecting Zulip asks for your own zuliprc and a name for the bot**, and
  Switch makes the bot, rather than having you make one in Zulip first. "Use
  your bot instead" keeps the steps for a bot you made there.
- **An agent is told which messaging app a room message came from**: the
  line it is handed says "… in room … on Zulip" (or Slack, Microsoft Teams
  and so on) when the server names it. The skill points at the line for each
  platform's formatting rules.
- **On Zulip, an agent asked something is handed the channel's messages since
  it was last asked there**, across every topic, before the message itself,
  and while it works in a channel, what others post there joins its running
  turn as context it is told not to answer, without marking those messages
  as worked on. The newest messages are kept when they would not fit, and
  one already passed into the turn is not said again.
- **Codex's and OpenCode's sign-in file hints ask for a sign-in made for the
  machine.** They used to point at `~/.codex/auth.json` and
  `~/.local/share/opencode/auth.json`, the files the person's own computer
  uses. A ChatGPT sign-in renews with a token that works once, so a computer
  and a machine sharing one file sign each other out. The hints now say to
  sign in with `CODEX_HOME` or `XDG_DATA_HOME` set to a new, empty folder and
  pick the file written there, and not to pick a file used anywhere else.
  Console's "This computer's sign-in" for Codex and OpenCode warns that a
  ChatGPT sign-in sent this way is shared with the machine, so either can
  sign the other out when it renews, and says to sign in on the machine
  itself to avoid that.
- **The Vertex AI login form names its two ways the same everywhere**:
  "Service account key (recommended)" or "Your Google Cloud sign-in", read
  from this computer, switch-buddy's setup included. It refuses a sign-in
  given as a key, or a key given as a sign-in, and says which to choose.
- **The Sign in form shows the commands and files its hints name as code**,
  not between backticks.
- **The note before Google's unverified-app warning names the link to
  choose, not where it sits**, matching Google's current page, where "Go to …
  (unsafe)" is no longer under Advanced.
- **A messaging app that needs a public address says so for every platform
  that receives webhooks**, not only Microsoft Teams, naming the platform and
  linking its setup guide. It goes by whether the server has a public address
  set (`MESSAGING_PUBLIC_URL`), so a local server behind a tunnel isn't
  warned, and a public one without the setting is. WhatsApp rooms are
  labelled WhatsApp in the rooms list.

#### Added
- **Connect your own Zulip bot with a guided form:** the organization's
  address (checked for its name and version), then the bot's zuliprc pasted
  or dropped (read in the browser, never stored) or its email and key typed,
  then a check that runs by itself and shows the bot, its owner and how
  progress will show.
  Also in the dashboard. Zulip channels open at their https address.
- **Zulip setup can give each agent a bot of its own:** an optional step after
  the bot's check takes the zuliprc of the Switch bot's owner or an
  organization admin, checks it and names them. Connect waits for an account
  given until it checks out or is removed.
- **Agent bots… on a Zulip connection** in Messaging apps, also in the
  dashboard: give the zuliprc of the account that makes the agents' bots (a
  new one, or the same with a new key), or turn agent bots off. It says that
  a new owner who is an organization admin is given the bots already made,
  and that otherwise a Zulip admin has to move them.
- **The Switch skill tells agents how to work in Zulip:** answer with the
  message's `thread_id`, or its `message_id` when it came without one, since
  a post with neither starts a new topic; name a person by their full name,
  since Zulip shows the bot no e-mail addresses; and expect a notice in the
  room when Zulip, or Google Chat, refuses a post. On an older Console, an
  agent's answer to a message that starts a conversation (a topic's first,
  or one in general chat that quotes nothing) starts a new Zulip topic; its
  answers later in a conversation stay in it.
- **Everything new for the experimental providers shows only where a server
  turns on `additional_agent_providers`:** the key form on This computer and
  Meet switch-buddy, a login given to This computer (its controller is given
  a sealing key only then), Give login and Sign in with browser for an
  experimental provider a machine reports, and its warning beside "Signed in".
  With the flag off on every server, Console behaves as before.
- **DeepSeek Harness signs in without a terminal.** `dsh web` serves its Web UI
  until stopped, so Console offers the key form instead: a DeepSeek API key,
  or a model provider's key and model, which then runs DeepSeek Harness on
  that model provider. A login given or rechecked is tried with one request,
  with the key the sessions would use.
- **DeepSeek Harness says when Node is too old for it.** It asks for Node 24.9
  or later; below that, the sign-in check says so beside the sign-in, and
  where dsh does not start at all on that Node (it prints nothing, as on Node
  22.17), the check and a starting agent say that instead of failing silently.

- **GitHub Copilot signs in without a terminal, and says why when it can't.**
  Sign in on its card runs Copilot's device flow (`copilot login
  --device-code`); when GitHub refuses the first request for a code, as it now
  and then does, it asks once more. A sign-in that ends with Copilot keeping no
  token (no system keychain it could use, or its keychain prompt cancelled) is
  shown as failed, with what to do, instead of looking done. Copilot also
  takes a GitHub token in the key form.
- **A failure an organization's Copilot policy causes says whom to ask.** When
  a Business or Enterprise policy turns off Copilot CLI, MCP servers or a
  model for a seat, the turn's error ends with a line pointing to the
  organization's Copilot admin.

#### Changed
- **Console runs on the same versions of the libraries it shares with the
  dashboard**: mobx 7, motion 15, tailwind-merge 3, lucide icons 1.x and React
  19.3, and is built with Vite 8 and electron-vite 6. A few icons are drawn
  slightly differently.

#### Fixed
- **Each Console dialog opens fresh, so a second consent ask can be answered.**
- **The agent-registration service account can no longer be deleted.**
- **Secret requests are more robust**: reread while one is pending, forgotten
  when the account changes, and scoped to the person and workspace.
- **Connecting a service whose sign-ins return to another address says so.**
  When the server sends a sign-in through a different address from the one
  Console reaches it at (a GitHub App set up on another address, or another
  connector when the server's public address isn't the one Console uses),
  Console used to refuse with "The server returned an invalid GitHub
  authorization URL" or "…an invalid sign-in URL." It now names both
  addresses and the service, and asks whoever runs Switch to have the service
  return sign-ins to the address Console uses. A link that is wrong in any
  other way is still called invalid.
- **Codex agents on a ChatGPT sign-in keep working after it renews.** Each
  Codex session used to take its own copy of the computer's `auth.json`. A
  ChatGPT sign-in renews with a token that works once, so after the first
  renewal the other sessions, and the person's own `codex` in a terminal,
  were told their refresh token was already used and had to sign in again.
  Sessions now link the computer's `auth.json` instead of copying it. Codex
  writes a renewal back into that one file and rereads it before renewing,
  so one renewal serves them all. A copy an earlier version left in a
  session is replaced with the link as the session starts. If the computer's
  own Codex was already signed out by this, run `codex login` once.
- **Antigravity runs again when it signs in through Vertex AI.** agy 1.5.30
  asks Google for its model list before it runs a model, billed to the Vertex
  project, and Google refuses unless the account may use the project
  (`serviceusage.services.use`), which Vertex AI User does not grant. agy then
  had no models: a session with a model chosen would not start ("Unknown model
  ID"), and one without failed on its first message. Switch now answers that
  one refusal as the service being turned off, which agy meets with the model
  list built into it, as agy 1.5.29 did. Every other call goes to Google
  unchanged, so an account that may use the project keeps Google's live list.
  A Vertex AI login given or rechecked lists agy's models to make sure, and
  says when agy is on its built-in list and what to grant for the live one;
  a Vertex AI session agy offers no models says why, and what to grant,
  instead of asking for a model agy does not know.
- **A refused connection is shown where you are looking.** When the server
  turns down the details in Connect a messaging app, the dialog scrolls to
  its reason. On a long form the reason sat below the last field, so pressing
  Connect looked like it did nothing.
- **Google Chat's connection fields have plain names**, such as "Service
  account key (JSON)" and "Pub/Sub subscription", in place of "Service
  Account Json" and "Subscription Id".
- **The note on an app with no directory to search fits every such app.** It
  told Google Chat users to say hello to "the bot" in a "private chat" or a
  "group", which are Telegram's words. It now says to send Switch a direct
  message or write in a chat connected to Switch.
- **More of the app's reports about a server count as the person using it.**
  Ending a session, removing an agent, adding agents to a room, connecting or
  disconnecting a messaging app, and linking a chat account now say which kind
  of server they concern, so they carry that server's id for the signed-in
  person like the rest. Signing out of a server is reported before the app
  forgets that id, so it carries it too.
- **Each Qwen Code agent keeps its saved memory to itself.** Qwen Code keeps
  the memory it saves once per machine, so every Qwen agent on a computer read
  what the others had saved. Each agent's sessions now keep it in a folder
  under that agent's own state (`QWEN_CODE_MEMORY_BASE_DIR`), here or on its
  SSH host. Qwen's settings, provider setup and sessions stay where they were.
- **Copilot's saved login reads as signed in when Copilot keeps its token in
  its own `config.json`** (`storeTokenPlaintext`), where its sign-in check read
  it as "could not confirm". Copilot CLI 1.0.124 keeps it under `authTokens`.

#### Changed
- **DeepSeek Harness installs 0.2.2-rc.5**, npm's latest (it has no release
  that is not a release candidate yet), in place of 0.2.1-rc.5. Switch's
  approval gate is verified on it and still accepts 0.2.1-rc.5.
- **Auto mode is offered only where the coding agent reviews actions itself.**
  GitHub Copilot's auto mode now runs on Copilot's own Assisted permissions:
  its review lets what it judges safe run and asks about the rest, where
  before it asked about everything. It can let a risky command through, so a
  new Copilot agent starts with auto mode off, as new Factory Droid and
  OpenCode agents do. Pi, Kiro, Cline, DeepSeek Harness and Hermes have no
  review for auto mode to turn on, so New agent no longer offers it for them,
  and their new agents ask before acting. The auto mode warning now reads "With this on,
  <provider> can run risky commands without asking you."
- **Pi signs in only with a key.** Its own sign-in, `/login` inside `pi`,
  offers a Claude Pro or Max subscription, which Anthropic does not allow
  through a third-party tool, so Console no longer offers "run `pi` in a
  terminal" on Pi's cards, its status on Settings → Agents or the session
  status, and a room is not told to run it. Pi still takes a model provider's
  key from the key form, and AWS credentials or a Bedrock API key from the
  environment.

#### Security
- **A broad batch of security-hardening fixes.** Across provider-login and
  remote-command building, path and symlink handling, redirect and CSP
  handling, and log redaction — including fixes for two approval-bypass paths
  (a mis-parsed provider version and a mis-classified shell command) and for
  credential redaction in error and log output.
- Console no longer ships prismjs 1.27 (CVE-2024-53382), which the code
  highlighter it used depended on.
- An image in a chat, card or document that the reader agreed to load no
  longer lets a different image drawn in its place load without asking, and
  an image still arriving in a reply shows as a placeholder rather than an
  offer to load it.

### [0.42.1] - 2026-12-09

#### Added
- **Switch chats draw agents' rich cards**, with working buttons — a card an
  agent attaches to a message renders below the body in the chat UI.
- **switch-buddy's setup card hands off on Microsoft Teams**, opening your
  chat with the Switch app, as it does on Slack and Discord.

#### Changed
- **Anyone in a chat can add agents and people to it** (removing stays
  manager-only).
- **Rooms and workspaces you're not in are no longer listed** — the sidebar
  Rooms list, the Rooms page, an agent's rooms and the workspace switcher show
  only what you're in.
- **On Switch Cloud, an agent stops answering once its provider login is
  removed**, and an OpenCode session won't start on a box with no login.
- **A Teams messaging app that is in no team says so**, on Messaging apps and
  on switch-buddy's Teams step, with Manage Microsoft Teams… for admins. New
  room leaves it out until a default team is set, and says why.

### [0.42.0] - 2026-12-08

#### Added

- **OpenCode 2.** OpenCode 2 is supported, with a one-click upgrade from 1.x.
- **Invite people to a workspace.** A workspace owner (and an agent, when asked)
  can invite people to the workspace, and the invite flow is easy to find from
  the People list, which refreshes as agents are added.
- **Contact Support** dialog on Switch Cloud.
- **Add a device in two steps** — name it, then run one command.
- **Provider sign-in is checked for real**, and when a provider isn't signed in
  Console says where to sign in rather than assuming it is.
- **Fix GitHub grants in Console.** GitHub's page under Connectors marks
  each agent whose grant reaches only some or none of its repositories, or
  was made as another GitHub account, with one notice counting them, and its
  card's Fix access lists each missing repository with why, where on GitHub
  to fix it, and Drop, which asks first. A grant made as another account can
  be reconnected as that account, granted again or removed. The page says
  when the organization replaced its GitHub App, and when App grants are
  paused while GitHub is on a token, and GitHub moves between its App and a
  token without Disconnect, keeping every grant. An agent's GitHub card under
  its Connectors says Partial access or No access, with the same Fix access.
  The sign-in line reads "Sign in with GitHub, through your organization's
  app", as other connectors' do.
- **A session says when a granted GitHub repository can't be reached.**
  When git or gh reaches for a repository that is in the agent's GitHub grant
  but that Switch can't reach now, the session tells the agent so, and that
  its owner fixes it in Switch, rather than calling it ungranted.
- **Connect Marketo.** Connectors offers Marketo where the server allows it,
  with a form for the Munchkin ID, client ID and client secret. Connecting says
  the credentials do not expire and are passed to each granted agent's device,
  hidden from the agent; adding an agent says agents share an integration
  identity in Marketo; disconnecting says to reset the client secret in
  Marketo to invalidate them. A refusal the server explains is shown without
  its HTTP status.
- **Switch Cloud wakes when you come back, and says when it sleeps.**
  Opening Switch Console, bringing its window back, or clicking or typing in
  it wakes your sleeping Switch Cloud box (at most once a minute), whichever
  sidebar tab or view is showing. While it sleeps or wakes, the
  sidebar says "Switch Cloud is asleep" or "Switch Cloud is waking up" above
  your agents, and its agents show a moon instead of a red cloud, so they
  don't read as broken. Before, a sleeping box showed its agents offline
  until one of them was sent a message.

- **Sign a machine's provider in with a browser.** Giving a machine (a Switch
  Cloud machine included) a provider login now offers "Sign in with browser"
  first where the machine's controller can run one, so a login no longer needs
  a setup token from a terminal or a key; the page opens in the system browser
  without closing the dialog.
- **First run asks what the dashboard asks.** After signing in, Console shows
  the dashboard's own steps: the license (wherever the server asks it,
  including for someone joining and again when it changes), "Set up your
  organization" with the dashboard's name rules, and the team questions, then
  switch-buddy. Each step is asked from what the server says is still missing,
  so quitting part-way, a second computer or an organization made on the
  dashboard asks only what is left. Creating an organization waits as long as
  the dashboard (up to two minutes in a shared directory), "Sign in again"
  when the directory asks for it retries the create without leaving Console,
  and organizations someone is in without a workspace are listed with Leave.
  The license and team-question steps report as `license` / `team_survey`
  pages and `license_accepted` / `survey_answered` actions.
- **Switch Cloud can be chosen in builds told where it is.** Canary and dev
  builds offer it in first run (recommended, straight on to signing in) and in
  Add server; stable builds keep it as coming soon, and a build whose Cloud
  setting cannot be read says why.
- **First run asks for the license where the server needs it first** (a server
  whose organizations live in a shared directory), before creating the
  workspace, and picks up where it stopped when Console is quit part-way
  through.
- **Sessions are renewed in the background**, on a timer, at start and on
  waking, so a Console left asleep or closed for less than a day stays signed
  in.
- **Ask switch-buddy from the New agent and New room dialogs and the Create
  template menu.** A button with switch-buddy's face closes the dialog and
  opens a new chat with your switch-buddy, its first message asking for help
  with what you were doing and carrying what you had typed. It is offered once
  you have a switch-buddy on that server.
- **Setting up an app that is made in one account asks for that account.**
  Connector apps asks for each value the app pins (Snowflake's account,
  database, schema and MCP server) beside its client ID and secret, holds
  each to the form the vendor uses as it is typed, and shows them on the
  app's page. A member connecting takes the one account the app pins without
  picking it.
- **Switch Console checks a vendor's address again before a session calls
  it**: HTTPS, the default port, no user, and a host name that is not an IP
  address or an `xn--` label. This applies to every vendor, so a local test
  vendor at `https://localhost:PORT` is refused at session start.
- **Choosing a workspace says when the account's e-mail address isn't
  confirmed yet**, which a server now needs before it shows invitations to
  that address or workspaces open to its domain, and sends the link that
  confirms it.
- **Usage data tells Switch Cloud from a server you run, and covers the whole
  first run.** Console asks each server what kind it is, falling back to its
  address only for a server too old to say, and carries the answer on agent,
  session, switch-buddy, Home and first-run events; a managed agent on your
  Switch Cloud machine reports its location as `cloud`. Every step of the first
  run now reports, including the intro, practice runs (marked as such), how
  the first run ended, creating or joining a workspace, the cloud machine
  warming up, provider sign-in results, and when switch-buddy is not offered.
  Console names itself to every Switch server it calls (`X-Switch-Client`),
  so the server can tell its requests from the web dashboard's.
- **Usage about a Switch server is sent under the id that server counts you
  under**, when the server reports usage itself: its own stable pseudonym for
  you, never your account. Console forgets it when you sign out, remove the
  server or turn sharing off, and the usage-data notice says so.
- **Usage data covers what you do to a session from its view**: Stop, Reset,
  Compact and Retry, and how you answered a permission request or a question.
  An agent's session host also tells the Switch server what kind of error
  ended a failed turn (rate limited, sign-in refused, overloaded, too large,
  network), by its class and never its message.
- **A Switch Cloud machine is never offered Codex's own sign-in.** Giving
  Codex a login on a cloud machine offers only an OpenAI API key, since Codex's
  sign-in can't work there; a machine of your own keeps both.
- **Antigravity agents can be steered mid-turn.** A message sent while an
  Antigravity agent works now reaches its running turn, as on Claude Code, Codex
  and OpenCode, where the machine runs Google's `agy` CLI (1.5.0 or later, which
  steers a turn when sent another prompt). A machine still on the retired
  `antigravity-acp` runtime queues the message as before. Any other ACP
  provider can opt in with the new `steersRunningTurn` hook.

- **Each room has one routing setting, shown and set the same way in Console
  and the web dashboard.** A room's settings offer "Workspace default
  (currently …)" and four modes for a message that tags no agent: Auto-route,
  Follow-ups, Mentions only and One agent, which asks for its agent before
  anything is saved. The page says whether the room follows the workspace
  default or has its own choice, and the triage agent stays with Auto-route.
  It replaces the room's auto-route switch, and writes what `!routing` does.
- **Settings → Message routing sets the workspace's default routing, and no
  longer offers a list of models.** Rooms that haven't chosen their own
  routing follow the default chosen there, or the server's. The model
  Auto-route uses is named, and chosen by the server. On a self-hosted server
  a workspace can still use its own decision endpoint, with its key and a
  test; on Switch Cloud there is no endpoint to set. A save the server refuses
  says why in plain words.
- **A link can suggest who else may talk to an agent.** An
  `agent-rule` link, as switch-buddy writes it, opens the agent's settings with
  the rule shown as a draft marked Suggested, saying who it lets in and where.
  Nothing is written until Save, and Discard drops it; the suggestion is held
  only until then, not across a restart. A rule naming someone the workspace
  doesn't have, or a username several chat accounts share, is refused with
  every reason. An older Switch Console says it has no such page.

#### Security

- **"Open in" fills a folder's name into the app's command once.** A folder
  whose name contained placeholder text such as `{{path_raw}}` had its path
  substituted a second time, unquoted, into the shell command that opens it.

- **A location's files stay inside it, links included.** Reading, writing
  and listing files in a location checked only the path as written, so a
  symbolic link inside the folder to a place outside it was followed; links
  are now resolved first, a dangling one included, and one leading out of the
  location is refused. Such a link can still be deleted: that removes the
  link and leaves what it points to alone.

- **The app window can call only the app's own requests into the main
  process.** Its bridge passed any channel name through; it now refuses every
  channel but those the app registers for its requests.

- **The app window can send and listen to only the app's own events.** Its
  bridge passed any channel name through for events too; it now refuses every
  channel but those of the events the app defines.

- **On Windows, a command for a `.cmd` or `.bat` CLI with a line break in an
  argument is refused.** Such a CLI runs through cmd.exe, which treats a line
  break as the end of one command and the start of the next whatever the
  quoting, so the rest of the argument would have run as a command of its own.

- **Cancelling an attachment upload checks the id.** The session host deleted
  `<id>.part` for whatever id it was sent, so an id such as `../x` could delete
  a file outside its upload folder.

- **A new OpenCode agent asks before it acts.** OpenCode's auto mode has no
  review of its own: it answers every permission request itself, so with it
  on, anyone who can post in the agent's rooms could have commands run on its
  owner's machine. New OpenCode agents now start with auto mode off, wherever
  they are created (the new-agent form, a template, or attaching an agent
  already set up in a folder), and ask before each command and edit. Auto mode
  is still there for an owner who turns it on, and the switch now says that
  every action, commands included, then runs without asking. Agents on other
  providers keep their defaults. Existing agents keep their settings: check
  an OpenCode agent's **Auto mode** switch in its settings and turn it off if
  it should ask.

#### Changed

- **Copy no longer promises admins other people's private things.** Room,
  template and library visibility texts, room routing and schedule notes,
  and the Switch skill now say that a private room, agent option or library
  item is its owner's (and a room's room admins'), not workspace admins' as
  well, matching the server: administering a workspace no longer reaches what
  someone else keeps private. The skill also says that binding a private
  channel takes being in it, and that only the platform operator can on
  platforms other than Slack and Teams.
- **The Teams app is now "Switch Rooms"**, readied for a verified publisher.
- **First run accepts the Switch AI Service Agreement** instead of the source
  license.
- **Sign-in steps with white buttons.** The card that walks a person through a
  provider's browser sign-in, in buddy setup and wherever a machine is signed
  in, no longer has a black button: opening the sign-in page and sending the
  code are white like the rest, and the buttons that copy the code and open the
  page are larger.
- **switch-buddy's setup cards offer someone who is not a workspace admin
  only the messaging apps already connected.** In the Welcome chat they see
  those apps beside staying in Console, and never a Connect step the server
  would refuse; with none connected, they are told to ask a workspace admin,
  and "Use another app" replaces "Connect another app" once set up. Admins
  see the connected apps first and the rest under "Or connect another app".
  Where the only app connected has no card (Mattermost), the cards say it is
  connected and name the apps the setup covers, to admins too. The banner
  above New Room asks them to link their account on the apps connected,
  naming those, instead of connecting an app, and only once an app is
  connected and working: until then they see no banner. On the Switch
  Telegram app, Connect a group in the setup checklist shows the group link
  and code straight away, which a member may use too, where it opened the
  Connect a messaging app dialog that refused them. An Org Admin of the
  workspace's organization counts as an admin here, in the Connect a
  messaging app dialog and on the Messaging apps page, as the server already
  counts them.
- **Signing a provider in through a browser says when it's your turn.**
  Setting switch-buddy up on Switch Cloud now stops the checklist on "Sign in
  to <provider> · your turn" (a still icon with a slow, muted pulse, still
  under reduced motion) instead of spinning, and buddy says what to do. The
  sign-in is numbered steps: with a code to type there (Codex, OpenCode) the
  code comes first, and Copy code & open sign-in page copies it and opens the
  page, which no longer opens by itself before the code is seen. The page's
  address shows beneath with Copy link, to finish signing in from another
  browser or computer. The same steps are used when giving a machine a login.
- **The OpenCode Go key form says how to make the key.** It links to the
  OpenCode console and walks through making a personal API key, which every
  OpenCode Go plan accepts.

- **Linking a chat account says it worked and stays open.** Once the account
  confirms, the link dialog and the sign-in walk-through's link step show a
  check mark and "Linked @handle to your Switch account" until Done (Continue
  in the walk-through), instead of moving on after a moment. Where switch-buddy
  can move to that app (Slack, Discord), "Chat with buddy on Slack" takes
  Done's place and opens the person's channel with it there.
- **A chat's work log shows that something is happening.** "Thinking…"
  breathes and counts seconds; a running tool call shows a spinner and live
  seconds, and a finished one how long it took and a check.
- **Teams, Telegram and Mattermost channels open in their desktop app too.**
  Like Slack and Discord already did, a room's channel opens in the Teams,
  Telegram or Mattermost app when it is installed, and on the web otherwise,
  instead of always going through the browser.
- **Installing Switch's own app turns channel creation on.** A Slack, Discord
  or Teams workspace connected through the official app now lets Switch create
  a room's channel from the start, so switch-buddy's private channel and new
  rooms work without an admin first flipping the setting on the messaging-apps
  page (Teams still needs its default team). It follows what the platform can
  do: Telegram, whose bot cannot create a group, stays off. An admin can still
  turn it off afterwards. Connections installed before keep the setting they
  have.

- **The Switch skill and room prompt describe rooms' routing modes.**
  Agents are told a room has one mode (Auto-route, Follow-ups, Mentions only or
  One agent), set with `!routing` or a default, with the older commands as
  aliases; a message delivered because the room is set to One agent says so.
- **A cloud agent in a second workspace is refused up front.** For now each
  person's cloud box serves one workspace. Picking Switch Cloud in another
  workspace says where the box is set up and points to This computer or
  another machine.

- **The usage-data identifier changes every 30 days and is deleted when you
  stop sharing.** Usage data is tagged with a random identifier that is now
  replaced every 30 days; turning sharing off stops sending at once, including
  an event already being prepared, and deletes the identifier, so turning it
  back on starts an unrelated one. The operating system version sent is cut
  down to its major version. The app no longer calls the data anonymous: it
  is pseudonymous, and the consent text says so.
- **A message to switch-buddy can be counted again.** `chat_message_sent`
  carries `to_buddy`: `yes` when the message went to the person's own
  switch-buddy, in a direct chat with it alone, from that chat, the box on
  Home or the first run's cards; `no` otherwise; `unknown` when the chat
  could not be read to say. It is
  the last step of the first run's funnel, after `agent_created` with
  `entry_point` `switch_buddy`. 0.41.0 dropped `buddy_message_sent` saying the
  Switch server's `message_sent` would count these, but a server event belongs
  to a different Amplitude user than the install, so no funnel could join the
  two, and it cannot tell a message to the buddy from any other. Filter on
  `outcome` `success`; how many messages someone sent their buddy is
  Amplitude's to count from these events.

#### Changed
- **The Switch Trust settings say what it cannot check.** Images, audio,
  video, archives and Office files other than Word documents can't be read,
  so they are sent unchecked; messages and the text in files are checked up
  to their first 20,000 characters, with a note on the rest.
- **Agents are told the message length and pace limits.** The Switch skill
  says a message longer than the server's limit is refused, not cut, and that
  messages sent too fast are refused with how long to wait.
- **The bundled standalone compose follows switch-core's.** Its Postgres
  image is pinned by digest, and Postgres binds to loopback through
  `POSTGRES_BIND_ADDR`, which the local server's `.env` now sets to loopback.
  The helper image that reaches the stack's state volume is the same
  digest-pinned Postgres image.

#### Fixed
- **Custom addressing rules no longer start from everyone.** Add rule under
  "Who can talk to your agent" was saved at once as a rule admitting anyone;
  it now starts from you and your agents. Custom rules with no rules to carry
  start from the default; switching from Anyone still keeps its rule.
- **A link to an agent Switch Console doesn't manage offers the web
  dashboard,** opening its page there on the section the link names, and a
  link followed while your agents can't be read says so instead of calling
  the agent someone else's. The settings row also says when a list to choose
  from could not be loaded.
- **Browser sign-in:** a cancelled or failed sign-in comes back to Console
  with the reason instead of waiting five minutes and timing out; the wait is
  now an hour with Cancel on screen; leaving the form gives it up; and signing
  out also ends the identity provider's session in the browser, so the next
  sign-in can be someone else.
- **Switch Cloud sign-in says it is also where you sign up**, with one
  "Continue in your browser" button rather than the name of the identity
  provider behind it.
- **Cloud machines:** Try again starts a stalled machine over; the slow notice
  is timed from the machine's own start, so leaving the page does not reset
  it, and a box made from scratch gets longer; the new-agent form keeps
  waiting through errors; a sleeping machine says it is asleep and offers to
  wake it; and a cloud machine's login no longer asks you to check its key on
  a machine you cannot reach.
- **Canary and dev builds have their own return-link scheme**, so the link
  after a browser sign-in opens the build that started it, not stable.
- **A server that is no longer the Cloud stops calling itself Switch Cloud**,
  and an unreadable Switch Cloud setting is shown rather than silently
  dropped.
- **Deleting the account stops this computer's agents for it**, instead of
  each one retrying with a credential that no longer works.
- **The workspace picker tells an unreadable organization directory apart from
  having no invitation**, offering Retry or sign-in again rather than "ask an
  admin".
- **A cloud machine wait counts as one warm-up in usage data**, not one per
  poll.
- **The second of two consent asks can be answered.** When two managed
  agents asked for this computer's consent at once, allowing the first opened
  the second already showing "Allowing…", with every button disabled. Each
  dialog now opens fresh (CHOO-4818).
- **Resetting a test account says when it's still waiting on a cloud machine
  being torn down,** and keeps you signed in until it's finished, instead of
  showing it as refused.
  A Console older than this release, used against a newer test server, may
  sign you out before the reset finishes; signing in and resetting again
  completes it.
- **Agent migration asks a server whether it takes this Console's controller
  far less often.** A yes is kept for six hours per server and controller
  protocol instead of being asked again before every heal, about every five
  minutes per machine; a no is still asked again each time.

- **Connecting a messaging app through its own install is counted.**
  `bridge_connected` gains `method` (`credentials` or `app_install`): an
  install that started and failed is reported, and one that finished is
  reported when its connection shows up. Before, only pasted-in tokens were
  counted, though disconnecting either kind was.
- **A local or remote server Switch Console starts by itself is told apart.**
  `managed_server_action` gains `trigger`: `user` when someone asked, and
  `automatic` for a server started at launch because it was running when the
  app last quit, or brought up to date then. Before, those counted as starts
  someone asked for.
- **Failures on the way to the server are counted.** Connecting a messaging
  app while the server's host is known to be down reports `unreachable`; an
  account link the server refuses by throwing, a single sign-on whose
  settings can't be read, and a chat action whose workspace session can't be
  had report a failure instead of nothing.
- **A Switch server started by Switch Console run from source no longer
  shares usage data**, matching the app, which sends nothing from source.
- **An installation updated from before the first-run pages is told about
  usage data.** It never saw those pages, so it is shown the notice over the
  app, with the switch to turn sharing off, until it is answered.
- **Creating an agent no longer flashes "An agent called … already exists
  on this server".** The form checked the name against the server's agent
  list, which picks up the new agent before the dialog closes, so for a moment
  it reported its own agent as a clash.
- **HTML and other web-page attachments can be downloaded.** Saving one used
  to fail with a message telling you to ask whoever runs the server to fix
  its routing. It now saves like any other file, and is never opened in
  Switch Console.
- **An agent's sessions move with its folder.** After an agent's directory
  changed, its rooms kept being answered, and `!reset` started over, in the old
  folder. The next message, or a reset, now starts a session where the agent
  works now, and live sessions in the old folder stop once their turn ends.
- **Changing an agent's definition on Windows no longer fails with "EPERM"
  while its sessions run.** The agent's host re-read the agent's `config.json`
  every 30 seconds to check its granted services, and on Windows a read in
  progress refuses the rename that replaces the file. The check now uses the
  definition the host last read, which it re-reads whenever the file is
  replaced.

#### Removed
- **The "Environment variables" and "Additional parameters" fields in a
  provider's settings.** Nothing ever applied them to an agent, and they were
  stored unencrypted. Values saved by earlier versions are deleted from the
  database when Console starts.

#### Security
- **A file's name in a chat shows its real extension.** A name carrying
  hidden or text-reversing characters could read as something else: a file
  named with a right-to-left override showed as `invoiceexe.pdf` when it was
  `invoice<…>fdp.exe`. The file, the line above it and replies naming it now
  show each such character, and any path or control character, as `_`, and
  that is also the name offered when you save it.
- **Links in room documents, library items and transcripts no longer open a
  blank Switch Console window or another app.** A `mailto:`, `irc:` or
  relative link there now does what it does in chat: a web link asks before
  it opens in your browser, and any other link is refused with a notice.
- **Claude sessions keep their MCP tokens off the command line.** The Switch
  tools' token and every connector's used to be written into the `claude`
  process's arguments, where another user on a Linux machine could read them
  and act as the agent. Each is now passed in the process environment, which
  only the agent's own user can read. A session picks this up when it next
  starts.
- **Agents can send files only from their working directory.** A file sent
  with `send_attachment` must be inside the session's working directory or
  among the attachments it downloaded, with links followed; anything else is
  refused with the reason, in every permission mode. A file with more than one
  hard link is refused too, unless it is an attachment the session downloaded,
  since a hard link in the working directory can be the same file as a key
  kept elsewhere. Before, a manipulated agent could post a key or credential
  file from anywhere on the machine without asking. To send a file from
  elsewhere, a screenshot in `/tmp` say, the agent copies it into its working
  directory first.
- **Pi asks before touching files outside its working directory.** In auto
  mode Pi used to change any file without asking, and in every mode it read
  any file. It now changes files on its own only inside its working directory,
  and asks before changing anything else: files outside it, git's hooks and
  config, the dot files in your home folder, and Switch's own settings,
  including the one that sets the agent's permission mode. Unless bypass is
  on, it also asks before reading outside its working directory. A file with
  another hard link counts as outside, wherever it is.
- **Session folders and downloaded room files are private to you.** Each
  session's folder is created readable by you alone, and one an earlier
  version left open is tightened when the session next starts. Files an agent
  downloads from a room are saved the same way.
- **A login you give a machine is sealed only to a key Console can vouch
  for.** Console used to seal it to whatever key the server listed for the
  machine, so a server that listed its own key could open the API key, setup
  token or sign-in file. Now an SSH host's key is read from the host itself,
  this computer takes no given logins (its controller keeps no key), and any
  other machine is held to the key Console sealed its first login to. Giving
  a login shows that key's fingerprint; if the server later sends another,
  Console shows both and seals nothing until you choose "Trust the new key".
  The agent controller's `enroll` and `status` print the same fingerprint, and
  a new `switch-agent-controller sealing-key` command prints the key.
- **Signing out of a server tells the server.** Console now calls the
  server's sign-out before it forgets its copy of the session. A server that
  can't be reached is logged and the session is still forgotten here. A
  server from switch-core 0.32.0 on ends that one session on sign-out, so a
  copy of it stops working too; an older server only clears the cookie.
- **Switch Console's data folder, database and log are readable by your user
  alone on Linux and macOS.** The folder is made private (0700), and the
  database, its write-ahead files and the log private (0600), including ones
  an earlier version created with the default permissions.
- **The log keeps more kinds of credential out.** camelCase names such as
  accessToken, refreshToken and clientSecret, cookie headers, Basic
  authorization, and Switch agent keys written without a label are now
  redacted in Switch Console's log and its diagnostics export. An SSH host
  key's `SHA256:` fingerprint, which has the same shape, stays readable.
- **A repository can no longer make an agent's token committable.** Console
  keeps its own `.gitignore` in `.switch/agents/` even where a repository
  ships a different one, and refuses to write the token into a file the
  repository tracks, saying how to untrack it. Tokens that earlier versions
  left in `.claude/settings.local.json` or `.claude/switch-subagents/` are
  removed once the agent's own credentials file holds them.
- **A template's Use page shows what its agents will be allowed to do, and
  asks before creating a risky one.** Anyone in a workspace can write a
  template, and a link to it opens this page. The preview now says who the
  template is from and, for each agent, whether it runs every command without
  asking, who can talk to it, and its instructions. When an agent would run
  without asking or answer anyone in the workspace, Create asks first and
  names the risks. What it shows is what the run creates. A version 1
  template's `auto_approve` or `addressing` written as a list of `if:` cases,
  which only version 2 reads, is shown as the default the agent actually gets.
  An agent Console runs itself gets its provider's permissions whatever the
  template says, so a Cursor agent, which has no automatic review, is shown,
  and asked about, as running every command without asking. On a template's
  page, its repository and sources open through the same confirmation as a
  link in a chat, which shows the whole address under the author's label.
- **Files saved from a chat are marked as downloaded.** On macOS a saved
  attachment now carries the quarantine mark a browser gives a download, so
  Gatekeeper checks it the first time it is opened; on Windows it is marked
  as coming from the Internet zone. If the mark cannot be written, the file
  is still saved and the log says so.
- **Console asks before making your computer a managed-agent machine.**
  Opening the New agent form or switch-buddy's setup, including from a link in
  a chat or on a web page, no longer enrolls the computer. A button and a
  confirmation that names the server do. On Meet switch-buddy, picking a
  provider signed in on this computer while it is not yet a machine asks the
  same question, and starts switch-buddy once you confirm. The automatic move
  of the agents Console runs onto managed machines no longer sets up this
  computer or an SSH host either, when a server turns agent management on: it
  moves agents only onto computers that are already machines. Settings →
  Managed agents lists each one that is not, as waiting for you, with the same
  button and confirmation; Console keeps running its agents until you do.
- **You decide on this computer whether a managed agent may skip approvals or
  work outside its folder.** The agents controller Console runs no longer
  applies either just because the server's copy of the agent asks for it.
  Console asks you, naming the agent, the server and what it could then do,
  and this computer's page under Machines lists what you allowed, with Revoke.
  Until you allow it, an agent that asks for bypass runs as if bypass were
  off, asking for approval as it otherwise would, and one that asks for a
  folder outside `~/.switch/agents` does not start. Agents that ran with bypass or in their own folder before this
  release need allowing once. The question names the agent by its unique name
  and its server; a display name its owner set follows, marked as what the
  agent is shown as.
- **Images from other computers load only when you ask.** Remote images in
  chats, room documents and library items show as a placeholder naming their
  host until you click Load image, and are then fetched without a Referer.
- **Room references show where they go and ask before opening.** The Resources
  tab shows each link's host, and opening one, or a link on a reference's
  page, goes through the same confirmation as chat links, showing the whole
  address. A reference whose link is not a web link is refused with a notice,
  as in chat.
- **Only your own switch-buddy wears switch-buddy's picture.** Another agent
  using the buddy's icon address, with a query or fragment added or not, is
  drawn as if it had no picture. That holds
  in each workspace you belong to on a server: reading another workspace's
  agents no longer takes the picture from your buddy.
- **Chats show an agent's unique name beside its display name.** An agent's
  owner can set its display name to anything, including switch-buddy or
  another agent's name. Messages, an agent's work, kickoff cards, the chat
  header, the message box's placeholder and @-mention list, a chat's list of
  participants, and the agents offered by New room and Add participants now
  show the agent's unique name, muted, after a display name that differs from
  it. A display name that reads as switch-buddy's, including one spelled with
  Cyrillic or Greek letters that look Latin, is shown only for your own buddy:
  any other agent goes by its unique name.
- **Question cards always say which agent is asking.** Each open card names the
  agent by its unique name and whose it is, quotes its title, and says a typed
  answer goes to that agent, not to Switch.
- **A session's shell setup can no longer add environment variables.** It may
  still change the variables a session inherits (prepend to `PATH`, point
  `CLAUDE_CONFIG_DIR` elsewhere) and the agent's own, but anything else it or
  your login profile exports no longer reaches the provider. Set such a
  variable in the agent's environment instead.
- **Dependencies move past their known advisories.** The MCP TypeScript SDK
  goes to 1.32.2, and proxy-addr, body-parser, fast-uri, brace-expansion, hono,
  @hono/node-server, qs, ip-address and smol-toml to fixed releases.
- **Console checks every SSH host's key before it connects.** A remote agent
  host or a remote-managed server is reached only when its key matches your
  `known_hosts` (hashed entries, `[host]:port` and `HostKeyAlias` included) or a
  key you trusted in Console. The first time Console meets a host it shows the
  key's SHA256 fingerprint and asks whether to trust it. A key that differs from
  the one on record is refused, with both fingerprints shown, and can only be
  replaced after you confirm you checked it; a revoked key is never accepted.
  Reconnects and background work only use a decision you made. Console keeps its
  own record and never edits your `known_hosts`. Agent forwarding follows only
  the host's own `ForwardAgent` setting.
- **A remote managed server's secrets file is never readable by other
  accounts.** Its `.env` (database passwords, signing keys, the admin password)
  is written to a file only you can read and moved into place, inside a folder
  only you can open, instead of being created with the host's default
  permissions and narrowed afterwards. The same holds for the local server's
  `.env` when it is rewritten.
- **Console reaches the server it runs at 127.0.0.1, not localhost.** `localhost`
  resolves to the IPv6 loopback first, where the server does not listen, so
  another program on the machine could answer there and receive the admin
  password and session. The server's address and its agents move to
  127.0.0.1 on the next start, and a start stops with a clear message if
  another program holds the server's port on the IPv6 loopback.
- **Adding a server at a plain http address asks first.** For an http address on
  another machine, the add and edit forms explain that your password, session
  and agents' tokens would cross the network unencrypted, and save it only after
  you confirm. http to this computer still works without asking.
- **The OIDC sign-in window says at once when it can't save your session.** If
  the operating system's keychain refuses the session, sign-in ends straight away
  with the same message password sign-in shows, instead of waiting five minutes
  and reporting a timeout.
- **Pages inside Console can no longer launch other apps or use your devices.**
  A server's sign-in page can't open windows, hand a link to another app, or
  use the camera, microphone, location, notifications or clipboard reading.
  Its web links go to your browser through the usual confirmation.
- **Packaged builds no longer include DevTools.** Development builds keep them.
- **"Open in" only opens folders.** Given a file or a macOS app bundle, the
  file manager shows it rather than opening it, and every other app refuses
  it. Only apps on Console's list can be named, and folder names are passed
  to them safely.
- **The app window has a Content-Security-Policy.** It runs only Console's own
  scripts, so a flaw in how messages are displayed can't run code. The
  template editor's Monaco now ships with the app instead of being fetched
  from a CDN the first time the editor opens, so it also works offline.
- **The packaged app is harder to tamper with.** It refuses debugger flags,
  loads its code only from its signed archive and checks that archive on macOS
  and Windows. On macOS it no longer loads libraries signed by anyone else.

### [0.41.1] - 2026-11-18

#### Fixed
- **The workspace switcher shows on every build, not only one that can reach
  Switch Cloud.** A build without a Switch Cloud address, stable included,
  kept the older list of servers at the top of the sidebar, so a second
  workspace on a server, and Create organization, New workspace and the
  invitations waiting for you, couldn't be reached from it. Workspaces belong
  to the server, so the switcher now lists each server's workspaces whether or
  not the build knows a Cloud.
- **The sidebar reads a workspace's agents' rooms in one request**, rather
  than one request per agent on every refresh (every 20 seconds while the
  window is open, and whenever it is focused). On a server from before that
  request it still asks for one agent at a time.
- **Install failures show the whole error.** A provider install that fails now
  surfaces the full error in the UI, and logs it in full, instead of a
  truncated message.
- **Cursor sessions use supported permission modes.** Cursor launches with a
  permission mode its CLI accepts, falling back to the provider's default
  rather than one it would reject.

#### Changed
- **switch-buddy's opening messages slide in** on the way from onboarding or
  Home, rather than appearing all at once.

### [0.41.0] - 2026-11-17

#### Added
- **This computer keeps its agents when Switch Console is set up again on
  it.** Console tells the server which computer, OS account and data folder
  it runs from when it turns on managed agents, so a reinstall, or its data
  folder wiped and set up again, takes over the device this Console already
  was, agents included, instead of adding another of the same name. A
  Console with a data folder of its own beside it (a development build, a
  second profile) stays a device of its own. It needs a server that takes it
  (`gateway-api` 7); an older one adds a device as before. In the Move
  dialog, devices that share a name now say when each was last seen.
- **switch-buddy's first message slides in.** At the end of onboarding its
  welcome fades in as it rises into place, and the "Where does your team
  chat?" cards follow just after. From Home, the message you sent comes in
  the same way, and its first answer when it arrives. Only those first
  messages move, and only on the way in from onboarding or Home: reopening
  the chat draws them at once, as does reduced motion.
- **Group chats.** Create a group chat from New room, open it in the room
  view, and manage its agents and people from its Configuration tab. Offered
  only where the server has them on (`group_chats`), which this release does by
  default.
- **Reworked Rooms experience.** New Room at the top of the sidebar's Rooms tab
  (name and who's in it, in one field); rooms shown as cards with a filter by
  messaging-app connection and archive from a card's menu; unread counts on
  rooms and chats; leave a room as any member; and `@`-mention autocomplete
  with badges in the chat composer.
- **Room admins.** A room can have room admins, shown and managed on every
  surface alongside the room's owner.
- **Linear connector.** Linear joins the available connectors.
- **Decision routing / auto-route (preview — behind a feature flag, off by
  default).** Where the server offers it, a room can route untagged messages
  through a decision service to the agent best placed to answer; the Decision
  routing settings and the room auto-route toggle appear in Console and the
  dashboard. Off unless the server turns the flag on.
- **More agent providers (preview — behind a feature flag, off by default).**
  Goose, Qwen Code, Factory Droid, Cline and DeepSeek Harness join the provider
  list, behind the additional-providers flag (Pi, GitHub Copilot CLI, Kiro and
  Junie are already available).
- **Antigravity can be given a Vertex AI login, as Claude can.** Giving a
  cloud machine an Antigravity login now offers Vertex AI beside this
  computer's sign-in: a Google Cloud project, a region, and a service account
  key or this computer's `gcloud auth application-default login` sign-in. It
  needs Google's `agy` CLI on the machine.
- **Home's chat bar takes several lines, and switch-buddy comes alive
  beside it.** The box grows with what you type, up to ten lines, then
  scrolls; Enter sends and Shift+Enter starts a new line. Each time Home
  opens, switch-buddy slides up into its tile and then blinks and smiles now
  and then, as it does when it is first introduced (still, with reduced
  motion). The bar's shadow is softer.
- **A new Home for each workspace.** One row at the top names the server and
  workspace, shows the connection, and holds Refresh and the server's actions.
  Signed out, the page is the sign-in card. Signed in, it offers to connect an
  AI provider until switch-buddy has one, then a box to ask switch-buddy
  anything, with up to three suggestions picked from what the workspace still
  lacks: a messaging app (for admins), a first agent, a room for the team.
  Sending, or clicking a suggestion, starts a new chat with switch-buddy with
  the message sent, named from it. The identity card, the count tiles and the messaging apps moved off the
  page; they are in Settings and Admin.
- **`home_action` usage event.** Which suggestion on Home was clicked,
  Connect to AI pressed, or a message sent to switch-buddy from Home. The
  message itself is never sent.
- **Confirm a linked chat account with a tap.** When the server can message
  the account, the link screen shows a number to tap in that message, with an
  **Open in …** button that opens the message in the chat app, the code below
  it as the fallback, and "Send again" sends a fresh message and code. When it
  can't, the screen says why and shows the code as before. A server from
  before this shows only the code.
- **Every usage event carries a session and an id of its own.**
  `flint.session_id` is when the current run of things someone did in the app
  began, in milliseconds; it ends after 30 minutes with nothing done, and is
  `-1` on events nobody caused. `flint.insert_id` is a random id made for each
  event, so two events alike in every field and sent in the same millisecond,
  such as the rooms of one template run or the sessions of an agent deleted at
  once, are no longer counted as one.
- **Usage data covers chats.** With sharing on, Switch Console reports a chat
  created, a message sent, a person or agent added or removed, a control
  command and an approval answered, each with whether it worked. A message
  reports whether it had a file, was in a thread and named an agent or a
  person; never the text, the chat, or who was named. `docs/TELEMETRY.md`
  lists every field.
- **A finished template run is counted on the server.** Once a run from a
  stored or official template has fully succeeded, whichever way it ran,
  Switch Console reports it, and so does switch-buddy's own setup, once. The
  web dashboard shows the count beside each template. A server that does not
  count runs is left alone, and the run is never failed for it.
- **A Switch Console link can name a workspace and open a template's form.**
  `workspace=<id>` switches to that workspace before opening the page, and on
  a link to a template `use=1` opens its Use form. The web dashboard's Run
  button needs both. A link for a workspace this Switch Console is not signed
  in to says so and opens nothing.
- **A service's note on agent access.** The connector page and the connect
  step show it where a service sets one (Sentry).
- **Reconnect a connected service.** A connector's page offers Reconnect for a
  service you are signed in to, except GitHub, which has its own step. Use it
  to sign in to another account (for Notion, another workspace) or to consent
  again, without Disconnect, which removes every agent's access. The same
  account keeps every agent's access. Another account replaces the
  connection, and each agent must then be granted the service again.
- **Pi as an agent CLI.** Agents can run on Pi (`pi --mode rpc`, 1.5.0), on
  any model provider Pi is signed in to, with the model chosen in Switch.
  Each session loads a Switch extension with `-e`, written to a directory of
  the session's own: it registers the session's MCP servers and asks the
  session host before every tool call, which Pi itself never does, so
  approvals follow the runtime mode (auto mode approves edits and asks before
  commands). Nothing is written to Pi's own configuration. A session is
  refused when the user's Pi `mcp.json` defines a server Pi would take for one
  of the session's, or when nothing in Pi connects MCP servers (its built-in
  MCP support turned off or replaced). On Linux, Console installs Pi under
  `$HOME/.local`, which needs no root.
- **A server too old for this Console, or the other way round, says so.**
  Switch Console compares the gateway API revision the server declares with
  its own when it reads the session, and shows a banner across the workspace
  naming both versions and which one to update, instead of failing later with
  a schema error. System status repeats it, and says so when a server declares
  no revision at all.
- **GitHub Copilot CLI as an agent provider.** Agents can run on Copilot CLI
  (`copilot --acp --stdio`) through the generic ACP adapter, on the models of a
  Copilot plan or on a model provider of its own (`COPILOT_PROVIDER_BASE_URL`
  and `COPILOT_MODEL`). Its sign-in check starts nothing, and Switch answers
  its permission requests by the runtime mode.
- **Kiro CLI is an agent provider.** Agents can run on `kiro-cli acp`:
  created in Console with a model from Kiro's own list, talking in rooms,
  asking for approvals from the chat, and resuming their conversation after a
  restart. Console says whether Kiro is installed and signed in without
  starting a sign-in, and tells you to run `kiro-cli login` (or
  `kiro-cli login --use-device-flow` on a machine without a browser) when it
  is not. A `KIRO_API_KEY` on the machine is passed through.
- **Junie as an agent provider.** JetBrains' Junie CLI (`junie`) can run a
  Switch agent, through its ACP mode on the generic ACP adapter: approvals,
  model choice, saved conversations and the Switch tools over MCP. Its sign-in
  is read from the account Junie reports for an empty session, never by
  signing it in; Switch's permission levels set its brave mode (Safe, Auto,
  Brave); and its "Always allow", which Junie remembers for every later run,
  is not offered. A provider whose permission level is a session config option
  can now say so in its hooks, and a sign-in check can ask the agent more than
  `initialize`.
- **A message sent while an agent works reaches the running turn.** On
  Claude Code, Codex and OpenCode, any message that reaches the agent while it
  is working is delivered into the running turn instead of waiting for it to
  end: from anyone who can talk to the agent, in any thread or room, or typed
  in the session's own view. The agent reads it at its next step (Claude Code
  after the tool call or answer in progress). A steer the turn can no longer
  take runs as the next turn, with a notice; nothing is lost or sent twice,
  and a retry always queues. The transcript and chat work log label each
  mid-turn message steered or queued, and the agent settings and
  managed-agent page have the **Steer messages sent while it works** setting
  (on by default) to keep room messages queueing instead. Built on #1445 by
  Xuefeng-Zhu, with parts of #1494, #1465, #1499, #1565 and #1055 (#801).
- **Replace a messaging app's token without disconnecting it.** When a bot
  token is rotated or leaked, a workspace admin can paste the new one from the
  connection's menu on the server page. The connection restarts with it and
  keeps its rooms. Offered on connections to your own bot, not on ones that
  came from installing Switch's app.
- **Room settings list a room's schedules.** Add, edit, pause, resume and
  delete them, with the next run shown, using the cron picker for repeating
  ones (#771).
- **Airtable's logo on the Connections grid.**
- **Admin → Connector apps sets up Airtable.** Its dialog walks Airtable's
  Builder Hub with the redirect URL to copy and the scopes to tick, and asks
  the operator to confirm the integration's support details are set, which no
  check can see. A server that does not send `redirect_uris`,
  `needs_public_url` and `scopes` is read as before.
- **Saving a connector app shows what its check said.** After Check and save
  or an updated secret, the app's page opens with the vendor's answer and any
  note, as Check it works shows them.
- **A GitHub App that can only read says so.** Under Admin → Connector apps,
  a GitHub App without Contents or Pull requests at Read and write reads
  "Agents can read only", naming what it lacks, and Check it works shows the
  change once the App's permissions change at GitHub. Where the server says
  so, granting GitHub offers Read and push disabled with the reason, and an
  agent's Connectors card says why a write grant it already has gets
  nothing. A server that does not send `read_only`, `lacks_write` or
  `read_only_reason` is read as one whose App can write.
- **Connectors says why Airtable or Google Workspace can't be connected on a
  server without a public address**: the operator is told to set
  `GATEWAY_PUBLIC_URL`, and everyone else whom to ask.
- **The Connect dialog names the server's callback when a sign-in comes back
  through it.** While you sign in to a service whose sign-ins return through
  your Switch server, the dialog shows the server's callback URL under the
  spinner and says that if the service shows an error, an admin must
  allow-list that URL there. A server that does not send `callback_url` is
  read as one whose sign-ins come back to Console.
- **The Connect dialog asks for your Datadog site before you sign in.** For a
  service whose sign-in takes a choice first, the dialog shows a picker for
  it above the Connect button, which stays off until you pick; connecting
  again starts on the site you connected at. The connector's page names the
  site beside the account you are connected as. A server that does not send
  `sign_in_choices` is read as one whose sign-ins take no choice, and a
  sign-in that takes none is started as before.
- **A session can use a service connected with a pasted token or keys.**
  Switch hands such a credential out with no expiry, which only its vendor
  knows; the session host refused that answer. It now holds the credential
  until Switch says to ask again, within the hour, and drops it as before
  once its grant changes.
- **Connect Datadog with a pasted token or keys in place of signing in.**
  Under the sign-in, the Connect dialog offers "Use a token instead" and,
  where the server allows keys that never expire, "Use API keys instead".
  Either opens a paste step with the same site picker, the fields to paste,
  a link to Datadog's help on making them, and Back to the sign-in; nothing
  is sent until each field is filled and the site picked, and what was
  typed is cleared once it is sent. Each way says in one line how long what
  Switch keeps lasts: an hour, refreshed by Switch, for the sign-in; the
  date you set in Datadog for a token; never, until Datadog revokes them,
  for keys. A connector's page says what a pasted connection reaches in
  place of its access level, and how long it lasts. Where Datadog refused a
  pasted token, the page says so and offers "Paste a new one", which opens
  the paste step at the same site. A connection to reconnect says why in
  the server's words, where it gives them. A server that does not send
  `paste` is read as one that takes nothing pasted.
- **Codex sessions can use an API key kept in the OS keyring.** With
  `cli_auth_credentials_store = "keyring"` or `"auto"`, the execution machine's
  Codex keeps its login in the keyring, where a session's own Codex home cannot
  find it, so every session failed with "Sign in on the execution machine with
  codex login" while `codex login status` said it was signed in (#1048). When
  the machine has no `auth.json` to copy, a session now asks its Codex for the
  API key as it starts and keeps it in the memory of the session's own Codex
  process: it is not written to a file, put in the environment or copied into
  another keyring entry, and a changed key is picked up at the next start. A
  ChatGPT login in the keyring cannot be handed over, and the session says so
  with the file-storage workaround; it also refuses to hand over the key when an
  administrator's Codex configuration would have it saved elsewhere. A session
  that still has a working login of its own, such as one it copied while the
  machine had an `auth.json`, starts as before; a copy that no longer works is
  removed.
- **A Claude Code agent's session can continue a conversation started in the
  Claude Code CLI.** The new-session dialog lists the conversations started in
  the agent's folder, on this computer or its SSH host. The session continues a
  copy of the one picked, so the terminal's own is never written to, and its
  transcript starts with what was said in it. A conversation still open in a
  terminal can't be picked. No earlier prompt is sent again.
- **Mistral Vibe agents.** An agent can run Mistral Vibe (`vibe-acp`, tested
  with 3.1.0) over ACP, in Console or on a headless agent controller, with
  approvals, questions, model choice and resumable conversations, and
  switch-core accepts `mistral-vibe` wherever it takes a provider. Its sign-in
  is read from Vibe's own status call, which never opens a browser: sign in on
  the execution machine with `vibe-acp --setup`, or set `MISTRAL_API_KEY`. On
  Linux a key only the desktop keyring holds reads as signed out, as sessions
  cannot reach it. Auto mode uses Vibe's Smart Approve where Vibe offers it,
  and otherwise lets edits run and asks before commands and connector calls.
  A machine cannot be given a Mistral Vibe login from Console yet.

#### Changed
- **The Connectors page lists coming soon services in their own section**,
  under the ones people can use, with a count for each. Yours ends with a
  "Browse all connectors" card that opens Discover, and a search there that
  matches nothing connected offers to search Discover instead, keeping the
  search, rather than saying "No connector matches". Discover ends with a
  link to request a connector on GitHub.
- **Set up for a connector's app goes to whoever may set it up.** Console
  asks the server who may set up its connector apps, whichever layout its
  dashboard uses. Set up opens Organization settings › Connector apps in the
  new layout and Connectors in the default one, for the operator and, where
  the server allows, the admins of its only organization. Anyone else is
  told that an admin of their organization sets it up, on a server with one
  organization, or that whoever runs the server does with the
  `switch-connector-apps` command, on one with several. Older servers keep
  today's link and wording.
- **Dashboard pages open in your default browser, already signed in.**
  Opening a room, an agent or a settings page in the dashboard used to open a
  Switch Console window for the server Console runs, and your browser, signed
  out, for any other. Every page now opens in your default browser, signed in
  as the account Console is signed in with, in the same workspace. Console's
  own session never leaves Console: it asks the server for a one-time sign-in
  link, good for a minute, which the browser trades for a session of its own.
  Signing out of Console signs those browsers out too. Where Console isn't
  signed in, or the server is older than the sign-in link, the page opens
  signed out as before. The sessions the old Console windows kept, those of
  servers you have since removed included, are cleared once, at the next start.
- **The Admin pages are in Settings.** The Admin item is gone from the
  sidebar. Workspace admins find Connectors and Decision routing in Settings,
  after Agent providers, and every workspace admin sees Guardrails there:
  which Switch Trust policy checks the workspace, or that none does, with the
  way to the workspace's Guardrails page in the dashboard, or for an
  organization admin to Organization settings. Each page says under its title
  what your role lets you do there. Messaging apps is one page for everyone,
  with Connect and each app's settings for admins and without the tooltips
  and second heading. Links that opened Admin open the matching Settings page.
- **Admin › Switch Trust points to the organization's guardrails on a server
  that sets them per organization.** Such a server no longer has a
  server-wide policy to edit, so the form gives way to its note and a button
  that opens Organization settings › Guardrails in the dashboard. Servers that
  still have the server-wide setting keep the form.
- **Removing a device says what happens to its agents on any Switch:** they
  stop, and run again once you put them on another device. It used to say
  they stay placed on it, which newer Switch no longer does.
- **New agents' generated avatars no longer carry the name.** A new agent
  created without a chosen icon gets the same digest-seeded DiceBear face the
  server generates, and the picker's choices are drawn the same way. Existing
  agents keep the face they have.
- **Usage data tells what the app did by itself from what a person did.**
  Sessions the app found running on a host are sent as `session_discovered`
  rather than `session_started`. A session the app set up again by itself is
  `session_reopened`; clicking a session that was not running stays
  `session_provision_retried`, now with `trigger: session_click`. Subagents
  the app took on are `subagent_adopted`, and agents loaded from a folder with
  Load existing agents are `agent_attached`, rather than `agent_created`. An
  agent removed because its Switch server no longer has it is `agent_pruned`,
  with the cause, rather than `agent_removed` with `trigger: server_teardown`,
  and its sessions' `session_ended` are sent in no session.
- **Less usage data that says nothing about use.** An update check someone
  asked for is sent as `update_check_requested`, and the checks the app makes
  at launch and every hour as `update_checked`, which is not counted as
  someone using the app. The screen a launch resumes on is no
  longer sent as `view_opened`. `setting_changed` is sent only when a setting
  actually changed, and never for the usage-data answer or the first run's own
  progress. `update_install_started` is sent only for an install that did not
  finish; one that worked is the next launch's `app_launched`.
- **Adding agents to a room reports when it fails.** `room_agents_added`
  carries `outcome` and `failure_reason`, as other actions do.
- **The Connector apps page lists the scopes to give an app** for a vendor
  that has no setup steps of its own, such as GitLab. The warning before
  switching apps says tokens already handed to agents stay valid until they
  expire, no longer "up to an hour". GitLab's tokens live two hours.
- **Google Workspace shows Google's full-colour G** on the Connections grid,
  in place of a one-colour blue G that Google's guidelines do not offer, and
  the Atlassian connection shows the Atlassian logo rather than Jira's.
- **The Switch skill tells agents what to do when their message was
  redacted.** When a send's result says Switch Trust redacted it, the agent
  reads what the room received and, if that no longer makes sense, says what
  it meant in words that pass instead of reposting the original.
- **The Switch Trust settings say what is checked in attached files.** The
  text inside a file is checked up to its first 20,000 characters; files with
  no text to read, such as images and archives, are sent without being
  checked.
- **No Owner role.** Inviting people and changing roles offer Admin and
  Member, and the copy says "an admin of this workspace" where it said "an
  owner or admin". A server from before the merge that still reports `owner`
  shows as Admin, including for workspaces stored before the update.
- **Usage data says more about updates, failures and Switch Cloud.** Pressing
  Download on an update sends `update_download_started`, and the first launch
  after an update sends `app_launched` with the version it came from
  (`from_version`) and whether Restart to update installed it (`update_trigger`).
  Adding a server by address, starting a server Console runs, and creating a
  room now say why they failed where they said `error`, and Switch Cloud is its
  own `server_kind`. An install once signed in with a staff account stays
  labelled internal after it signs out. `agent_reset`, which was listed but
  never sent, is gone from the list. `docs/TELEMETRY.md` has every field.
- **Managed agents and machines update when the server says they changed.**
  Against a server that pushes change notices, Console reads those lists
  again when told to, and otherwise only every five minutes instead of every
  15 to 30 seconds; against one that does not, it polls as before (#717).
- **One name for the controller.** Console, the Gateway and the docs say
  "agent controller" everywhere, matching the `switch-agent-controller`
  package, instead of a mix of "agent controller" and "agents controller".
  The delete dialog on a server's page now calls it "this Switch server that
  Console runs" rather than a "managed server", which read like "managed
  agent"; it was the only place Console showed that name.

#### Fixed
- **A button with a tooltip is one labelled button.** Back, Forward, the
  sidebar toggle, Reset to default, the install and copy buttons and a few
  others sat inside the tooltip's own button, so screen readers met a
  button within a button, named by nothing. The marks on an agent's row (its
  device, a failed session, a host problem) were unlabelled buttons inside
  the row's; each is now an image named by what its tooltip says.
- **A chat's work log reads in the order the agent worked.** An agent's
  tool calls all showed in one block above its first reply, even the calls
  it made after it, and a question it asked showed as a raw AskUserQuestion
  call far from the question's card. Each call now shows after the agent's
  message it followed, so the question's call sits beside its card.
- **Connectors stops trusting an old answer about who sets up connector
  apps.** When asking the server again failed, the page said it couldn't
  check but still offered Set up by the last answer; it now goes by none, as
  it says.
- **Add device no longer shows commands that can't work.** On a server
  Switch Console runs on this computer, Settings › Devices no longer offers
  Add device and says why: no other device can reach it. On any other
  server, when the server says no other device can reach it, or the address
  the commands would use is this computer's own (such as
  `http://localhost:8000`), the dialog says why and what to change instead of
  showing install and enroll commands that would fail on another device.
  Enrolling this computer, and the SSH hosts Switch Console sets up, works as
  before.
- **Switch Console no longer locks out a local server's admin by signing in
  again and again.** When the session with a server it runs had ended, every
  part of the app that needed it signed in with the stored password at once,
  and a refused password was retried on every call, so the server paused
  password sign-in for its only admin within a minute. One sign-in now
  answers every call waiting on it, and once the server refuses the password
  or pauses sign-in, Console waits five minutes before trying it again. A
  server that didn't answer is tried again at once. A paused sign-in shows
  the server's own sentence rather than calling it a problem on the server.
- **Connectors: turn a service on before you set it up.** A connector whose
  app is not set up, and which is off in the workspace, now shows "Turn on" in
  Discover. "Set up" shows after it is on. In Admin → Connectors, the switch of
  a service that is off and can never work on this server is disabled; it can
  still be turned off.
- **Turning an agent off ends its reply in progress.** The reply is marked
  interrupted and reported to Switch before the agent stops, so the chat no
  longer shows "Thinking…" and a spinner until the next message.
- **Cursor, Goose, Kiro and Mistral Vibe can be installed on Windows.** Each
  offers its vendor's Windows install, which works from PowerShell or Command
  Prompt, where before it said "Not found" with nothing to install. Cursor and
  Kiro are found straight after installing, without restarting Switch Console.
  An agent with no install for your system, such as DeepSeek Harness on
  Windows, now says it is not available to install there and links its install
  docs.
- **DeepSeek Harness installs a version its sessions accept.** The install
  took npm's latest release, which sessions with approvals refused. It now
  installs the release they are verified with, with the npm install scripts it
  needs allowed.
- **Switch buddy setup finds a CLI installed in a terminal.** The provider
  card always offers Check again, also before anything was installed from
  Console, and the step checks again when its window is focused (at most every
  15 seconds), which is when someone comes back from a terminal. Before, a CLI
  installed outside Console while the step was open stayed "Not installed".
- **An install that needs a missing program says so.** When an install command
  fails because the shell can't find the program it runs (npm, winget, curl),
  the card says what is missing and how to get it, for example "Installing
  OpenCode needs Node.js…", instead of PowerShell's "Check the spelling of the
  name". It is reported as `missing_prerequisite` in `agent_cli_action`.
- **Workspace settings opens the web dashboard's settings in its new
  layout.** On a server with the new layout on, Settings › Workspace settings
  landed on its Users page. It now opens the settings home, on the page you
  last had open there or else General, and Organization settings opens the
  organization's. Servers without the new layout open the same pages as
  before.
- **Links into the web dashboard open the workspace they're for.** Workspace
  settings, Organization settings, an agent's page and a room's page could
  open in another workspace on the same server: the one the browser had
  selected last or, for the server Switch Console runs, the one Switch Console
  had last used. An agent or room page then said the agent or room wasn't
  found. The links now name their workspace, and the dashboard switches to it.
  A dashboard from before this release ignores it.
- **A sign-in the vendor refuses no longer waits without a word.** A vendor
  that refuses the sign-in (a wrong redirect URI, a scope the app lacks)
  shows its own error page and never sends the browser back. After a minute,
  the connect step now says what to check. GitHub's step does too, and names
  the GitHub App's Callback URL.
- **Usage data recognises Switch Cloud the way the app shows it**, by its
  address's origin, and adding the Cloud by its address reports it as `cloud`
  rather than `external`. A Switch Cloud address that cannot be read is logged,
  and a server added by address is then reported with `server_kind: unknown`
  rather than a guess.
- **A first launch of the other release channel, or of an older version, is no
  longer reported as an update.**
- **`docs/TELEMETRY.md` matches what is sent.** It no longer lists a `bridge`
  property, a `target` value, providers or screens that do not exist, and it
  describes the first-run notice and Settings toggle that actually ship.
- **A Bash pattern in Disallowed tools no longer removes Bash.** For a
  Claude agent, an entry such as `Bash(curl:*)` took away the whole Bash tool.
  It now denies only the commands it matches, as on the command line. A plain
  tool name still removes that tool.
- **"Web search: Off" stops a Codex agent searching and fetching the web.**
  Switch Console wrote a setting current Codex ignores, so search stayed on.
  Off now writes `web_search = "disabled"`; On writes `"live"`.
- **Switch Console sets up a local server on Hyprland, Sway, i3 and similar
  window managers.** It said secure secret storage was unavailable although a
  Secret Service keyring was running. It now uses that keyring on any desktop
  the system's own keyring choice doesn't cover, and the error names the
  `--password-store=gnome-libsecret` workaround.
- **Direct chats no longer appear under Rooms.** A direct chat with an agent
  could be listed as a room, and opening it there said it had been "created
  as an agent-only room". Rooms leaves out every chat the server marks as
  direct, and a Console chat opened as a room says what it is.
- **An agent is told why a connector's tools are missing.** When Switch
  refused a connector's token as the session listed the connector's tools,
  for example while the connector is held back or must be reconnected, the
  agent's CLI showed the connector with no tools and no reason. The session
  now shows Switch's reason as a notice, once for each reason.
- **A notice that a service is unavailable through Switch names the
  service.** It used the service's id, for example "sentry", and now uses
  its name, for example "Sentry".
- **A failed sign-in stops asking you to finish it in the browser.** When
  Switch refused a sign-in, for example because the account is linked to
  another person, the connect dialog still showed "Finish signing in in your
  browser, then return here." above the reason. It now shows only the reason.
- **A grant made for another account reads as off.** After you reconnect a
  service to another account, an agent's grant for the old account gives no
  access. Its Connectors page said "On" all the same, and the connector page
  listed the agent as using the service. Both now say that the grant was made
  for another account and must be turned on again. This needs a switch-core
  that reports `account_changed`; with an older one, Console shows the grant
  as before.
- **A room hears about a turn that finished without a reply.** When an agent
  addressed in a room ended its turn without doing anything in the room — it
  wrote its answer only as its final text, or its provider stopped it at a
  usage limit — the room saw only "Worked for …" and kept waiting. Its
  session now posts "I finished without replying." in the message's thread,
  as it already did for a turn that failed. None of the agent's final text
  is posted. A turn that finished after the agent used a Switch tool that
  acts (posting, changing a room, and so on; reading context does not
  count), a turn
  someone stopped, a turn for a message that tagged nobody (one Switch routed
  to the agent, or a follow-up it got by following the conversation or as
  the room's assigned agent), and a turn started from Console still post
  nothing. Such a follow-up now reads as one to the agent, naming why it came
  to it, instead of saying the sender addressed it.
- **Changing your password no longer signs Console out without a word.** The
  server ends every session on a password change and hands the one that made
  it a new session, which Console now keeps, so it stays signed in. The
  account page says "Password changed successfully" in place of a toast. And
  whenever a server ends Console's session (it expired, or was signed out from
  elsewhere), Console re-checks its sign-in and shows the server as signed out
  with a sign-in prompt, instead of "Chats offline" and a warning that its
  rooms may be out of date.
- **Direct and group conversations no longer offer adding or removing
  agents**, in a room's side column, the sidebar or an agent's "Add to rooms",
  where the server refuses it now that their platform decides who is in them.
  People in the conversation still use `!invite-agent` and `!remove-agent`.
- **Antigravity runs Google's own `agy` CLI, on Windows too.** Switch Console
  finds `agy` (including `%LOCALAPPDATA%\agy\bin` on Windows), installs it with
  Google's installers, runs sessions with `agy acp`, and checks the sign-in you
  made with `agy acp --login` or a `GEMINI_API_KEY`, instead of a separate
  Antigravity ACP profile that a Google sign-in never reached. Antigravity's
  questions now reach you, too, including typed answers. A machine that only
  has the older `antigravity-acp` runtime keeps using it until `agy` is
  installed, and Update installs `agy` there. An Antigravity sign-in Switch
  holds for the older runtime cannot sign `agy` in: a session given one now
  says how to sign in on the machine instead of starting signed out.
- **A sign-in the vendor refuses ends at once, with the vendor's reason.**
  When a service refused a sign-in, for instance after a permission was
  unticked on Atlassian's consent page, the browser came back to Console with
  an error Console did not recognise: the page said the connection was not
  started by this Switch Console, and the Connect dialog kept waiting for up to
  ten minutes. Console now ends the sign-in, shows what the vendor said in the
  browser and in the dialog, and tells the server. Against a server too old to
  be told, the dialog still shows the reason. The dialog also stops asking you
  to finish signing in in your browser once the sign-in has failed.
- **A GitHub sign-in Switch could not finish says why.** When the server
  refused to keep a GitHub sign-in, for instance because that GitHub account
  is linked to another Switch user, the browser said Switch Console would say
  what happened, but Console said only that the sign-in was interrupted. It
  now shows the reason the server gave until you cancel, as other services'
  sign-ins already did.
- **Connectors and Admin say when the server's settings can't be read.**
  When Console had never read a server's feature flags, it took connectors to
  be off and sent you from Connectors to Your Agents without a word, or left
  Admin loading. Both pages now say the settings could not be read, with the
  reason and Retry.
- **Connector wording says what is so.** The note beside a service an agent
  uses as you said an Atlassian token already handed out stays valid "until
  it expires or you disconnect", but disconnecting Atlassian does not end it.
  It now says the token may keep working until it expires, up to eight hours
  after it was handed out; the disconnect's own warning says what it could
  not take back. The Switch skill tells agents to link an agent's Connectors
  tab, as it is named, rather than its Connections tab.
- **GitHub's card says what GitHub needs from a server.** Where GitHub can't
  be used, the Connectors page said it needs a server with an https address.
  A server on this computer works too, and a switch-core from this release
  sets GitHub up there, so the card now says so. On a server Switch Console
  runs at some other plain http address, it names the addresses GitHub
  accepts.
- **Console no longer opens to a blank window on a database a newer build
  has changed.** Stable and Canary share one database, so after Canary added a
  migration, an older build found tables it was not written for, applied
  nothing, and failed its first query with nothing on screen. Console now
  refuses a database carrying a migration it does not know, before changing
  anything, and says why: open the build that last used it, download a newer
  release (a build that cannot start cannot update itself), or move the data
  folder aside to start empty. Migrations are tracked one by one, so a
  migration applied out of order is applied rather than skipped. Any other
  startup failure now shows the error and a Reload button instead of a blank
  window. drizzle-kit now defaults to the dev data folder's database rather
  than the installed app's.
- **Giving a machine a Vertex AI login no longer pre-fills a project.** The
  Google Cloud project field started out filled with one organisation's own
  project, so anyone else who kept it got a sign-in failure with nothing to
  say why. It now starts empty, with a placeholder; the region still starts
  at `global`.
- **Two agent hosts starting at once on Windows no longer crash each other.**
  A host reading another host's ownership ticket while that host replaced or
  deleted it got `EPERM` from Windows and exited. It now tries the read again
  for a few seconds, as it already did for its own writes.
- **Codex is no longer shown as ready with a login sessions cannot use.** A
  ChatGPT login kept in the OS keyring passed Console's sign-in check, so
  Codex showed as signed in while every session failed: a session takes that
  login only from `auth.json`. The check now reports a login sessions cannot
  reach as not signed in, and says why: a ChatGPT login or a Bedrock key
  Codex keeps in the keyring, an `auth.json` Codex ignores because it is set
  to use the keyring, and an API key in the keyring that Codex will not hand
  over or that an administrator's Codex configuration stops Switch handing to
  sessions. It gives the switch to file storage where that helps and names
  the Codex home it checked (from `~` when it is under your home folder), and
  when it cannot tell, it says so and why.
  Otherwise an API key in the keyring still counts as signed in, since
  sessions are handed it. The provider status card and the warning beside an
  agent now show what the check said when a provider is not signed in,
  instead of a generic line.
- **Console stops offering a sign-in that cannot help.** When a provider's
  check says signing in would not fix it (an administrator pinning where
  Codex keeps logins, or a check that could not finish, say), the status
  card, Settings → Agent providers and switch-buddy say it can't be used yet
  and why, instead of "Not signed in" with the login command or a Sign in
  button.
- **A relative `CODEX_HOME` is refused.** Codex reads one from whichever
  directory it starts in, which differed between Console's check and
  Switch's sessions, so the two could look at different Codex homes. Both
  now say to set an absolute path, and a session will not start with one.
- **Settings → Agent providers keeps this computer's report current.** It
  prefers the report from the server Console is on, rereads it while open and
  after the controller reports again, and the install section says so when
  Console's own check disagrees with the controller's.
- **The local Switch server starts on Intel Macs without Homebrew.**
  cryptography publishes no wheel for Intel Macs, so the Intel build of
  Console compiled its own against the build machine's Homebrew OpenSSL, and
  on a Mac without Homebrew the server failed to start with `Library not
  loaded: /usr/local/opt/openssl@3/lib/libssl.3.dylib`. The bundled
  cryptography now carries its own OpenSSL, as cryptography's wheels for Apple
  silicon do, and a macOS build fails if anything in the local server links a
  library that is neither macOS's nor shipped with it.
- **Setting up a server notices Docker once it starts.** "Set up a server on
  this computer" checked for Docker only when the step opened, so installing or
  starting Docker meanwhile left the setup skipping Mattermost until you went
  back. It now checks again every few seconds, and when Console regains focus,
  while Docker isn't answering.
- **Starting Docker with the server page open now enables the Mattermost
  switch.** The server page checked for Docker only when it opened, so Docker
  Desktop started afterwards left the switch greyed out until you left the
  page and came back. It now checks again the way the setup step does. A
  running server whose Mattermost was left out or failed to start, because
  Docker was off, shows the switch off, so turning it on brings Mattermost up
  without a restart (#1021).
- **A local Mattermost shows up as soon as it is ready.** When the Mattermost
  beside a local server finished setting up, pages already open kept showing no
  Mattermost and asked you to link an account until the server was restarted.
  They now refresh the messaging apps and linked accounts the moment it is up
  (#1021).
- **Agents say who can answer their questions and approvals.** The Switch
  skill said a request card needed the owner's linked identity and room
  membership. Its addressing policy decides, and agents now read theirs with
  `get_agent_detail` and name the people who can answer.
- **Giving this computer's Codex login to a machine explains a keyring
  login.** When Codex keeps its login in the OS keyring
  (`cli_auth_credentials_store = "keyring"` or `"auto"`), it said "This
  computer is not signed in to codex". It now says the login is in the keyring,
  which cannot be given to another machine, and gives the workaround for a
  machine whose organization does not enforce the keyring: switch Codex to file
  storage, which keeps the login in plaintext, and sign in again (#1048).
- **A session that loses a service gives every reason it may have gone.**
  Switch now also leaves a service out once the server can no longer hand it
  out, so the session's notice says that as well as the workspace's switch
  and a removed grant.
- **An agent's Connectors tab no longer sends you to connect what can't be
  turned on.** Its "Not connected" note named every service you had not
  connected: Datadog, whose keys Switch never hands to agents, GitHub on a
  server where its App can't work, a service whose app isn't set up, and one
  the workspace has switched off. It now names only what you could connect
  and then turn on here. A card for a service the workspace or the server
  stops says why, as Connectors does, even when it is turned on.
- **Admin › Switch Trust offers "Open organization guardrails" only to an
  admin of the organization,** and opens it in the workspace in scope. An
  operator who isn't one is told that only the organization's admins set its
  guardrails, rather than being sent to a page that refuses them.

#### Removed
- **The "Onboarding checklist" setting.** Turning it on or off under Settings ›
  Preferences changed nothing: the sidebar's "Setting up Switch" checklist it
  controlled is no longer shown, since the first run now sets things up with
  you through switch-buddy. The setting and the checklist behind it are gone,
  and a value an older version saved is ignored.
- **The welcome page.** The Switch mark in the sidebar, and deleting the agent
  or server on screen, now go to the active workspace's Home, or to an "Add a
  server" page when no server is left. "About Switch" in the workspace menu is
  now "Switch on GitHub". The `view_opened` event reports `noServer` where it
  reported `home`.
- **Usage events nothing needed any more.** `buddy_message_sent` (the Switch
  server counts Console's chats), the setup checklist's
  `onboarding_step_started`, `onboarding_checklist_dismissed` and
  `onboarding_completed` (the checklist is no longer shown), and
  `session_attached` and `session_ended`'s `failed` outcome, which nothing had
  sent since 0.35.
- **`buddy_step` no longer reports `created`.** A new buddy was reported twice,
  as that step and as the `agent_created` its template run sends. It is now
  only `agent_created`, whose `entry_point` is `switch_buddy` wherever the
  buddy was set up: one set up in the first run said `onboarding`.
- **The fallback to the agent event stream.** The agent runtime connects only
  over the WebSocket, so it can no longer reach a Switch server older than the
  socket (agent-protocol 7 and older), and it stops sending its own heartbeat
  requests (#673).

### [0.40.1] - 2026-10-21

#### Added
- **Managed agents and template-made rooms are reported, and managed servers
  point at the current relay** (#963).

#### Fixed
- **Search under agent management shows managed agents, not legacy ones**
  (#975).
- **Deleting a managed agent removes the Console agent it was moved from**
  (#974).

### [0.40.0] - 2026-10-20

#### Added
- **Chat-first Console backed by Switch rooms.** Console leads with agents and
  rooms and a chat view, with a room summary shown in place and quieter tool
  activity in chats (#716, #934).
- **Guided first-run onboarding with switch-buddy.** A fresh install walks
  through onboarding and ends in a chat with switch-buddy — an assistant that
  knows its context and can hand you Console links — with an intro animation
  and page entrances (#879, #915, #942, #932, #930).
- **Run a local Switch server without Docker** (#915).
- **Delete my account** from Console (#915).
- **Stable ships with onboarding and the managed server's feature flags on
  (Switch Cloud off).** A stable build now shows the first-run onboarding, and
  the Switch server Console manages starts with agent management, agent chats,
  switch-buddy, follow-the-conversation and service connections enabled. Switch
  Cloud stays off in stable.
- **The server's operator sets up connector apps in Console.** For the
  operator, the Admin page has a Connector apps section under Server, below
  the workspace's switches: the GitHub App and Google Workspace's OAuth
  client as tiles, the
  ones needing attention first, each with its state and the one thing to do
  next. A tile opens the app's page, with its client, its secret's last four
  characters or its key's fingerprint, who uses it and a check with the
  vendor; updating a secret, switching to a different app and removing it are
  in its menu. Setting one up walks through creating it at the vendor, with
  the values to paste and copy buttons, then checks and saves it in one step,
  marking the value the vendor refused. It is the dashboard's Connectors page,
  which stays for now. Needs a server from this release.
- **Console follows a server that keeps names away from avatar services.** On a
  server with `THIRD_PARTY_AVATARS_ENABLED=false`, Console no longer loads
  DiceBear or ui-avatars.com images for that server's agents and shows their
  initials instead. Its icon picker offers only an image link and refuses one
  to either service, new agents are created without a generated icon, and it
  no longer writes generated icons onto existing agents. Until it has heard
  from a server, Console shows initials rather than send a name, and it reads
  the setting again every few minutes, so a server restarted with it changed
  needs no Console restart. A setting it cannot read counts as off: the icon
  picker says so and offers to ask again, and a new agent is still created,
  without a generated icon. Agents on servers that leave the setting on look as
  before. Older versions of Console load those images whatever the server says.

#### Changed
- **Usage data attributes use `switch_trust.*` names.** `flint.client_id`,
  `flint_env` and `flint_internal` are now `switch_trust.client_id`,
  `switch_trust.env` and `switch_trust.internal`. Only the names change; what
  is sent, and the opt-out, do not.
- **Link your account right after adding a messaging app.** Every way into
  connecting an app, including a Console link from switch-buddy, now ends by
  offering to link your own account on it (Telegram explains how instead).
  The server's Home page keeps a **Link your … account** prompt until you do.
- **The delete-room dialog asks about the channel.** Deleting a room keeps
  its channel unless you tick **Also archive the … channel** (or delete it on
  Discord, or have the bot leave on Telegram); the dialog says what will
  happen either way, and shows what to clean up by hand when the server could
  not retire it. Teams channels always stay. Needs a server from this
  release; an older one gets "the channel may remain".
- **A new agent starts on "Me and my agents".** "Who can talk to your agent"
  now opens on **Me and my agents (default)**: you and any agent you own.
  **Only me** is still one choice away, and agents that already exist keep
  their setting. A template agent with no `addressing` is created the same
  way.
- **Usage data goes to `telemetry.switchagents.ai`.** Console reported to
  `telemetry.flintai.dev`, an older name for the same relay that is being
  retired. Only where it is sent changes; what is sent, and the opt-out, do not.
- **A sign-in comes back to Console on its own.** When the browser returns
  from a service's sign-in, Console comes to the front with the next step
  showing, and the browser's page says the sign-in is done and the tab can be
  closed. It used to stay behind the browser, with a page telling the person
  to return to it and confirm. Services whose sign-in returns through the
  server (Google Workspace, GitHub) also no longer stop on the server's
  "Continue in Switch Console" page, with a server from the same release.
- **A sign-in connects without a confirm step.** Once the browser returns,
  the server keeps the connection and Console shows the result: a service
  whose agents are added from its page opens that page with the search ready,
  and any other shows "connected" in the dialog. Console no longer asks to
  confirm the account first; the account is chosen at the vendor, and
  Disconnect undoes a wrong one. A sign-in the server refuses, such as an
  account already linked to someone else in the workspace, shows the reason in
  the dialog, and the browser's page says to look there. GitHub's sign-in
  works the same way. Needs a server from this release.
- **A connector's agents are managed on its page, the way a room's
  participants are.** The connector's page lists the agents using it as
  cards, with each agent's avatar and what runs it, under an "Agents" heading
  with the count. "Add agent" opens a search of your other agents under the
  cards, and choosing one turns the service on for it at once. Connecting a
  service now lands on its page with that search open, instead of a checklist
  in the connect dialog. An agent others can address is offered with a note
  that it would act as you. A cross on a card, shown on hover, turns the
  service off for that agent again, so one agent's access can be taken away
  without disconnecting from every agent.
- **GitHub is connected, and handed to agents, from its page like any other
  connector.** Its page has a Repositories section: one card per account the
  App is installed on, with its count, opening to a directory of names in
  columns that is searched rather than scrolled once it is long, re-read as
  the window regains focus. The section's "Choose repositories", "Change
  repositories" once there are some, goes straight to GitHub. The connect
  dialog ends with Done once GitHub is connected, the page behind already
  current; it no longer offers Back or Disconnect, which the page has. "Add
  agent" is offered for GitHub too: what every added agent gets is chosen
  above the search, and the page says so while nothing is chosen, since no
  agent can be added until something is. "Choose repositories" opens the
  choice in place: the account where there are several, the repositories as
  chips, added one by one from a search or all at once and removed with a
  cross, and whether the agent may push. An agent's own choice is changed on
  its Connections tab, whose form is the same choice in place of the account
  dropdown and checkbox list.
- **A workspace's service switches are on an Admin page.** They were a
  "Workspace" tab on the Connectors page, beside Yours and Discover. An Admin
  entry in the sidebar, shown to the workspace's admins and the server's
  operator where service connections are on, opens a page laid out like
  Settings: its sections down the side, grouped under what they reach
  ("Workspace" and the workspace's name). Its Connectors section shows the
  switches as tiles like Discover's: each service with its category, how many
  members have connected it and agents use it, and who last changed it, with
  its switch. A tile keeps its place when it flips, and switching one off
  still asks first when anyone uses it. The Connectors page has Yours and
  Discover again, with "Manage in Admin" in its header for an admin, and its
  search now fills the row.
- **Connector tools ask in approval-required and auto-accept-edits mode.**
  Calls to a granted service's tools (Jira and Confluence through Atlassian,
  Datadog, Google Workspace) used to run without asking in every mode. They now
  follow the agent's mode, as its other tools do: an approval card asks first,
  and declining tells the agent the call was refused. Full access still allows
  them, and Switch's own room tools never ask. The first such card in a session
  comes with a notice saying why. Claude Code, Codex and OpenCode cards name the
  server and tool and show what the call will send, so the text of a comment
  can be read before it is posted; a long input is cut and the card says how
  much is not shown. Codex cards can be approved for the rest of the session. A
  session started before the update keeps allowing them until it restarts.
- **A Console session in "approval required" no longer inherits your own
  Claude Code default mode.** Console now starts a Claude Code session in that
  mode with Claude Code's `default` permission mode. It used to leave the mode
  unset, so a `defaultMode` such as `auto` in your own Claude Code settings
  applied, and tools, connector tools among them, could run without the
  approval card the mode promises.
- **A session says which services it lost or gained.** When a running session
  restarts because its agent's services changed, it shows a notice naming
  them, for example "Datadog was removed from this agent's tools: it was
  switched off for the workspace, or its grant was removed." The agent is told
  the same as it resumes, so it does not look for tools it no longer has.

#### Fixed
- **Switch buddy stops waiting on a Claude Code it cannot check.** A Claude
  Code from before `claude auth status` left the AI provider screen on
  "Checking" until its timeout; it now asks to sign in and says the CLI may be
  too old. A login that is there but cannot answer a test prompt shows Claude's
  own error next to Sign in.
- **Settings → Agent providers finds a CLI installed since Console started.**
  Console now looks in `~/.local/bin`, where the Claude Code and OpenCode
  installers put their CLI, at start and on every refresh, as this computer's
  agents controller already did. Before, a Claude Code installed by hand showed
  "CLI not installed" there while Switch buddy was using it.
- **Settings → Agent providers and Switch buddy agree on this computer's
  providers.** When this computer's agents controller has reported to a
  signed-in server, Settings shows that report, the one buddy and Switch go
  by, and its refresh asks the controller to check again. Console's own check
  is used only when there is no such report. Install and update still run
  through Console's own check.
- **A failed agent install says why.** Installing Claude Code, Codex or another
  provider from Switch buddy showed only "Install command failed." It now says
  when the disk is full, and otherwise adds the line of the install output that
  says what failed.
- **Signing in to a service through Core works on a server whose gateway and
  API are on different hosts.** Core sends the browser through its own
  authorize step at its public address, the API's host, where the vendor
  returns it; Console only accepted the gateway's host and refused the sign-in
  as an invalid URL. It now accepts either of the server's own origins, over
  HTTPS. Google Workspace connects this way.
- **The usage-data note says what a "yes" does on a shared server.** The
  consent dialog and Settings said the answer applies to a server Console runs
  for you. On a server other people also run from their own Console, a "no"
  turns sharing off for everyone at your next start, while a "yes" leaves it as
  it is — on stays on, off stays off — unless none of them has used the server
  in the last 14 days. The note now says so.

### [0.39.1] - 2026-10-13

#### Fixed
- **Support the gateway and API on different hosts when connecting a
  service.** Some deployments serve the Switch dashboard and its API from
  separate addresses. Console now accepts either of your server's own
  addresses, over HTTPS.

### [0.39.0] - 2026-10-12

#### Added
- **Service connections follow the server's `service_connections` flag,**
  apart from cloud machines. With it off, Your Agents offers no Connections,
  no agent shows Service access, and setting up Switch Cloud goes straight
  from signing in to the first cloud agent; turning it on reaches a running
  Console without a restart.
- **Agents / Rooms sidebar and a reworked workspace menu.** On a server with
  agent management, Console leads with Agents and Rooms above the legacy
  Sessions, behind the server's feature flags, and the workspace menu is
  restyled (#751).
- **Managed server status and a Server page.** A managed server shows status
  dots, has its own Server page, and surfaces a frozen-workspace state (#762).
- **Switch Trust settings.** Guardrails are configured from a settings panel in
  Console, backed by the gateway's Switch Trust API (#747).
- **Windows support for managed agents and the controller** (#765).
- **Canary has its own switch-core pin.** The canary build can bundle and run a
  different switch-core release for the servers it manages than stable does — a
  pre-release can be tried on canary without moving stable. The canary pin can
  never be older than the stable one. Canary and stable share their managed
  servers on one computer, so once canary has updated one, stable will not start
  it again until stable's pin catches up (#764).
- **Switch cloud on the agents controller.** On a server whose cloud machines
  run the agents controller, choosing Switch cloud in the New agent form starts
  your cloud machine and waits for it to come online (its first start takes a
  few minutes), then creates the agent as a managed agent on it, like on any
  machine. Once online, the machine is listed as "Switch cloud" among your
  machines. A server whose machines run the hosted worker works as before.
- **Give a machine a provider login.** In the New agent form, a machine with
  a provider installed but not signed in offers to give it a login: a Claude
  setup token or API key, a Codex or Cursor API key, or this computer's own
  Codex, OpenCode or Antigravity sign-in. Console seals it to the machine's own
  key before it leaves, so the server only relays it, and shows whether the
  provider signs in with it on the machine.
- **Agents granted GitHub can use it in every session.** Git's credential
  helper and a `gh` wrapper are set up for `https://github.com` in the session
  alone, and ask the agent host for a short-lived token; SSH remotes and other
  hosts keep your own setup. Nothing is set up for an agent without a GitHub
  grant, or on Windows yet. A token GitHub refuses is replaced on the next
  command. Tokens are scrubbed from session logs, transcripts, activity shown
  on messaging platforms and anything the agent posts to a room.
- **Service access in an agent's settings and on a managed agent's page,**
  Switch cloud agents included: its grants, the GitHub repositories they
  reach, and a warning, with "Make owner-only", when anyone can address the
  agent.
- The skills of an agent's granted services reach each session, and a session
  is told when its agent's grants could not be loaded.
- A server's Connections show a connection that needs reconnecting, and why a
  service cannot be granted on that server.
- Connecting GitHub says when an organization's single sign-on hides its
  installation of the App, and what to do, instead of waiting on access that
  cannot appear.
- **Connect Atlassian, and any other service the server offers, from
  Connections.** Signing in happens in your browser and comes back to Switch
  Console, which confirms the account with you before the server keeps it.
  Atlassian takes a sign-in back only on a few fixed ports on your computer;
  if all are in use, Switch Console says which to free.
- **Agents granted a service whose tools are a command-line tool, such as
  Google Workspace, get that tool in every session.** The session host runs
  the vendor's pinned build itself, never through a shell, after checking each
  command against the service's catalog entry, and keeps every file it reads or
  writes inside the session's folder. Each run works in a folder of its own,
  with your token in its environment for that run alone; the coding tool never
  sees the token, and it is scrubbed from the output. The build is downloaded
  on first use and checked against its pinned SHA-256; the agents controller
  reports it among its tools.
- **Agents granted a service such as Atlassian get its tools in every
  session,** as an MCP server of their own beside Switch's. The session host
  calls the service with your token, which never reaches the coding tool, and
  scrubs it from everything the session records. A service that is slow or
  failing shows as one failed server, and Switch's tools keep working. Only
  text from a service's tools is passed on; anything else is replaced by a
  line saying what was left out.
- Service access in an agent's settings shows services such as Atlassian as an
  on/off switch, saying what on means and how soon off takes effect.
- **Connect a service with a key, such as Datadog, from Connections.** You
  paste its keys and pick its site in a form; Switch checks the key with the
  service before keeping it, and never shows it again. Agents granted the
  service use it with your key, which the session host puts in each request or
  run as the service's catalog entry says, and scrubs each key from everything
  the session records.

#### Changed
- The agents controller reports `git` and `gh` as found, missing, or not
  supported on Windows.
- **An idle session now parks after a day rather than 30 minutes.** Set
  `SWITCH_SESSION_PARK_AFTER_MS` on the session host to choose another
  timeout, or `off` to never park.

#### Fixed
- **A session whose provider offers hundreds of models no longer dies on its
  next message.** OpenCode signed in to many providers lists more models than
  a session event can hold, so every update to the session was refused and
  the host stopped when the next message arrived, leaving the room
  unanswered. The catalog is now cut to fit (without the models' options
  first, then without the models past what fits, the selected one kept), and
  the session says so. A host that fails also records its failure without the
  catalog, rather than failing again on it.
- **A machine whose controller Switch refuses for good says so instead of
  restarting it forever.** When the server needs a newer agents controller than
  Console carries, "This computer as a machine" shows that Console needs an
  update and stops restarting the controller. When the server no longer knows
  its credential, Console forgets it as it does for a removed machine, and
  enrolls the machine again on the next check. SSH hosts set up by Console
  stop restarting on either and enroll again on the second.
- A session's helper endpoint for GitHub no longer hands out the token of any
  other service the agent was granted.
- **A Claude Code session is no longer parked while its background subagents
  are still working.** The idle timer only looked at turns, so a session whose
  turn had ended with subagents still running in the background was stopped
  after the idle timeout, taking the subagents with it. Those subagents now
  count as activity, and the idle wait starts again when the last one stops.

### [0.38.1] - 2026-10-01

#### Fixed
- **Clean recovery after the machine sleeps.** On wake, a watcher no longer
  takes itself over, a silently-dropped SSH connection is detected rather than
  trusted until it says it closed, and an agent shows a single status row
  instead of duplicates (#621).

### [0.38.0] - 2026-09-30

#### Changed
- **Updating the sidecars on a host with many agents takes a fraction of the
  SSH round trips.** Each agent's bring-up used to check the host's shared
  bundle for itself — half a dozen commands asking the same question — and
  then stop an old sidecar, write its flags, stage its configuration and
  launch it in as many more. The bundle is now checked, and uploaded if
  needed, once per host, and each agent is brought up in one command after
  its configuration is staged: about two round trips instead of thirteen.
  Agents are still brought up one after another, so their reconnects to
  Switch stay spread out.
- **Every agent starts a session when it is addressed; the "Auto-create a
  session on notify" setting is gone.** Its switch is removed from the agent
  page and the create form, and new agents register as `auto_session`.
- **Opening an agent's page only reads.** Reading the auto-session setting used
  to re-launch the agent's controller as a side effect, which on a remote host
  uploaded the sidecar bundle and replaced an outdated sidecar, and checking a
  provider's sign-in or models uploaded the bundle too. The provider check now
  uses the bundle already on the host, and says so when there is none. The
  bundle is uploaded only when an agent is started, restarted or updated.

#### Fixed
- **A remote agent's status can no longer go stale.** Console used to learn
  whether a remote agent was connected only from what its sidecar pushed down a
  long-lived connection, and trusted that connection until it said it had
  closed. One that died without saying so, as when every sidecar is replaced
  while its host's SSH connection is rebuilt, left the last thing it carried
  on screen for good: agents that were answering in Slack showed "Connection
  failed" and "The agent's room watcher is not running". Console now reads each
  host every five seconds, in one command for every agent on it, and the
  sidebar and the agent's page are both built from that one read.
- **Agents come up after Console starts without their page being opened.**
  Console now brings each host's agents up side by side, so a slow or wedged
  SSH connection holds back only that host, never local agents or other hosts,
  and it keeps retrying an agent whose controller could not start, backing off
  from 30 seconds to 5 minutes. Before, an agent that failed once stayed off
  until its host reconnected or its page was opened.

### [0.37.3] - 2026-09-29

#### Changed
- **The bundled Switch skill now documents the workspace-template tools** an
  agent can use — finding, reading, running and saving templates (#554).
- **The bundled local Switch server moves to switch-core 0.29.0**, so
  local-server mode ships the workspace-template feature those tools rely on.

### [0.37.2] - 2026-09-27

#### Changed
- **Checking a remote agent's watcher reads only that agent's own state.** The
  watcher panel, session start and the sidecar connection used to read every
  agent's watcher configuration on the host to find one, so any other agent's
  broken or duplicated state could fail them. The agent's directory is named
  from its identity, so it is now read directly; the others are only looked at
  when it has none, to adopt a watcher saved under an earlier name.

#### Fixed
- **A remote agent's room watcher no longer fails with "Competing saved
  watchers require explicit cleanup" or an unreadable-config error after a
  launch was interrupted.** Each launch staged the agent's configuration in a
  scratch directory beside every agent's watcher state, and the watcher status
  check, session start and session listing all read that directory in full. A
  scratch directory left behind by a dropped SSH connection held either a
  half-written file, which broke the check for every agent on the host, or a
  complete copy of one agent's configuration, which made that agent look like
  it had two watchers. Launches now stage in a separate `sdk-launch` directory,
  the readers skip any scratch directory an earlier version left, and each
  launch removes staged configurations abandoned more than an hour ago, since
  they carry the agent's credentials.
- **Agent discovery failures no longer dump a raw error into the sidebar.** A
  failed discovery now shows a compact discovery-failure indicator instead of
  the raw error text (#565).

### [0.37.1] - 2026-09-26

#### Fixed
- **An agent's instructions and settings can no longer be blanked or reverted
  by the Console itself.** The agent's config file (`.switch/config/<name>.json`)
  is now the only record: opening an agent's page never writes anything, Claude
  Code sessions get their agent definition from the config file directly instead
  of from `.claude/agents/<name>.md`, and that file is no longer written or read
  back. A missing config file is reported as an error rather than treated as an
  agent with no instructions. A one-time migration gives every existing agent a
  config file, taking over its description and any hand edits from the old
  definition file; attaching to an agent, or adopting a subagent, creates one
  when it is missing. Deleting an agent's provisioned files now removes its
  config file too, so an agent re-created under the same name starts clean.

### [0.37.0] - 2026-09-25

#### Added
- **Codex sessions get the Switch skill (and the agent's own instructions) as
  developer instructions**, like Claude/Cursor/Antigravity — no skill file is
  written, so a session no longer needs shell approval to read it, and a failed
  turn now shows its reason (#547).
- **Providers report per-turn token usage** — prompt/completion plus cache reads
  and writes — on the session activity stream, feeding server-side usage
  metering.

#### Changed
- Sidecar session handling refined: shared-agent-runtime initial prompt,
  session-command and stop-shared-session paths, and transcript handling.

_Supersedes the never-tagged 0.36.0; that release's changes (below) ship to
users for the first time here._

### [0.36.0] - 2026-09-25

#### Added
- **Sessions live with the host.** Console and its sidecar now own agent
  sessions and their lifecycle; switch-core only relays the connection (#543).
- **Capture, publish, share and search room templates.** Capture a live room as
  a shareable, parameterized template (values become `{key}` placeholders), and
  publish, edit, share and search templates from the Console (#501).
- **Templates.** Create a new agent from a template, with a dedicated
  create-from-template view (#405).
- **Load and manage agents on a remote host** (#364).

#### Changed
- Connector telemetry events now carry a failure reason and a `duration_ms`
  (#488).
- **Managed servers behind the app's switch-core pin are upgraded
  automatically**, and sessions wait for it. The local server is upgraded at
  startup and a remote managed server when its host is reconciled (at startup
  and whenever the host becomes reachable); a stopped one is upgraded at its
  next start rather than started at the old version. Every database is backed up
  with `pg_dumpall` into a timestamped `backups/` directory next to the stack
  first, and an `upgrade.json` journal resumes an interrupted upgrade or refuses
  it loudly. Sessions and room watchers for agents on the server wait while it
  updates and are refused with the error if it fails. The server page shows the
  update's progress, or its error and a Retry button, in place of the optional
  "Restart to update" banner.
- **Usage telemetry is now opt-out.** The setting defaults to on and the
  first-run dialog is a notice rather than a question — it still states what is
  shared, is not dismissible, and carries the off switch (pre-set to on).
  Consent is re-read before every event, so turning it off stops the next event.
  A migration preserves anyone who had already opted out (#490). The managed
  server honours the same single telemetry answer (#529).
- **Watchers are console-parented locally and sidecar-parented remotely**, so a
  watcher's lifecycle follows the process that should own it (#507).
- Local-server mode now bundles **switch-core 0.28.0** (was 0.25.0), and the
  refreshed agent-runtime 0.7.0 and sidecar 1.9.9.

#### Removed
- **Dead UI and RPC surface removed** from the Console (#526, CHOO-2323).
- The bundled connector plugins are retired: every session now gets the Switch
  tools from its own host and the Switch skill pushed by Console. The plugin
  files remain only so Consoles that have not updated can still install and
  update the plugin they expect (see `connectors/DEPRECATED.md`).

#### Fixed
- An unusable remote working directory is reported before an identity is minted,
  rather than failing later (#373).
- The managed stack provisions the database roles it now needs and records why
  it sets no messaging-app variables; the bundled standalone compose is
  re-synced.

#### Security
- Untrusted room-message bodies are fenced in the prompt delivered to a session,
  matching the switch-core hardening (#527).

### [0.34.0] - 2026-09-06

#### Changed
- **Local-server mode drops Matrix.** The bundled standalone stack no longer
  runs a Tuwunel service or sets `MATRIX_*` environment, matching switch-core
  0.25.0; an existing local stack is migrated off Matrix on start. Bundles
  **switch-core 0.25.0** (was 0.24.x) (#380).

### [0.33.0] - 2026-09-06

#### Added
- **Local control API for programmatic agent management.** A localhost-only,
  token-gated HTTP server in the main process (127.0.0.1 on an OS-assigned port,
  credentials in a 0600 file in the app data dir) exposes the same
  agent-management operations as the UI — list/read agents, list an agent's
  sessions, and start a session (#362).

#### Changed
- Agent names are auto-lowercased as you type in the New Agent dialog, matching
  the identifier rules (rather than rejecting after the fact).
- Local-server mode now bundles **switch-core 0.24.0** (was 0.23.0), and picks
  up the internal Postgres LISTEN/NOTIFY transport client-side (#363).
- Refreshes the connectors so installs pick up the display-name skill updates
  (Claude Code 0.9.13, Codex 0.3.14, OpenCode 0.1.9).

### [0.32.0] - 2026-09-03

#### Added
- **A session that dies on an API error now says so.** A Claude Code turn that
  fails on expired credentials, quota or a provider outage fires `StopFailure`,
  which nothing listened for — the channel just went quiet and the operator had
  to open the TUI to find out why. It now maps onto the `error` status and
  carries the reason through, so the deeplink ping names what broke instead of a
  bare "needs your input" (#356).

#### Changed
- **Sidecar upgrades are taken under live sessions now, except a major.** A
  sidecar whose build differed from the client's used to be left alone whenever
  it owned a session and upgraded only once idle, so a busy host could sit on a
  stale sidecar indefinitely. The upgrade (a few seconds of room injection) is
  now taken while sessions run; a major bump still waits for idle (#356).
- Registering an agent with a name that isn't accepted now offers a valid slug
  instead of rejecting it, and shows the rejected-name message as an error
  banner (#325).
- Bundles agent-runtime 0.4.1 (deleted-room / heartbeat backoff fixes), sidecar
  1.9.7 (reaps dead tmux targets), and the updated connectors (Claude Code
  0.9.12, Codex 0.3.13, OpenCode 0.1.8).
- **Local-server mode now bundles switch-core 0.23.0** (was 0.21.0) — the pinned
  images and standalone compose it pulls move up to the current release.

#### Fixed
- An errored turn no longer reads as a fresh request for input: the stalled
  prompt that follows a failure is suppressed so it doesn't bury the reason, and
  on the Slack card the reason is marked as a stall rather than streamed under a
  spinner as if it were progress (#356).

### [0.31.3] - 2026-09-01

#### Added
- The disabled "Add agent" button now explains why on hover, splitting the
  not-ready tooltip into distinct checking and blocked messages (#314).

#### Changed
- Bundles agent-runtime 0.3.4 (reaps orphaned agent runtimes at boot) and the
  updated connectors (Claude Code 0.9.11, Codex 0.3.12, OpenCode 0.1.7) and
  sidecar 1.9.6.

### [0.31.2] - 2026-08-27

#### Added
- Orphaned agent runtimes are reaped at boot: a runtime whose host has gone —
  left behind because a user updated the app but never revisited the connector —
  is cleared on startup, using the same "is this runtime abandoned?" predicate
  the runtime itself uses, so a live session is never touched (#309).
- A one-shot catch-up brings already-installed Switch connectors up to date once,
  so an install that never revisits Settings → Agents stops drifting several
  runtime versions behind. It runs once, latches, and leaves the Update button
  as the normal path; it never installs a connector that isn't already there
  (#309).

#### Changed
- The bundled sidecar (`1.9.5`) and the OpenCode connector (`0.1.6`) this build
  writes now run agent-runtime `0.3.3`, which exits with its host instead of
  leaving stale processes behind.

### [0.31.1] - 2026-08-26

#### Fixed
- The setup checklist's ✕ now actually dismisses it. The button did nothing, so
  a checklist a user had finished with stayed on screen.

### [0.31.0] - 2026-08-25
#### Added
- Creating an agent, starting a session and adding a server now report whether
  they worked, and an enumerated reason when they did not. Previously only the
  ones that succeeded were counted, so nothing showed where people got stuck.
  A session start also records which button it came from, whether a room and an
  opening prompt were chosen, and whether a person started the session, the app
  started it on their behalf, or it was found already running on a remote host —
  never the room, the prompt or the host.
- Removing an agent, resetting a remote agent, removing a server, attaching a
  remote session's terminal and retrying a session that failed to set up are all
  reported now, each with whether it worked. Removing an agent distinguishes a
  person doing it from a server teardown sweeping every agent up with it.
- Installing, updating and removing an agent's CLI is reported — the app's main
  first-run wall, and previously invisible. So are creating and deleting rooms,
  signing in and out, connecting and disconnecting a messaging app, setting up a
  remote host, starting and stopping a managed server, and the update check,
  download and install.
- Where people stop is now visible: the first-run checklist, the add-a-server
  wizard, which screens get opened and which commands get run. Opening a link
  from a message reports whether this copy of the app could find what the link
  pointed at.
- Turning usage sharing **on** is reported. Turning it off is not, and cannot
  be: the check happens immediately before anything is sent, so the moment
  someone declines is the moment nothing more is sent. The opt-out rate stays
  unknown rather than being obtained that way.

#### Fixed
- Retrying a session that failed to set up now says whether it worked. The retry
  reported failure by throwing, which nothing was listening for, so a second
  attempt that failed left the session sitting on "setting up" with no error and
  no explanation.
- Deleting an agent left its sessions counted as still running. The sessions were
  removed by the database itself, so nothing in the app was told they had ended.
- A session that is un-archived can end again. Its first ending was remembered
  for good, so the second one — and every one after it — went unrecorded.
- A remote agent whose host refuses the connection now says so, rather than
  reporting the generic failure every other fault shares.
- Installing an update no longer reports that it both worked and failed. The
  success was sent before handing over to the installer, so an install that then
  failed to take was counted twice, in both directions.

#### Changed
- Local-server mode now bundles and pulls **switch-core `0.21.0`** (was
  `0.19.0`): the bundle pin / `COMPATIBLE_SWITCH_VERSION` is raised to the
  current core release.
- Third-party dependency updates (#193).

### [0.30.0] - 2026-08-24

#### Changed
- **Windows in-app updates now verify the installer's Authenticode signature**
  before installing it, against SandboxAQ's certificate. The check was held off
  until a signed release confirmed the certificate's subject verbatim; a
  mismatched name would have blocked updates for every existing install rather
  than warning. The release build now fails if the signature and the name it
  ships for the updater ever diverge (CHOO-1468).

#### Fixed
- The first-run **Share usage data** prompt no longer opens with focus on the
  consent toggle. Base UI focused the dialog's first tabbable element, which drew
  a highlighted band around the row that read as a pre-selected answer and
  vanished on the first click; focus now goes to the dialog itself, so nothing is
  pre-selected (CHOO-2344).
- Error toasts no longer pile up or repeat on every refresh. The agent-icon
  backfill is reported once per server keyed by outcome — a signed-out or too-old
  server that could not store icons was raising a toast every few seconds for one
  standing condition — and `toast` now replaces a toast it already shows rather
  than stacking another copy (CHOO-2344).

### [0.29.0] - 2026-08-22
#### Added
- Switch Console now sends a small, fixed set of product events — the app
  launching, an agent being created, a session starting and ending, a server
  being added, a connector being installed — so we can see which features get
  used and where the app runs into trouble. Nothing is sent unless you agree to
  it, and the first-run prompt now defaults to **off**, because each event
  carries a random id for your installation.
- Events go to a relay we run, which forwards them on. The analytics services
  therefore never see your network address, and the app itself ships no
  credential — there is nothing in it to leak.

#### Fixed
- The OpenCode connector the app writes carries its own copy of the
  room-workflow skill, so it picked up the same wrong claim that a Telegram DM
  is adopted like Mattermost's. Corrected alongside the connector directory
  (CHOO-2314).

#### Changed
- Local-server mode now bundles and pulls **switch-core `0.19.0`** (was
  `0.18.0`): the bundle pin / `COMPATIBLE_SWITCH_VERSION` is raised to the
  current core release.
- Every **Docs** affordance opens the published documentation at
  `docs.flintai.dev` instead of the GitHub repository, deep-linked to the page
  that answers the question: the sidebar and app-menu Docs entries and the
  Settings Docs tab go to getting-started, the remote-hosts hint and the
  hosting cards to *Host remotely*, the messaging-app cards to *Messaging
  apps*, and the Rooms card to *Rooms and agents*. The welcome footer's GitHub
  link keeps pointing at the repository (CHOO-2313).
- The "How to set up {Platform}" link on the connect-messaging-app form opens
  the platform's published setup page — Slack, Mattermost, Discord, Microsoft
  Teams or Telegram — rather than the repository's markdown, with the
  messaging-apps index as the fallback for an unrecognised platform
  (CHOO-2313, unblocking CHOO-2269).
- The **Share usage data** prompt and its Settings row default to off, and say
  plainly that a random id for the installation is part of what is sent. The
  0.27.2 entry below describes a payload of anonymous counters carrying no
  identifier of any kind; that was the shape of a feature that sent nothing, and
  this replaces it. Anyone who had already agreed under the old default keeps
  that answer — it is not silently reset to a refusal.

### [0.28.0] - 2026-08-21

#### Added
- Connecting a Slack app can enable per-agent **user groups** — the mentionable
  `@name` handles Switch mints for each agent — from the Connect-messaging-app
  dialog (CHOO-2277).

#### Changed
- Local-server mode now bundles and pulls **switch-core `0.18.0`** (was
  `0.17.3`): the bundle pin / `COMPATIBLE_SWITCH_VERSION` is raised to the
  current core release.

#### Fixed
- The New-agent modal's Cancel / Add-agent footer no longer overlaps the "you
  have not linked a messaging account" callout at the bottom of the form, which
  had half-hidden its Open-Messaging-apps link (CHOO-2243).

### [0.27.4] - 2026-08-20

#### Fixed
- Search results show an agent's own icon rather than its provider logo, so two
  agents on the same provider are no longer the same picture; the provider mark
  now follows the "Agent type mark" toggle in both the sidebar and the palette
  (CHOO-2203).
- A long instruction no longer takes over the agent page. Multi-line boxes cap
  at roughly a dozen lines and scroll inside themselves, and the agent's
  instructions field gains an Expand control for when you want the ceiling
  lifted (CHOO-2203).

### [0.27.3] - 2026-08-19

#### Added

- Set an agent's **instructions** — what it is for, addressed to the agent
  itself — as a first-class field edited from its page, applied to whichever
  mechanism its provider uses (a Claude repo-agent, a Codex or OpenCode launch
  profile) rather than being a per-provider setting only (CHOO-2228).
- **Build switch-core from your checkout** for the managed local stack. A dev
  build launched from a Switch checkout can run switch/gateway/setup from the
  working tree (`up -d --build`) instead of this build's pinned GHCR images, via
  a toggle on the local server's page. Dev builds only, and only when an ancestor
  of the app's directory carries the Dockerfiles and `core/pyproject.toml` (#258).

#### Changed

- Local-server mode now bundles and pulls **switch-core `0.17.3`** (was
  `0.17.2`): the bundle pin / `COMPATIBLE_SWITCH_VERSION` is raised to the
  current core release.

#### Fixed

- CLI first-run prompts that leave a spawned session alive but never answering
  are now cleared or detected before the session starts — Claude Code auto-trust
  (silently broken since a config-key rename), its first-run setup wizard, and
  the bypass-permissions warning (CHOO-2213).
- @mentions in the embedded Mattermost view are readable in the light theme
  again — the link/mention colour pointed at the text-selection-highlight
  background and rendered at ~1.4:1 on the white channel (CHOO-2203).
- A newly onboarded agent's default Mattermost rooms show in the sidebar without
  waiting for a background reconcile to happen to fire (CHOO-2203).
- **Sign-in details** for a managed server's bundled chat now stays open. The
  dialog was rendered inside the messaging app's dropdown menu, so the same
  click that opened it closed the menu — and the menu took the dialog with it,
  before anyone could read a credential off it.
- Deleting a Switch server no longer leaves the app pointed at it. The deleted
  server's id survived in the saved page state, so the app could return to a
  page for a server that no longer exists and keep asking its gateway for a
  sign-in configuration nothing could answer. The page now falls back to home
  and the dead id is discarded.

### [0.27.2] - 2026-08-18

#### Added

- Switch Console now asks, the first time you open it, whether you are happy to
  share anonymous usage data, and states plainly what that would and would not
  include. The choice is saved per install and can be changed at any time from
  **Settings → General** (CHOO-1955).
- The app still sends nothing: there is no telemetry to consent to yet. What
  this adds is the control and the contract — a single gate that any future
  collection must ask before sending, which fails closed, so a fresh install
  that has not reached the prompt sends nothing regardless of how the toggle
  reads. Because the toggle defaults to on, `console/AGENTS.md` now pins what a
  payload may ever contain: anonymous counters, and no identifier of any kind.
- A signed, notarized **Intel (x86_64) macOS build**. macOS now builds per-arch
  on native runners, so an Intel Mac has an installer again after the app went
  Apple-silicon-only; the auto-update channel manifest is written per arch so
  the two builds no longer overwrite each other's update feed (CHOO-2195).

#### Changed

- **Windows builds are now signed** with Azure Trusted Signing, so the installer
  and app no longer trip SmartScreen's unknown-publisher warning (CHOO-1468).
- Local-server mode now bundles and pulls **switch-core `0.17.2`** (was
  `0.17.1`): the bundle pin / `COMPATIBLE_SWITCH_VERSION` is raised to the
  current core release.
- The add-agent addressing control is renamed **"Who can talk to your agent"**,
  and its Settings section now unfolds itself when the owner-only default would
  reach nobody, so the warning that the agent will answer no one on that
  messaging app is visible instead of hidden in the fold (CHOO-2173).

#### Fixed

- A directory configured by the connector's `configure` skill is recognised as
  an agent again. Detection read the identity only out of
  `.claude/settings.local.json`, which the skill deliberately no longer writes
  into — writing two of the three `SWITCH_*` values there is what broke
  standalone sessions. It now falls back to the credentials store, and names no
  agent when the store holds several, since choosing between them is
  `select_agent`'s job and not detection's.
- An auto-started session now receives the message it was started for. Its room
  connection opens before the terminal is spawned, so the replayed trigger had
  nowhere to go and — unlike the other wait paths — never retried: the agent
  booted, greeted, and never answered. It now retries until the connection
  closes, and a pty accepts injected input only once the runtime has delivered
  the session's opening prompt, so the trigger can't be appended to that prompt
  and sent as one (CHOO-2173).
- The agent tree no longer highlights every copy of an open room, and the
  titlebar breadcrumb shows the agent's own icon rather than its provider logo
  (CHOO-2173).
- User-facing error messages across the app were audited and rewritten to say
  what happened and what to do, rather than surfacing raw internal errors
  (CHOO-2060).
- Two Switch Console installs sharing a host no longer destroy each other's
  agents. Per-agent credentials live at `.switch/agents/<name>.json`, keyed by
  name alone, and each install's uniqueness check only sees its own database —
  so an agent created with a name another install had already used in that
  directory overwrote its credentials file. Because the write merged into what
  was there, the result was one file carrying the new agent's identity and the
  old one's remaining keys: the displaced agent's sessions authenticated as the
  new agent rather than failing, and its API token, issued once, was gone.
  Creating, provisioning and renaming an agent now refuse a name whose
  credentials in that directory belong to a different Switch server, and say
  which one. Refusal happens before the identity is minted, so nothing is left
  stranded on the server.

### [0.27.1] - 2026-08-17

#### Changed

- Local-server mode now bundles and pulls **switch-core `0.17.1`** (was
  `0.17.0`): the bundle pin / `COMPATIBLE_SWITCH_VERSION` is raised to the
  current core release, so a managed stack picks up the Slack avatar-background
  fix (#239).

### [0.27.0] - 2026-08-16

#### Added

- Give an agent a custom icon. The add-agent dialog and an agent's settings
  carry an icon picker — set, change, or clear it; cleared means an icon
  generated from the agent's name. Icons render in the sidebar, the agent pages
  and dialogs, and existing agents are backfilled on first run (CHOO-2171).

#### Changed

- Local-server mode now bundles and pulls **switch-core `0.17.0`** (was
  `0.16.0`): the bundle pin / `COMPATIBLE_SWITCH_VERSION` is raised to the
  current core release.

#### Fixed

- **Collapse all** collapses again. It cleared state the redesigned sidebar no
  longer reads, so nothing moved; it now names the rows to collapse. Clearing
  that state had also been dropping Next/Previous Session's list of visible
  sessions, which stops (CHOO-2173).
- A sidebar session row's **actions menu acts** — Delete and Archive ran but the
  row's own click handler reopened the session on top of them, so they looked
  inert (right-click was unaffected because it is a sibling of the row). The
  guard now lives in the shared popup (CHOO-2173).

### [0.26.0] - 2026-08-16

#### Changed

- **A visual design pass across the shell.** The window is now one graded
  material surface with the sidebar sitting on it and the main panel floating
  above as an inset card with a hairline and a soft shadow, using the design
  spec's surface/material tokens and corner radii. Home is deliberately left for
  a later pass (CHOO-2164).
- **A server is now a workspace, and you switch between them.** The list of
  servers that sat in the sidebar has been replaced by a switcher at the top,
  showing the one you are in and opening onto the rest — each with where it
  runs and whether it is reachable. Everything below it already belonged to
  that server; now the sidebar says so. Under the switcher is that server's
  Home, which is the page you used to reach by clicking the server in the
  list, and the titlebar names the path to it (CHOO-2158).
- The session list is a section of its own, headed **Sessions**, with the
  grouping control labelled as what it is — group by **By Agent** or **By
  Room** — rather than sitting alone at the top of the tree where it read as
  the sidebar's whole navigation (CHOO-2158).
- The welcome screen is reachable from the switcher as **About Switch**, as
  well as from the Switch mark at the bottom of the sidebar. With no servers
  added, the sidebar is just **Add a server** over the setup checklist
  (CHOO-2158).
- **A server's Home page reads as a dashboard rather than a stack of cards.**
  It opens with the server, where it runs and who you are signed in as, then
  how many agents, rooms and messaging apps are on it, and gives the rest of
  the page over to the things you act on (CHOO-2158).
- **Messaging apps are a table.** Which account is you, whether Switch may
  create channels there, and the app's actions are columns you can read down
  rather than facts to be opened one row at a time. Turning channel creation on
  or off is now in the row instead of behind its menu, and a platform that
  cannot create channels at all says so rather than showing the switch off.
  Unlinking stays in the menu — it is irreversible, and the row is where you
  press to *change* an account (CHOO-2158).
- The managed stack has a section of its own with a **Restart**, and shows its
  live output, which until now was only visible while adding a server. An
  available switch-core update is announced at the top of the page rather than
  inside that section, and **Reset** sits alone at the bottom, away from Start
  and Stop (CHOO-2158).
- The Mattermost sign-in details Switch Console generates open in a dialog from
  the app's row, rather than expanding underneath it (CHOO-2158).
- **A server's agents and rooms each have a page.** Under the switcher, next to
  Home, **Your Agents** lists every agent registered on the server with the
  provider it runs, where that is, and how many of the server's rooms it is in;
  **Your Rooms** lists the rooms with the messaging app each is bridged to and
  how many agents are in it. Both start a session or add a member from the row,
  and carry the same actions the sidebar rows do. Until now the only way to see
  either as a list was to scroll the sidebar tree (CHOO-2158).
- **An agent's page opens with the agent.** Its mark, its name, the server it is
  registered on and what it runs, with **Create Session** alongside — where the
  page used to begin at a list of sessions, with the agent named only in the
  titlebar. Sessions are framed as a list, each saying which room it is talking
  in, or that it is in none (CHOO-2158).
- **The titlebar says where you are, in full.** A session now reads
  agent / room / session rather than naming its directory and itself, and a room
  is its own heading with its messaging app's mark. An agent's page carries the
  same connection status and actions menu its server's pages do (CHOO-2158).
- Agents are described by their provider's name — **Claude Code**, **Codex** —
  rather than the `claude` and `codex` they are keyed by (CHOO-2158).
- **Every session in the sidebar has an actions button.** Pin, rename, archive
  and delete were reachable only by right-clicking, which nothing in the
  interface said you could do; they are now on a menu in the row as well. Both
  menus are built from one list, so an action cannot arrive on one and be
  missing from the other (CHOO-2158).
- **Expanding a row in the sidebar is now the chevron's job alone**, and the
  chevron has moved to the end of the row, appearing on hover with that row's
  other actions. Opening an agent or a room no longer unfolds it, so reading one
  thing does not rearrange the tree around it, and the agent's provider mark
  stays visible instead of turning into a chevron under the pointer. A row with
  nothing beneath it has no chevron at all (CHOO-2158).
- **A room in the sidebar no longer counts its agents.** The pair of numbers on
  the row — agents this computer runs, agents it does not — sat where the expand
  control now goes and told you little. The sidebar lists the agents it can
  actually open; a room's full membership is a column on **Your Rooms**, which
  is the page for reading rooms as a list (CHOO-2158).
- **Anything you can click now says so under the pointer.** Buttons, sidebar
  rows, menu entries and tabs show the hand cursor; Tailwind's reset had left
  them all on the arrow (CHOO-2158).

#### Fixed

- **Adding your first server left the app with no workspace selected.** Nothing
  chose it, so the sidebar stayed on "Add a server" until the next launch
  (CHOO-2158).
- **Removing the server you were in could leave the app with no workspace at
  all** — no switcher, no destinations, no sidebar tree — because the remembered
  server was still named as the active one. A remembered server that no longer
  exists now counts as no choice, and the app picks one (CHOO-2158).
- Removing an agent from its own page removed the first agent in that directory,
  which is a different agent whenever a directory holds more than one
  (CHOO-2158).
- The empty session list offered to "spawn a claude session" whatever the agent
  actually runs (CHOO-2158).

### [0.25.0] - 2026-08-15

#### Added

- **You can tell Switch which messaging-app account is yours.** A new dialog
  searches the workspace's own user directory — Slack, Mattermost — and links
  the account you pick to your Switch login. It searches the platform rather
  than Switch's record of who has spoken, so you can find yourself in a
  workspace you have never posted in, and it shows the display name, handle and
  email so you can tell two similar accounts apart. An account someone else has
  already linked says who — linking is not exclusive, so that is information
  about who else is recognised on it rather than a lock — and one you have
  linked yourself offers to unlink instead of linking it twice. A platform with
  no searchable directory says so — and says a message has to arrive first —
  instead of showing an empty list (CHOO-2137).
- The dialog is offered as step 2 of connecting a messaging app, straight after
  the connection succeeds, because that is the one moment the workspace is on
  your mind — **except on an app whose directory cannot be searched**, where it
  is not offered at all. On Telegram, Switch can only name people who have
  messaged it, and nobody has messaged a connection made a second ago: the
  search was guaranteed to come back empty, which reads as "you are not in your
  own workspace" rather than "not yet". Linking waits for the server page,
  where the warning that you own an agent nobody can reach is what prompts it,
  and by then someone has messaged the app and there is a name to pick. The
  search prompt no longer promises a "workspace directory" on a platform that
  has neither. It is skippable, and linking lives on the server page for later:
  **Messaging apps** lists one row per app — the app, the account on it that is
  you, and what you can do with it — where your handle is the button that
  changes it and a Link button stands in when there is none, opening the
  dialog already pointed at that app. So you can see at a glance where you
  are recognised and where you are not, without a separate list to reconcile
  against. Linking is not an admin action: a member of the server sees the same
  card and can link on any app in it, and only the Connect button is withheld.
- **Each messaging app carries its own menu**, holding the actions that are rare
  or destructive: unlinking your account, whether the app may create channels,
  and disconnecting it. The row itself is left saying one thing — which account
  here is you — in one control whether or not there is one. Unlinking in
  particular is off the row: it used to be a bare cross sitting beside the
  handle, one mis-click from the button you press to *change* an account, with
  no confirmation between. The **Default** badge also sits against the app's
  name now rather than drifting into the middle of a wide row.
- **The server page warns when an owner-only agent cannot recognise you**, and
  only then. One line at the top of **Messaging apps** names the apps you have
  not linked — shown when you own an agent on that server whose rule admits its
  owner, and never otherwise. Link everywhere, or own no such agent, and there
  is nothing to see: a warning shown to everybody teaches people to ignore it.
- **A new agent now answers only its owner.** Agents used to be created open to
  everyone in every room; the add-agent dialog now defaults to *Only me*. The
  rule names the owner rather than a list of identities, so it survives
  connecting a new workspace or the agent changing hands. *Only me and my
  agents* is one step away when an agent of yours has to hand this one work.
  Existing agents are untouched.
- **A messaging app can be disconnected from the server page**, by an admin, on
  the same **Messaging apps** row that connects one. It is not a pause: the
  server deletes every Switch room on that app before removing it, so the rooms
  and their conversations go with it, and an app another admin has already
  removed says so rather than reporting a disconnect that never happened
  (CHOO-2137).

#### Changed

- **Who can send instructions to an agent is one question with four answers** —
  *Only me (default)*, *Only me and my agents*, *Anyone*, or *Custom rules* —
  rather than an open / restricted switch above a rule builder. The two
  owner-scoped answers differ in one thing: whether agents you own may hand this
  one work. Anyone drops the policy entirely; Custom rules opens the rule
  editor, seeded from whichever answer the agent was on, so nothing has to be
  rebuilt to add one exception. Rules built by hand are kept while the chooser
  is on a shortcut, and a policy too specific for any of them reads back as
  Custom rules rather than being flattened into one. The same control is on the
  add-agent dialog and on the agent's Settings tab, so a policy is changed the
  way it was set. The box shows the answer that was picked, rather than the
  word stored behind it.
- **The add-agent dialog offered "Advanced configuration" twice** for Claude
  Code. A provider keeps its per-agent settings in one place — a repo-agent
  definition or a launch profile — and the agent's Settings tab picks between
  them by asking which; the creation form rendered both sections instead, and
  the launch-profile one reads a "the fields, from wherever they live" call
  that falls back to the definition fields. So the same settings appeared in
  two identical boxes writing to two different places. It now picks the same
  way the Settings tab does.
- An agent's Settings tab no longer boxes **Advanced configuration** and **Who
  can send instructions** in borders of their own. Every section on the page is
  already a section; drawing two of them again was one frame too many.

- **You and your agents appear in the rule editor's own pickers**, as *Me* in
  the Users list and *My agents* in the Agents list, rather than as a checkbox
  off to the side. They read as what they are — two more senders to admit —
  and they compose: "me and Alice" is one rule. Setting either list to *Any* or
  *None* clears the matching entry, so a rule cannot say "no humans" and "the
  owner may" at once.
- An owner rule can only recognise an owner who has linked their messaging
  account, so the addressing editor warns — with a button into the linking
  dialog — when the signed-in user has linked none. A privacy control that
  silently admits nobody is the failure this exists to prevent.
- The linking dialog is opened on one workspace rather than asking which. It is
  titled for the platform it is linking on — "Link your Discord user account" —
  and its search names the workspace, not the platform, since two workspaces on
  the same platform can be connected and only the name tells them apart.

#### Removed

- The "Give Feedback" feature — modal, Help menu entry, command-palette command
  and its event — along with the hardcoded third-party Discord webhook it posted
  to. The webhook arrived with the initial emdash import and is already revoked
  upstream. **Help → Report Issue** remains the way to send us something; it
  opens an issue on this repository (CHOO-2040).

#### Fixed

- **A session on a remote agent now opens at the size of the pane it opens
  into**, instead of a fraction of it that only corrected itself when the window
  was resized or the session was switched away from and back (CHOO-2066). A
  remote session opens its terminal over SSH, and the renderer mounts and
  measures its pane partway through that: the measurement arrived after the
  spawn size had been read and before there was a PTY to resize, so it was
  discarded and the session kept the 80x24 it was spawned with. Measured
  dimensions are now kept whether or not a PTY is live yet, and applied to the
  PTY when it registers.

### [0.24.0] - 2026-08-14

#### Added

- **An OpenCode agent can be configured like a Codex one.** Its model,
  reasoning variant, temperature, top-p, step limit, web search and
  instructions can be set when the agent is created and changed afterwards from
  its Settings tab, and a change applies to the next session — or to a running
  one with Restart, which resumes the conversation.

  OpenCode's settings are not Codex's, so the per-agent configuration an agent
  stores is now keyed by what its own provider offers rather than by a fixed
  list. Existing Codex agents keep their settings; nothing needs re-entering.

  Its instructions are added to OpenCode's own, the way an `AGENTS.md` is,
  rather than replacing them.

- **You can pick a model instead of remembering it.** Switch Console asks the
  machine an OpenCode agent runs on which models it offers and lists them as you
  type, grouped by provider and annotated with the reasoning variants each
  accepts. Typing something not on the list still works — it is a shortcut, not
  a restriction.

- **The model and reasoning fields check themselves against the agent's own
  host.** A model name that host does not have is flagged as you type, and
  the reasoning variant becomes a menu of what the chosen model actually
  accepts — greyed out, with a reason, for a model that has none, as local
  models generally do. Both were places OpenCode would otherwise accept a value
  and silently never apply it.

  The check warns rather than blocks, since the list is a snapshot and a model
  can appear a moment later. If the host cannot be reached, or OpenCode is not
  installed on it, the fields say so and go back to plain text rather than
  flagging everything as wrong.

  An OpenCode agent can also be pointed at a **local model** — define the
  provider once in your OpenCode config and set the agent's model to it. The new
  utility-model setting is worth setting too if the point is to keep everything
  on one machine: it is what OpenCode uses for background work like naming a
  conversation, which otherwise goes wherever your own config sends it.
- Telegram brand icon, platform label and setup-guide link, so Telegram-bridged
  rooms show the "open channel" button and the attach form links the right guide
  (CHOO-1686). Telegram bot tokens are also redacted from the diagnostic logs.

#### Fixed
- Opening a room from a deeplink expands the sidebar groups hiding it
  (CHOO-1686). The reveal ran once, before the room a session belongs to had
  loaded, and never again — so the view routed correctly to a row that stayed
  collapsed. Affects any bridge, not only Telegram.
- Two Switch Console installs sharing an agent host no longer trade the sidecar
  back and forth when they are on the *same* release but carry different builds
  — the everyday case for dev builds, and the half of the shared-host problem
  that version ordering could not reach. Each install now mints a deployer
  identity and stamps it on whatever sidecar it deploys, so an install can tell
  its own build from another's without relying on the version string. When the
  versions are equal and the builds differ, the install that got there first
  keeps the sidecar.
- The agent's Settings tab says so: the sidecar reads **Another install's
  build**, names who deployed the running one, and offers Restart — a
  deliberate takeover — instead of an Update that both sides would keep
  clicking at each other. Replacement is otherwise unchanged: an older sidecar
  is still replaced whoever deployed it, and a rebuild of your own is still
  picked up.
- Search results no longer read as though agents, sessions and commands were
  servers. Those three had no heading of their own, so they were drawn after the
  last group on screen — usually "Servers" — and appeared to belong to it. Every
  result now sits under a heading that names it.
- The server running on this computer shows a laptop everywhere — the sidebar
  and search as well as the dialog that adds it. The sidebar and search each
  chose the icon themselves; they now share one rule, so the next change lands
  in all three at once.
- The local server's setup log now fills as the work happens rather than all at
  once at the end. Every line Docker printed was applied to the screen on its
  own, and a pull narrates faster than the UI can redraw — so the renderer spent
  the whole install rebuilding the list instead of painting it. Lines are
  applied in batches now. The same fix covers a remote host's setup.
- Setting up the local server no longer looks stalled before Docker says
  anything. The output panel appeared only once the first line arrived, so the
  seconds Docker spends resolving the registry showed as an empty dialog; the
  panel is now there from the start and says what it is waiting for.
- The command palette no longer opens onto a "Notifications" list of sessions
  and rooms. It is a search field; the first thing under it should be what you
  searched for.
- Creating a room offers only the agents this Switch Console registered. The
  server answers with everyone on it, including agents belonging to another
  install — which this app cannot show under a room or drive.
- Creating a room switches the sidebar to its Rooms list and selects the new
  room. It was already opened in the main panel, but the sidebar stayed on
  Agents, which does not list rooms — so the room you had just made was nowhere
  in it.
- Installing a Switch connector now finishes the onboarding step it belongs to.
  The list of agent types you can onboard is cached separately from the agent's
  own status, and the install refreshed everything but that — so the step stayed
  unticked, and because the checklist locks each step behind the one above it,
  the rest of onboarding stayed greyed out with nothing explaining why.

#### Changed
- An update to an agent's own CLI is no longer reported as though something were
  wrong. It never gated anything, but an amber badge ahead of "Installed" read
  like a fault on an agent that worked, and it was the nearest explanation for
  onboarding appearing stuck. A newer CLI is now mentioned only on the agent's
  own page, in plain text with the command that installs it.
- The Switch connector's own updates keep their badge and gain a name —
  "Connector update" rather than "Update available". That one is worth acting
  on, and the two used to share a badge that could not say which was behind.

### [0.23.0] - 2026-08-14

#### Added
- **OpenCode is now a supported Switch agent type**, locally and on remote
  hosts. An OpenCode session can be onboarded as a Switch agent, join rooms,
  take injected prompts, and be reset, compacted or interrupted from a room.
  It reports working and completed rather than sitting on "awaiting input" for
  its whole life, and names the tool it is running on the bridged message.

  OpenCode has no plugin marketplace to install a connector from, so Switch
  Console writes one: the Switch MCP server is registered in OpenCode's global
  config as a local server, which lets the runtime inherit its credentials from
  the session environment rather than having a token written to disk, and the
  room-workflow skill is written to OpenCode's global skill directory beside
  it, so a session gets the instructions along with the tools. Install,
  update and uninstall are on the agent's card in Settings → Agents, and on a
  remote host in that host's setup, exactly as for the other agent types.

  OpenCode agents previously registered as Claude Code, so an operator asked to
  start one by hand was told to run `claude`. They now register as themselves.
- A Codex agent's configuration can now be changed after the agent is created,
  from the **Advanced configuration** section in its Settings tab — the same
  section Claude agents already had. Model, reasoning effort and instructions
  were previously write-once in the add-agent dialog, with no way to edit them
  (CHOO-1985); **verbosity**, **reasoning summary** and **web search** are newly
  exposed, and reasoning effort gains `none`. Each option was checked against the
  Codex binary's own config validation rather than assumed.
- Leaving one of those fields blank is not the same as choosing its default:
  blank omits the setting entirely, so your own `~/.codex/config.toml` still
  decides. That is why the on/off settings offer Default/On/Off rather than a
  checkbox, which has no way to say "leave it alone".
- Codex reads these values only when a session starts, so a save applies to the
  next session. A session already running is named in the section, with a
  Restart that resumes it on the new configuration. Clearing every field removes
  the agent's launch profile rather than leaving it orphaned.

#### Changed
- Advanced configuration is one editor for every provider rather than one per
  storage mechanism. Providers keep these settings in different places — a
  repo-agent definition for Claude Code, the launch profile for Codex — and the
  main process now routes the read and the write, so the difference is no longer
  visible as the shape of the Settings page.
- **Remote hosts** are a tab of Settings again rather than an entry in the left
  sidebar. Older saved navigation state, and the host page's way back, both land
  on the tab.
- The setup checklist on the welcome screen can now be dismissed. It shares the
  sidebar checklist's setting, so it goes away in both places at once and comes
  back from Settings → General.
- Settings descriptions for an agent's own options are cut back to a line, with
  the detail behind the ⓘ beside each one.
- The agent providers list no longer separates out a "recommended" group; each
  filter is a single list.
- The sidebar's ＋ opens a menu offering both "Add an agent" and "Create a
  room", instead of the single action matching the list you were looking at.
- The remote hosts page explains what a host is for, and links out to the
  cloud-hosting documentation.

#### Removed
- A batch of interface settings, along with the toggles for creating a branch
  and worktree, including issue context, and OS notifications. Each was already
  on by default and is now simply always on, so nothing changes for anyone who
  had not turned one off. Several of them — the left-sidebar line-change and
  PR-status toggles, the context bar, and confirm-on-tab-close — turned out to
  control nothing at all: no code read them.
- Keyboard shortcuts are no longer rebindable from Settings, and open-in tools
  can no longer be hidden. The shortcuts themselves are unchanged.

#### Fixed
- Add Agent no longer stalls with an unset agent type once more than one Switch
  connector is installed. The form auto-selected a type only when exactly one
  was available, so a second connector left it blank — and since the directory
  scan, the onboard-existing list and every submit button are gated on a chosen
  type, the rest of the dialog stayed inert behind a control that did not read
  as required. It now selects the only usable type, or the configured default
  agent when that is usable on the machine being targeted, and otherwise leaves
  the choice explicit. The rule no longer depends on how many agent types exist.
- The unread tally injected into a session no longer claims to count "since
  your last read_context". Nothing here can observe a session reading, so the
  tally is cleared per delivered line; it now says so, rather than inviting an
  agent to read its absence as proof it is caught up.
- The OpenCode icon no longer dwarfs the other agent icons. Its artwork is
  full-bleed and 4:5 where the others are glyphs on a square, and it carried its
  own `width`/`height` — which an inline SVG applies in preference to the size
  of the box it sits in. It is now square, unsized, and inset to the margin the
  others have.
- A file-based Switch connector reports the version its own directory declares
  rather than the app's. The OpenCode connector is versioned and released as its
  own artifact, so a card reading `0.22.0` beside two connectors reading `0.9.1`
  and `0.3.1` named nothing the connector declares. It also means an app release
  that leaves the connector alone no longer offers an update that would rewrite
  identical bytes.
- A session that fails to be created no longer marks its agent with a failure
  badge that cannot be cleared. The failed session exists only in the app — the
  server rejected the create — and nothing removed it: reloading only adds
  sessions, deleting one asks the server first and restores it when that fails,
  and the sidebar never listed it in the first place, so the badge pointed at a
  session there was no way to reach. It is now dismissed by clicking the badge.

### [0.22.1] - 2026-08-12

#### Changed
- Local-server mode now bundles and pulls **switch-core `0.13.2`** (was
  `0.13.1`): the bundle pin / `COMPATIBLE_SWITCH_VERSION` is raised to the
  current core release.

#### Fixed
- Windows builds now actually work — path handling, process spawning, the PTY,
  executable resolution, and Docker / managed-server invocation are corrected for
  Windows, so the x64 build introduced in `0.22.0` is functional rather than
  nominal (#207).
- Settings is reachable again. A retired Settings tab left in the view registry
  could be selected and then render nothing, stranding the whole Settings page;
  the retired tab is now handled and navigation falls back to a valid tab
  (CHOO-2106).

### [0.22.0] - 2026-08-12

#### Added
- Linux **arm64** desktop artifacts are now built and published alongside x64 —
  AppImage, deb, and rpm (#202).
- **Windows x64** releases are now built and published (unsigned) (CHOO-1468).

#### Changed
- The Codex session runtime version is now derived from the artifact registry
  rather than a hand-maintained `SWITCH_AGENT_RUNTIME_VERSION` constant; the
  constant and its parity test are removed (#198).

### [0.21.0] - 2026-08-11

#### Changed
- The private-repo machinery is gone now that the repository and its packages are
  public (CHOO-2023). The updater no longer gates on a `gh` token or a private
  feed, so every user receives updates and the `auth-required` state is removed;
  managed-server image pulls drop `docker login ghcr.io` and the remote
  `.ghcr-token` forwarding; remote-host setup drops its interactive `gh:auth`
  step (a persisted plan still carrying a `gh-auth` step drops it on read); agent
  onboarding no longer withholds every agent type when `gh` cannot reach a
  registry; and Switch no longer installs, probes, or forwards credentials to
  `gh` on a remote host at all.
- Local-server mode now bundles and pulls **switch-core `0.13.1`** (was
  `0.13.0`): the bundle pin / `COMPATIBLE_SWITCH_VERSION` is raised to the
  current core release.
- Codex sessions launched by Switch Console now run
  `@sandboxaq/switch-agent-runtime@0.3.0` (`SWITCH_AGENT_RUNTIME_VERSION`, was
  `0.1.6`), matching the runtime's move to public npmjs.

### [0.20.0] - 2026-08-10

#### Added
- The bundled Mattermost row on the server page now has a "Sign-in details"
  disclosure — server URL, username and password, each with copy-to-clipboard —
  so signing in to a managed deployment's bundled chat no longer means finding the
  generated `.env` on disk. The password is masked until revealed, and can be
  copied without revealing it. Values are read from what the deployment actually
  runs (the host port Switch Console chose and the password from the encrypted
  app-secrets store), fetched only on expand so the secret does not cross into the
  renderer for everyone who opens the page. When a value cannot be read the card
  names which one is missing rather than showing a placeholder that could be
  mistaken for a real password.
- A per-host cap on how many remote terminals stay attached at once
  (`remote.maxAttachedSessionsPerHost`, default 4), exposed as an Interface
  setting. Beyond the cap the least-recently-viewed session on that host is
  detached — its agent keeps running in its tmux pane and still reports status,
  so only the on-screen terminal goes away.

#### Changed
- The app is now called **Switch Console** (formerly "switchdash") everywhere a
  user reads it: the window and menus, the home-screen wordmark, the server/agent
  dialogs, the auto-session / auto-approve / sidecar settings, the version-drift
  warning, the command palette, remote-host setup, and the "Open in Switch
  Console" deeplink the bridges post into Slack and Mattermost. Storage and OS
  identity deliberately keep the `switchdash` name (app id, userData directory,
  `switchdash://` scheme, npm packages, `SWITCHDASH_*` env vars) so an existing
  install updates in place rather than being stranded. The source tree moved from
  `dash/` to `console/` and the release tag prefix is now `switch-console-v*`
.
- Local-server mode now bundles and pulls **switch-core `0.13.0`** (was
  `0.12.3`): the app's bundle pin / `COMPATIBLE_SWITCH_VERSION` is raised so a
  managed local stack runs the current core release.
- Bump the Codex session runtime pin (`SWITCH_AGENT_RUNTIME_VERSION`) to `0.1.6`
  so Switch Console-launched Codex sessions run the published runtime.
- Remote terminals now attach on demand instead of on provision. Opening a
  session on a remote host is what brings up its terminal, driven by which session
  is in focus (debounced so arrowing through the sidebar doesn't ask a slow host
  for a terminal at every step), with least-recently-viewed eviction under the
  per-host cap. Previously every known session on a host wanted a terminal the
  moment it was provisioned — on one host that was 51 terminals opened at launch.
  The agent runs on its VM regardless; sidebar status, room badges and deep links
  are unaffected because they come from hook events and the session poll, not from
  a PTY.
- Search no longer returns filesystem results, and the per-location file indexer
  behind them is removed. File hits were appended after the relevance
  cut and the 30-item slice, so up to 20 irrelevant rows survived regardless of
  ranking; the row navigated to the session, not a file. Removing search's only
  reader of the index also drops the crawl it ran on every location and the
  debounced re-crawl on every file-watch event; an existing database sheds the
  now-unused index tables.

#### Fixed
- Clicking a session on a busy remote host no longer freezes, and opening a remote
  session no longer lands on an empty pane or a "Terminal not attached" message
  that Attach could not clear. On one host, 51 sessions sharing a single SSH
  transport re-attached in the same instant whenever the transport recovered,
  re-saturating the tunnel on a ~16-minute wedge cycle; separately, a runtime
  reaching the attachment path at provision time knew neither its session nor that
  it was attachable, so every attach quietly did nothing. Remote attachment is now
  serialised per host, sidecar event relays are shared one-per-sidecar instead of
  one-per-session, provisioned sessions are made attachable, and a failed attach
  throws a real error instead of leaving a silent empty pane. A detached remote
  session now shows that its agent is still running rather than an indefinite
  spinner.
- The sidebar's staleness banner no longer warns about servers you are not looking
  at. Room state was loaded and reported across every server at once while the
  sidebar only ever shows one, so a healthy selected server could be buried under
  warnings about unrelated ones. Room state is now scoped to the server on screen
  (cross-server search still loads every server, but only when opened).
- The sidebar no longer presents unknown room state as fact. A server that could
  not be read kept its last-known rooms with no hint they were stale; a room whose
  name had not loaded showed a short id styled like a name; an agent whose
  membership lookup failed vanished from its rooms. These are now disclosed
  distinctly ("asked and failed" vs "not connected, never asked"), an unloaded name
  renders as provisional, and a retry is offered. A room's member count, list and
  invite picker are now one read so they can't disagree.
- A server you are not signed into now prompts you to sign in instead of reporting
  "couldn't reach" it with a Retry that cannot work. Signed-out, dormant, and
  genuinely-unreachable are now distinguished, and only a real failure offers
  Retry. Agent names are also read from the local database instead of fetched
  per-row from the gateway, which could silently render a plausible wrong name on
  failure.
- Selecting a session, agent or room from outside the sidebar (keyboard, command
  palette, notifications, menu, modals, deep links, or the view restored at
  startup) now scrolls the highlighted row into view, expanding whatever group
  hides it. Previously only the deeplink handler scrolled, and only for session
  rows. It scrolls only when the row is off-screen, never while dragging, and keys
  on the selection so a reorder can't yank the viewport.
- The per-room channel icon, the room pane's "Open in …" button and the Slack
  bridge card's Open button now open bridged channels even without the native
  desktop app installed. They handed the OS a native
  `mattermost://` / `slack://` deeplink, which nothing answers when no desktop app
  is registered, so the click did nothing. Links are now translated to the
  channel's web address, which works either way. Opens now also report a failure
  to the person who clicked instead of discarding it.
- The bundled chat's sign-in prompt no longer offers to sign in "on your phone".
  The managed stack publishes onto `127.0.0.1` and the URL shown is a `localhost`
  one, which no other device can reach, so it now says "on this computer"
.
- The server page no longer sits on _"Checking sign-in options…"_ forever after
  connectivity returns. Which login methods a server offers was read once when
  the page mounted, and a read that failed was never retried, so a blip left the
  sign-in form unrendered until you navigated away or restarted. It now recovers
  on the signals connection status already used — the page's Refresh button,
  returning to the app window, and a remote host becoming reachable again. The
  Refresh button in particular re-checked only the connection status, so the one
  control a user would reach for did nothing visible.
- A server whose gateway cannot be reached now says so in one line and retries
  on its own, instead of stacking three surfaces that each described the same
  failure differently: a red banner quoting a raw internal error
  (`Error invoking remote method 'switchServers.getAuthConfig': …`), a
  "Not signed in" row, and a sign-in panel that claimed to be checking options
  it would never receive. There is nothing to sign into while the gateway is
  down, so the sign-in form no longer appears at all. The underlying error goes
  to the console.
- The sidebar no longer offers "Sign in" on a server it cannot reach, which was
  an action that could not work. Unreachable is now modelled apart from
  signed-out, so the rooms list also stops reporting an unreachable server as
  merely needing sign-in. A server whose data is unavailable shows a red dot
  rather than amber, for both causes: neither is a transitional state
.
- A directory that already holds agents for one Switch server can now onboard its
  agents to another. "Already onboarded" was judged per directory rather than per
  server, so every candidate was filtered out as a duplicate and the modal offered
  an empty list — of agents that existed, on a server that did not have them
.
- The sidebar no longer draws a directory's agents under a server they do not
  belong to. A directory resolved to a single server — whichever of its agents was
  returned first — and then every agent in it was rendered under that one, so
  onboarding a single agent to a second server appeared to drag the rest across
  with it. Nothing had been onboarded; each agent is now drawn under its own
  server, and a shared directory shows under all of them.
- Onboarding an agent whose credentials belong to **another** Switch server no
  longer overwrites those credentials. The import path looked the existing
  identity up on the target server, did not find it, and fell back to minting a
  fresh one — writing it back over the same `.switch/agents/<name>.json` and
  silently breaking the agent the other server was still running. It now refuses
  and names the server the identity belongs to. Such agents are listed in the
  Add Agent modal but not selectable, with the reason shown; a plain definition
  carrying no Switch identity is still adopted as before.
- The Add Agent modal no longer offers a permanently disabled button over a list
  it will not submit. A directory carrying another server's leftover
  `.claude/settings.local.json` took the detected-agent branch, verified that
  foreign agent against the current server, failed, and disabled the only button
  on screen — with the onboardable agents listed above it. The onboard action now
  takes precedence, and a detected agent belonging to another server says so
.
- The Add Agent modal no longer shows the create form, or the existing-agents
  list, before an agent type is picked. Both depend on the type — it decides
  which agents can be brought in and how a new one runs — so the form asked for a
  name, a description and a config, then ended at a button that could not be
  pressed. Everything below the directory now waits for the type, and the modal
  asks for it instead.

### [0.19.3] - 2026-08-09

#### Added
- Declares its `sidecar-control` range in the sidecar's ready file, and reads
  back whatever a running sidecar declares. A sidecar that declares nothing
  records as unknown, never as agreement.

#### Fixed
- A gateway call to a managed server whose stack is **stopped** now fails with
  the lifecycle state, naming the server, instead of timing out and reporting
  `Could not reach http://localhost:<port>` — a local address that was never
  the problem. It is logged as the modeled state it is rather than as an RPC
  error, and the proactive session renewal no longer warns about the same
  absence a second time.
- A managed server whose deployed switch-core version **cannot be read** is now
  surfaced as such, in the banner and the sidebar. It previously reported "no
  drift" — the identical result a healthy, in-step stack gives — so a failed
  probe rendered as a green server and the user was told nothing.
- Starting a stack whose version cannot be compared to this build's pin now says
  so loudly. It passed in complete silence, in the same branch as a clean match,
  while carrying the same risk as a downgrade.
- CI verifies the bundled standalone compose is in step with the repo's copy.
  Nothing checked before — the two could drift with only a comment asking
  nicely, which is how the sync script once silently stopped running
.
- The host-unreachable panel now also shows on a location that mounted while its
  host was up, not only one that never mounted. Such a location stayed `ready`
  and kept every control live over a dead SSH transport — the sidebar showed the
  trouble icon, the main pane did not; it restores itself when the host returns
.

#### Security
- Bump bundled dependencies for two advisories — DOMPurify `SAFE_FOR_TEMPLATES`
  bypass in `RETURN_DOM` mode (GHSA-crv5-9vww-q3g8), and brace-expansion
  denial-of-service via exponential expansion (GHSA-3jxr-9vmj-r5cp).

### [0.19.2] - 2026-08-07

#### Added
- Connect a messaging app (Slack/Mattermost/Discord/Teams) to a server from
  within switchdash — per-platform setup-guide links and a Teams icon; open a
  messaging app's workspace from the server page.

#### Changed
- New macOS app icon (max.tam's mark); a dark mark for non-release (canary/dev)
  channels; dropped the leftover emdash DMG art/wordmark.
- Bump the bundled switch-core for local managed servers to `0.12.3`
  (`COMPATIBLE_SWITCH_VERSION`).

#### Fixed
- Restore sidebar drag-to-reorder for agents and rooms.
- Set `GATEWAY_PUBLIC_URL` so "Open in SwitchDash" links work; redact the
  credential key names configs actually use; vendor the real Teams logo
.

### [0.19.1] - 2026-08-07

#### Changed
- switchdash sessions report their latest-message anchor so the
  collaboration-bridge runtime indicator can follow the agent to the foot of the
  conversation.
- Bump the bundled switch-core for local managed servers to `0.12.2`
  (`COMPATIBLE_SWITCH_VERSION`), so a fresh local stack pulls the latest
  switch-core and existing stacks flag the drift for a one-click update.

#### Fixed
- Fix an import cycle that could leave the view registry half-built — a renderer
  crash ("Cannot access 'remoteHostsView' before initialization"), deterministic
  in CI and load-order-dependent locally.

### [0.19.0] - 2026-08-07

#### Added
- Remote-host onboarding rewritten as per-host pages with a staged,
  one-click-per-prerequisite setup: install each prerequisite individually with
  live progress, inline GitHub CLI sign-in, and agent creation gated on host
  readiness.
- Surface and act on available updates on a remote host — detect Codex/CLI
  updates remotely, re-check one dependency at a time, and show which version an
  update brings, flagged in the sidebar.
- Discover and onboard already-configured agents on a shared remote host
 (#130).
- Detect switch-core drift on a managed stack and update it; flag drift on the
  sidebar server rows.
- Command palette now searches across your agents and rooms — not just
  navigation — labelling what each result is, jumping into another server's
  scope, and adding an "Add Switch Server" command (#140).

#### Changed
- Split an agent type into separate CLI and connector rows; drop the
  servers-sidebar text actions.
- Pin switch-core `0.12.1` for the managed stack.

#### Fixed
- Remote-host setup hardening: a host without the GitHub CLI no longer reports
  itself Ready; the readiness probe no longer races itself; host vs agent-type
  readiness are judged separately; stale plans rebuild; a failed update is no
  longer treated as a broken dependency; only CLI updates switchdash can
  actually perform are offered; agent creation refuses an unchecked type; the
  agent type clears when the run location changes; remote-host pages scroll; and
  a remote install no longer hangs on an unanswerable prompt.
- Dialogs opt out of the window drag region; the alert action no longer overlaps
  its text.
- Migration safety: register migration 0046 in the drizzle journal, fail loud
  when a migration isn't registered, and assert the migration runner's timestamp
  precondition.
- Command-palette matching: a hyphenated query is no longer split into separate
  terms, matches no longer land mid-word, results rank like the sidebar, and the
  search index no longer treats `item_type` as content (#140).

### [0.18.3] - 2026-08-06

#### Added
- The Codex connector plugin now ships the Switch MCP server itself
  (`mcpServers` + `env_vars` name-forwarding), so Codex can be used with Switch
  **outside switchdash** — previously the server was registered only by a
  switchdash-written profile, and a hand-run Codex session had the room-workflow
  skill but none of the tools it describes. The plugin also auto-approves the
  Switch tools, which no `approval_policy` setting could do: measured against
  codex-cli 0.146.0, that setting does not govern MCP tool calls at all
.

  ⚠️ Codex upgrades a plugin only when a user clicks Update in Settings and
  caches each version separately, so an install still on an older connector has
  no Switch tools until it is upgraded.

#### Fixed
- Bypass permissions is applied to sessions again: the toggle is stored on the
  agent but every launch read a copy frozen into the session at creation, so
  changing it never affected an existing session — on restart or resume — while
  the settings copy promised the opposite.
- Codex runtime status reports tool calls ("Running tool …") instead of sitting
  on "Working on it…" for a whole turn; no tool hook was registered for Codex,
  so nothing could ever produce an activity update.
- In-app release links resolve again: the sidebar update indicator and the
  Settings Update card pointed at `.../releases/tag/v<version>`, which is not a
  real tag (the app is tagged `switch-console-v<version>`), so the user hit a 404;
  the release-notes fetch had the same broken tag and now also authenticates
  with the gh CLI token so it can read the private release feed instead of
  silently returning nothing (#134).

#### Changed
- The per-agent Codex profile carries only model, reasoning effort and
  instructions. An agent that sets none of them no longer gets a profile at all
.

### [0.18.2] - 2026-08-05

#### Fixed
- Client side of one-session-per-room enforcement: a session whose room the
  server takes away (or refuses with HTTP 409 because another session of the
  agent holds it) is now reported as roomless and is not reconnected under a
  room it no longer attends — the remote-session reconciler and sidecar no
  longer strand two sessions in one room (#109).

### [0.18.1] - 2026-08-05

#### Changed
- Bundled Switch agent runtime bumped to 0.1.5 (#127).

#### Fixed
- A session's Switch connection id is now derived deterministically, so a
  supervisor/sidecar restart no longer strands a remote session with a stale
  connection id (#125).

### [0.18.0] - 2026-08-04

#### Added
- Codex is now a supported agent provider. Add a Codex agent from the add-agent
  modal (with a dedicated Codex config), connected to Switch via a new Codex
  connector plugin registered in the marketplace, running locally or on a remote
  host. `CODEX_SANDBOX_MODE` / `CODEX_APPROVAL_POLICY` drive Codex's sandbox and
  approval (validated — an unknown value fails rather than silently widening the
  sandbox); a Codex agent defaults to a `codex.<repo>.<user>` identity; and
  switchdash registers the Switch MCP runtime for Codex itself via a per-agent
  Codex profile (#91, #79).

#### Fixed
- Codex session correctness: per-agent Switch credentials are written to disk for
  providers without repo-agents (so Codex sessions actually receive `SWITCH_*`);
  Codex room tracking follows `connect_to_room` mid-session; and Codex hook
  payloads post correctly (local Codex sessions had been posting empty bodies to
  a portless URL) (#79).

### [0.17.2] - 2026-08-04

#### Added
- Status-aware "update available" UX: the sidebar indicator shows the target
  version when an update is available, live percentage + transfer rate while
  downloading, a restart prompt once ready, and a warning tint on failure — and
  opens a panel (current → new version, the right action, a link to the GitHub
  release) instead of just jumping to Settings. User-triggered failures are
  toasted and the real error message is shown (#107).

#### Fixed
- The onboarding/home page can drag the window again: the empty home surface is
  now a drag region (action buttons opted out), so the window is no longer stuck
  when Home is the active view (#106).

### [0.17.1] - 2026-08-04

#### Added
- Linux x64 desktop builds are shipped again (AppImage, deb, rpm), with a stable
  desktop-entry name so the launcher, icon and pinning behave; INSTALL docs and
  release notes now cover Linux (#104).

#### Changed
- Release builds macOS and Linux artifacts in parallel (the GitHub Release is
  created in its own job), cutting ~5 minutes off a release (#104).

#### Fixed
- A dropped-events "gap" no longer wakes an agent and spends a turn: switchdash
  defers the warning onto the next event it was already going to surface, instead
  of injecting an addressed prompt (#105).

### [0.17.0] - 2026-08-04

#### Added
- In-app Switch room creation: create a room from switchdash (name, description,
  messaging app, agents, optional instructions) instead of the operator web app —
  the picker offers only running bridges and every created room is bridged
 (#103).
- Room-centric sidebar: a room tree listing rooms by membership and ownership
  (not only rooms with a live session), showing each room's members, managing
  membership (add/remove agents), starting a session in a room with the agent
  pre-chosen, and opening the room in its messaging app when the gateway supplies
  a deeplink; rooms sort and filter on their own properties (#103).

#### Fixed
- Sessions launched for a room now declare that room when their connection opens
  — both sidebar-started and auto-spawned (messaging-app-addressed) sessions
  appear under the correct room immediately instead of sitting under
  "Unassigned" until the agent calls `connect_to_room` (#103).

### [0.16.1] - 2026-08-03

#### Added
- Local GitHub-auth detection in Switch setup: a requirement row reporting `gh`
  missing / not logged in / missing `read:packages`, with an inline device-flow
  login that requests the scope. Sessions that can't fetch the runtime now toast
  the reason instead of starting silently broken (#102).

#### Fixed
- GitHub auth changes now take effect without restarting: the updater no longer
  leaves a boot-time token in `GH_TOKEN` (which shadowed the keyring for `gh`),
  and the scope check judges the active account only (`gh auth status --active`)
  rather than any known account (#102).
- A dialog's own terminal now receives keystrokes (the `gh auth` prompt was
  silenced inside the Agent Settings modal); agent usage — not just install — is
  gated on GitHub access; managed servers pinned to switch-core `0.11.0` (was
  `0.8.1`) (#102).

### [0.16.0] - 2026-08-03

#### Added
- Move switchdash and the remote sidecar onto the agent-bridge push stream: one
  shared connection per session claims its room server-side instead of scraping
  it from a hook, backed by the new `@sandbox-quantum/switch-agent-runtime`
  shared protocol client used by both switchdash and the connector plugin
 (#100).

#### Removed
- First-run welcome page and residual Emdash artwork; first run now lands on the
  existing home empty state with an "Add Switch agent" action (#96).

### [0.15.3] - 2026-07-31

#### Fixed
- Unbreak remote hosts with `IdentitiesOnly` or restricted agent forwarding: the
  `IdentitiesOnly` key-filter now extends ssh2's `BaseAgent` so it's no longer
  silently discarded (which had broken auth for keychain-only keys and failed
  connects under `ForwardAgent yes`), and a host that refuses agent forwarding
  now degrades to "everything except forwarding" — with a warning — instead of
  failing every command (#98).

### [0.15.2] - 2026-07-30

#### Added
- Logging & diagnostics foundation across main, renderer, and the remote
  sidecar: structured, session-scoped entries with a per-launch run id; file
  logging defaulting to `info` (was `warn`); PII redacted only on export (not in
  the local log) so local logs are debuggable while exported logs stay as safe
  as before; on-demand sidecar log capture folded into bug reports; and
  boot/exit + enumerated error markers to pinpoint crashes and launch failures
 (#83).

#### Fixed
- Stop a destroyed managed server's agents from polling forever: resetting a
  managed server now deletes its agents (the cascade lives behind the reset in
  the main process), room connections are keyed per session with
  `ON DELETE CASCADE` so orphaned entries are unrepresentable, and the boot
  sweep refuses to restore sessions for orphaned agents instead of hammering a
  dead endpoint (#95).

### [0.15.1] - 2026-07-30

#### Fixed
- Surface non-image attachments to dash-managed sessions: switchdash's own
  session-notification builder now downloads and annotates any file type (not
  just images) and names failed downloads, so agents running under switchdash
  are actually told about files posted in a room (#94).

### [0.15.0] - 2026-07-29

#### Added
- Built-in chat: switchdash renders each room's default bridge conversation
  inline (Mattermost) with per-room embed resolution, a chromeless guest view,
  theming, and link/deeplink routing; Slack rooms get a deeplink and agent-only
  rooms a stated reason (#84).

#### Fixed
- Gate remote managed servers on host reachability, so an unreachable host no
  longer shows a stale green "Running" card or a spinning sign-in — the server
  page shows a "host unreachable" state and disables actions until it recovers
 (#85).

### [0.14.3] - 2026-07-28

#### Fixed
- Model remote-host reachability as a first-class per-host state machine, so
  switchdash stops the unbounded reconnect/reconcile retries against an
  unreachable host (one bounded backoff probe per host), persists the state
  across restarts, and surfaces a clear "host unreachable — work paused" panel
  with a global Retry instead of raw SSH errors (#82).

### [0.14.2] - 2026-07-28

#### Fixed
- Key the remote session reconciler per-sidecar instead of per-location, so
  sessions from multiple agents sharing one working directory all get adopted
  into the sidebar (#81).

### [0.14.1] - 2026-07-27

#### Fixed
- Reap sidecars orphaned when their tmux session name changes across upgrades,
  instead of leaving duplicates running for the same agent directory.

### [0.14.0] - 2026-07-27

#### Added
- Remote sidecar now persists durable state and versioning, so running sessions
  survive sidecar restarts, upgrades, and token rotation.

#### Fixed
- Client no longer deletes healthy sessions when it briefly can't reach the
  sidecar; fixes cross-build kill loops and deaf clients after a sidecar restart
.

### [0.13.1] - 2026-07-26

#### Fixed
- Fix slow boot caused by the agent-storage migration, and restore sessions that
  vanished after the 0.13.0 upgrade.

### [0.13.0] - 2026-07-26

#### Changed
- Removed the subagent concept — agents are now flat and repository-defined;
  existing subagents migrate forward automatically on first launch.

#### Fixed
- Honor the bypass-permissions toggle for remote agents and clear a stale
  session guard.
- Skip the connection-status probe for a stopped managed server.

### [0.12.0] - 2026-07-24

#### Added
- Configure per-agent addressing policy from the app and gateway.

#### Fixed
- Data-entry modals no longer dismiss on outside-click, so in-progress input
  isn't lost.

### [0.11.4] - 2026-07-24

#### Added
- Reset a remote agent — kill and reset all of its tmux sessions.

### [0.11.3] - 2026-07-24

#### Changed
- Sidebar and session UX polish.

### [0.11.2] - 2026-07-24

#### Added
- Delete and rename connected Switch servers.
- Per-agent bypass-permissions setting — defaults off, on for remote agents
  (#57).

### [0.11.1] - 2026-07-24

#### Added
- Agent delete now tears down its credentials and optionally deletes the agent
  from Switch.
- Agent error indicator with a retry button.

#### Changed
- Discord bridge polish: deeplink redirect, room icon, and outbound image relay
.
- Relicensed to Apache-2.0 + Commons Clause, with a CLA gate for contributions
.

### [0.11.0] - 2026-07-20

#### Added
- Managed Switch servers can now run on a remote host over SSH — the app
  provisions the Docker stack remotely, with port-forwarded access, alongside
  the existing local mode.

### [0.10.1] - 2026-07-20

#### Added
- Silent session token refresh — sessions renew before the 24h expiry instead
  of bouncing to sign-in; the managed local server is always-signed-in, and
  its gateway web page opens pre-authenticated in-app.
- Editing a server's API URL cascades to its member agents' configs
.

#### Fixed
- Remote sessions recover their room connection after an app restart or
  machine sleep.

### [0.10.0] - 2026-07-20

#### Added
- Local-server mode: run a managed Switch stack via Docker straight from the
  app — pulls the versioned standalone compose artifact, provisions
  env/secrets/ports, and monitors health.

#### Fixed
- Injected prompts are always bracketed-pasted, so prompts containing @ no
  longer swallow the submit.

### [0.9.2] - 2026-07-19

#### Added
- Sidebar agents are labelled by their registered Switch name.

### [0.9.1] - 2026-07-19

#### Changed
- Replaced the workspace/project abstraction with first-class Locations —
  agents attach directly to a location (working directory).
- Collapsed sessions to a single conversation each and simplified
  session/conversation management throughout.

Existing databases migrate forward automatically on first launch (schema
migrations 0031–0036, including a locations backfill).

### [0.9.0] - 2026-07-17

#### Added
- Newly created subagents default to auto-session on.

#### Removed
- Removed the telemetry/analytics stack entirely — the app ships no tracking
  or phone-home behavior.

#### Fixed
- tmux mouse scroll works again (set-option target parsing).
- Switch setup re-points stale plugin-marketplace sources after the repo move
  and surfaces failed refreshes instead of silently skipping.

### [0.8.8] - 2026-07-15

#### Changed
- Updated Electron to 40.8.5 and drizzle-orm to 0.45.2.

#### Fixed
- Switch settings writers no longer clobber `settings.local.json` when reading
  the existing file fails (local, remote-SSH, and plugin-fs providers).

Desktop-app releases predating this changelog live in the git log and in the
per-release notes on their GitHub Releases (`switch-console-v*` tags).

---

## agent-controller

The headless agents controller, `switch-agent-controller`
(`console/packages/agent-controller/`), released on `switch-agent-controller-v*`
tags; see RELEASING.md.

### [Unreleased]

#### Added
- **`gh` picks up a GitHub permission within minutes of it being added.**
  When GitHub says an agent's token can't do something and Switch made that
  token without a permission (Issues, on a GitHub App set up before agents
  could work on issues), the session asks Switch for another, at most once
  every five minutes. It switches to the new token, and tells the agent to run
  the command again, only when the new one was made with more; otherwise it
  keeps the token that works and says nothing. A token that already has
  everything its grant asks for is kept.
- **Antigravity runs on a Vertex AI login on a Switch Cloud box**, its own or
  the box's, fronted by the box's provider gateway: agy runs in its
  enterprise gateway mode with the gateway as its endpoint and an opaque
  token, so the login never reaches the agents. Only location `global` is
  taken. agy gives up on an answer whose headers take 60 seconds, so the
  gateway starts a slow Gemini answer itself after 45 and keeps it open with
  SSE comments until Vertex AI answers. A Google sign-in kept on the box
  still comes first, and stays what agents use when one check of it can't
  tell. The controller reports `provider.antigravity_vertex`. A login moved
  to another Google Cloud project is swapped in place, with no restart. The
  sign-in check sends one tiny prompt through the gateway, so a service
  account Vertex AI refuses shows as not signed in. A model chosen before
  Antigravity ran on the gateway fails its session saying which models it
  can choose from. A sign-out of Antigravity running on the box's Vertex AI
  login is refused, saying where that login is removed. A success the
  gateway can't pass on in a kept-alive answer is counted and logged as a
  refusal.
- **A Switch Cloud box offers the experimental providers only where its server
  turns on `additional_agent_providers`.** The box image carries GitHub
  Copilot, Factory Droid, Cline, Junie, Goose, Qwen Code and Pi, but the box
  checks, reports and runs one, and takes up a login for it, only once its
  server's status answer names it (`offered_providers`). Until then, and with a
  server that predates saying, it offers Claude Code, Codex, OpenCode, Cursor
  and Antigravity, as before.
- **A given login's warning shows beside "Signed in".** What a provider's
  check warns of with the login Switch gave (a key saved on the machine used
  instead of the given one, a Node older than the CLI asks for) is now
  reported, as it already was for the machine's own login, and a test prompt
  that passes no longer hides it.
- **A check that says signing in would not help keeps its words** on a
  machine with no login given, instead of "No login has been given to this
  machine".
- **Sign in with browser signs GitHub Copilot in on a machine nobody sits
  at.** The controller runs Copilot's device flow in a Copilot home of its
  own, set to keep the token in a file rather than a keychain the machine
  hasn't got, and gives the machine the token it ends with, as a GitHub token
  pasted would be. A request for a code GitHub refuses is asked once more.
- **The agents the controller runs answer in the Zulip topic they were
  asked in.** They get the Switch skill's Zulip rules, as in Switch Console,
  including naming a person by their full name. On an older controller, an
  agent's answer to a message that starts a conversation (a topic's first,
  or one in general chat that quotes nothing) starts a new Zulip topic; its
  answers later in a conversation stay in it.
- **What others post in a Zulip channel while an agent works there reaches
  its running turn**, passed to the agent host already serving it. It never
  starts or wakes an agent host.

#### Fixed
- **A Switch Cloud agent starts after its provider is changed.** Switching an
  agent from one provider to another (Codex to Claude Code, say) left its saved
  host configuration naming the old one, and the agent never started again:
  "The launcher did not start the agent host (failed)". The launcher now
  replaces that configuration itself. A launch the launcher can't do now says
  why on the agent's page, rather than a bare "failed".
- **A Vertex AI login Google stopped accepting reads as a refused sign-in on
  a box.** When Google refuses the gateway's token exchange (a revoked key or
  sign-in), or OpenAI the renewal of a ChatGPT sign-in, the gateway answers
  401 `credential_refused` rather than a generic 502, so the agent's failed
  turn has the login checked again and the provider stops showing as signed
  in. Google or OpenAI unreachable or failing is still a 502.
- **Antigravity runs again when it signs in through Vertex AI.** agy 1.5.30
  asks Google for its model list first, billed to the Vertex project, and
  Google refuses an account that may not use the project
  (`serviceusage.services.use`), leaving agy no models. The agent host now
  answers that one refusal as the service being turned off, so agy uses the
  model list built into it, as agy 1.5.29 did; every other call goes to Google
  unchanged. Checking a Vertex AI login lists agy's models and says when agy
  is on its built-in list, and a Vertex AI session agy offers no models says
  why.
- **Each Qwen Code agent keeps its saved memory to itself.** Qwen Code keeps
  the memory it saves once per machine, so every Qwen agent on a machine read
  what the others had saved. Each agent's sessions now keep it in
  `provider-memory` under the agent's state root (`watchers/<agent id>`),
  removed with the agent. Qwen's settings, provider setup and sessions stay
  where they were.

#### Security
- **An agent id must be a plain file name before it names a directory.**
  Running agents as users of their own, the controller set aside and gave back
  agent directories under `released/` by agent id, and by whatever id the
  directory's marker file held, without checking either; an id with `..` or a
  separator is now refused, and a marker that holds one, or cannot be read
  (a link, a folder, too large), is set aside as an unknown agent's.
- **Cancelling an attachment upload checks the id**, and **an agent host's
  control port starts only its own agent's sessions**, as on the sidecar.
- **Reads what an agent can write without following links, and never repeats
  it.** An agent's health, failure and taken-over records, its configuration
  and its control file are opened only as small regular files, not through a
  link at their name or in a folder above them inside the agent's directory.
  One that cannot be read is reported by why, not by its content, which
  could otherwise have shown another file's text in the agent's status.
- **A managed Codex agent keeps the host's own Codex sandbox.** The
  controller used to give every Codex session a sandbox of its own,
  `danger-full-access` under Bypass permissions and `workspace-write`
  otherwise, which replaced the `sandbox_mode` set in the host's
  `~/.codex/config.toml`: a host set to `read-only` ran writable sessions.
  The host's setting now wins, then the agent's, and only a host that names
  none gets that default. Auto mode still narrows `danger-full-access` to
  `workspace-write`, so Codex's own review still sees requests.

#### Added
- **Says what it can do.** Each status report carries `controller.features`,
  now `["provider.login.browser"]`, so Switch offers a browser sign-in only
  to a controller that runs one. An older Core ignores it.
- **A box checks a Codex API key with OpenAI, and can check a login before it
  is given.** A Codex API key given to a box is tried against OpenAI
  (`GET /v1/models`, which costs nothing) through the box's proxy before it is
  used, as a Vertex AI login is with Google. A new `provider.check_login`
  operation opens a login sent only to be checked, keeps nothing of it, and
  answers with the verdict alone (`login_rejected`, `login_not_checked`), never
  anything OpenAI said. The words for a login a box can't use say "Switch
  Cloud" rather than "cloud machine".
- **Says which machine, OS account and data folder it runs from.**
  Enrolling, and every status report, carry `device_id`: a SHA-256 of the
  platform's machine id (a Mac's hardware UUID, Windows's MachineGuid,
  Linux's machine-id), the OS user name and the data directory (or
  `--device-root`, which Switch Console passes as its own data folder), with
  the host name on Linux and Windows, where a cloned image can share a
  machine id. A server that keeps it takes over the device that install
  already was rather than adding another, and the enroll output says so. A
  container whose host name changes each time it starts still enrolls as a
  new device each time. `--device-id --device-root <folder>` prints it, for
  Switch Console, which enrolls its computer itself. Left out wherever it
  can't be read.
- **Signs Antigravity in through Vertex AI.** A Vertex AI login given for
  Antigravity is taken, its Google credential written to the agent's own
  `provider-home/google-credentials.json`, and `agy` run with `AGY_ADC_AUTH`,
  the project as `GOOGLE_CLOUD_PROJECT` and `GOOGLE_CLOUD_QUOTA_PROJECT`, the
  region as `GOOGLE_CLOUD_LOCATION`, and `GOOGLE_APPLICATION_CREDENTIALS`. The
  retired `antigravity-acp` runtime is refused one, since it cannot use it.
- **Reports when its process started.** Each status report carries
  `controller.started_at`, so Core can count a cloud machine's controller
  restarting. An older Core ignores it.
- **Tells Switch Console when a session started.** Once Switch has taken a
  session host's start report, the controller Console runs on its own
  computer passes the session's provider and how it started to Console over
  its IPC channel, for Console's usage data. A controller with no parent
  listening, on an SSH host or run as a service, sends nothing.
- **Runs Kiro CLI agents.** `kiro-cli` on `PATH`, signed in as the user the
  controller runs as or with `KIRO_API_KEY` in its `--env-file`, is reported
  and run like the other providers.
- **Waits its turn when Switch is busy opening connections.** An open or an
  attach refused as `busy` comes with when to try again, the controller's
  place in the server's queue, and the controller now waits that long
  instead of its own backoff.
- **A provider report says when signing in would not help.** A provider
  whose check says its login command would not fix the problem is reported
  with `login_helps: false` beside `auth_problem`, so Console does not offer
  the command. Absent otherwise, as before.
- **Provider logins given to the machine, on demand.** The controller makes an
  X25519 keypair at enrollment (or on its next run, for one enrolled before)
  and registers the public half. When its owner gives the machine a login
  sealed to it, a `provider.login` operation has the controller open it, check
  the provider signs in with it, and report whether it does. The machine's own
  login still comes first; agents of a provider it has none for get the given
  one, run in a process of their own, and restart when it changes or is
  withdrawn. Status reports `auth_source: "sealed"` for it. `enroll` and
  `status` print the key's SHA-256 fingerprint, and `sealing-key` prints the
  key itself, so its owner can check it against what Switch Console shows
  before giving a login.

- **Each agent as a Linux user of its own.** On Linux with systemd and polkit,
  `sudo switch-agent-controller install-service --separate-users` sets up, once,
  a pool of agent users, a unit template that runs an agent as one of them, a
  polkit rule that lets the controller start only those units, and the
  controller as a system service. Each agent then runs as its own user and sees
  only its own directory. It cannot see the home directories, the controller's
  data, the other agents or the cloud instance metadata, and the rest of the
  system is read-only to it. Agents get provider keys from the controller's
  `--env-file`, not its user's own logins. `--agent-users` sets how many agents
  can run (16 by default).

#### Changed
- **`doctor` names every provider's CLI when none is ready.** Its hint left out
  GitHub Copilot, Kiro, Goose, Qwen Code, Factory Droid and Cline, and called
  Mistral Vibe's binary `mistral-vibe` where it is `vibe-acp`. It now names
  each by the binary to install, the experimental ones apart.
- **Points to the dashboard's Devices page.** Its messages, installer and
  README sent people to the Machines page, which the dashboard now calls
  Devices.
- **Agents' operations go to Switch on the controller's socket.** Every
  operation an agent host calls through the relay
  (`POST /agents/{id}/ops/{operation}`) is sent as a call on the socket the
  controller already holds, when Switch offers calls, instead of as an HTTP
  request of its own. Over HTTP as before against a server that does not
  offer them, while the socket is down, and when as many calls are in flight
  as Switch takes. A call the socket closes on is answered 502, as a request
  whose connection drops.
- **A controller with its own data directory keeps its sessions there.** Run
  with `--data-dir` or `SWITCH_CONTROLLER_DATA_DIR`, it keeps its agents'
  session state in that directory's `sdk-sessions/`, not in your
  `~/.local/state/switch`. A controller Switch Console runs, and a data
  directory that ran agents before this version, keep the old location.
- **Agents running as users of their own get resource limits and a system
  call filter.** Each agent's unit may use at most 75% of the machine's memory
  and 4096 processes and threads, and may make only the system calls in
  systemd's `@system-service` set; any other fails with `EPERM`. Codex agents
  run as a second template, `switch-agent-<uid>-codex@.service`, which also
  allows the mount and sandboxing calls Codex's own sandbox needs. Run the
  setup again to install both; until then Codex agents run as the one
  template there is.
- **A provider login given to the machine leaves no copy behind.** When the
  login is withdrawn or replaced, or the agent is removed, the controller
  removes its files from the agent's state and its token from the agent's
  configuration, and an agent host that starts with no login removes any
  left. A failure is logged as an error. The copy written to check a login is
  removed once the check is done. An OpenCode console login lives in
  OpenCode's database, which goes with it.

#### Fixed
- **`gh` keeps its GitHub grant in a login shell.** The session names the
  PATH it builds in `SWITCH_SESSION_PATH`, and the Switch Cloud box image
  puts it back from `/etc/profile.d`. Codex runs every command as
  `bash -lc`, and Debian's `/etc/profile` sets PATH outright, which dropped
  Switch's `gh` wrapper: `gh` then ran with no token.
- **A Codex agent's commands no longer fail once before they run on a Switch
  Cloud box.** Codex gives each sandboxed command a network namespace of its
  own, which a box does not allow, so every command failed before it started
  (`bwrap: loopback: Failed RTM_NEWADDR`) and ran only after it was approved
  to leave Codex's sandbox. On a box the session now lets sandboxed commands
  use the network, which Codex's sandbox then leaves alone; its limits on
  where a command may write stay. The box's own egress rules limit the
  network as before.
- **An agent whose definition can no longer be applied is stopped.** One that
  was running when its definition became invalid used to keep running under
  the old one while its status read failed.
- **A Claude Code login that is there but does not work is reported as not
  signed in.** `claude auth status` only says a login or key is present, so a
  key left by an old install read as signed in while every session failed.
  When setting up, on a recheck, and whenever a login was not yet known to
  work, the controller now sends Claude Code one short test prompt, with the
  person's hooks off and stdin closed, and reports what it said if it fails,
  from its result, its `errors` or its stderr. A Claude Code too old to have
  `auth status` is reported as such instead of as a check that never finished.
- **A controller updates to the release Switch names while sessions sit idle.**
  It waited until no session existed on the machine, and a session connected to
  a room counted even with nothing to do, so a machine with long-lived sessions
  stayed `waiting_idle` for good. It now waits only until no session is in the
  middle of a turn. Each agent host reports which of its sessions are busy (one
  that has not said yet counts as busy), and the controller looks again every
  few seconds while it waits rather than at the next status report. Idle
  sessions in the controller's own process are restarted with it and resume
  their conversations; agents running in a process of their own keep running
  through it. An agent host too old to report busy sessions still holds the
  update while it has any session.
- **Agents running in a process of their own move onto the release the
  controller updated to.** Such an agent host (detached, or a systemd unit with
  separate users, as on Switch cloud machines) outlives the controller and kept
  the shared-host bundle it started with, so a fix in it reached the agent only
  when the agent was restarted by hand. Each agent host now records the bundle
  it runs (by SHA-256) in its `health.json`, and the controller restarts one on
  another bundle, or too old to say, once none of its sessions is mid-turn;
  idle sessions resume their conversations. A host that comes back still
  outdated is tried again after 10 minutes.
- **A refusal that cannot pass stops the controller instead of retrying it
  forever.** The server answers `protocol_unsupported` when it no longer speaks
  the controller's protocol and `invalid_credential` when it knows no controller
  by its credential, and marks both not retryable. The controller retried them
  every few seconds for as long as it ran. It now stops its agents and exits
  with a new code, `5` (update the controller) or `6` (enroll the machine
  again), and the systemd unit and launchd job it installs do not restart it on
  either.

#### Security
- **Its agents get the session host's security fixes, as in Switch
  Console.** Claude sessions take their MCP and connector tokens from the
  environment, not the command line. Pi asks before changing files outside its
  working directory, and before reading them unless bypass is on.
  `send_attachment` sends only files from the working directory or the
  session's downloads. Session folders and downloaded room files are private
  to the controller's user, the session host's control socket compares its
  secret in constant time, and an agent's sessions move with its folder.
- **The controller no longer installs an older release because the server
  names one.** It used to follow Switch back to any signed release, so a
  compromised server could return every controller to one with a known flaw.
  It now installs only newer releases, and reports a refused one as a failed
  update with the reason. To roll back, install the older release on the
  machine yourself. A version it cannot compare, its own included, is reported
  as that, naming the version, rather than as an older release.
- **Refuses a working directory inside its own data directory.** An agent whose
  definition names the data directory, anything in it, or a link leading there
  fails as `definition_invalid` and is never started, so its tools cannot read
  the controller credential, the sealing key or the relay tokens. The data
  directory's old `workspaces` folder, where the server put agents defined
  before the default moved to `~/.switch/agents`, is still allowed.
- **Applies bypass and outside directories only where the machine allows
  them.** What the machine's own user allowed is kept in `device-policy.json`
  in the data directory, never sent to Switch, and managed with
  `switch-agent-controller allow`, `disallow` and `policy` (or by Switch
  Console for the controller it runs), which take turns, so changes made at
  once all land. Until allowed, an agent asking for bypass (its definition's
  `auto_approve`, or a Claude Code `permissionMode` of `bypassPermissions` or
  `dontAsk` in its advanced configuration, which is then left out) runs with
  approvals and its status says why, and one asking for a directory outside
  the workspaces folder fails as `definition_invalid` with the command that
  would allow it. A change is applied within seconds, though a session in the
  middle of a turn finishes that turn as it started. A directory is checked
  with links followed, so a link inside the workspaces folder to somewhere
  else needs that place allowed. Agents run as Linux users of their own
  (`--separate-users`) are contained by their units and are not affected.
  Existing bypass agents and agents with their own directory on other
  controllers need allowing once after updating.
- **The macOS keychain store quotes its data directory.** A `--data-dir`
  holding a quote, backslash or newline no longer breaks, or adds a second
  command to, the `security -i` line that stores a secret. Entries for any
  other directory keep their names.
- **The controller cannot reach the cloud instance metadata service.** Its
  system unit (`install-service --separate-users`) now denies
  `169.254.169.254` and `fd00:ec2::254`, as its agents' units already did. On a
  Switch Cloud machine, one seat's controller could otherwise read the
  instance's user data, including another workspace's unused enrollment code.
  The unit also blocks new privileges, capabilities, SUID files and changes
  to the kernel's settings, modules, logs, cgroups, the clock and the
  hostname. It is rewritten the next time the setup runs, which a Switch
  Cloud machine does on every boot.

### [0.1.1] - 2026-10-07

#### Fixed
- **Installer falls back to `~/.local`** when it can't write to a system prefix, and
  takes a `--data-dir` to place the controller's data directory explicitly.

### [0.1.0] - 2026-10-07

#### Added
- **Installable on its own.** Each release publishes one npm package (the CLI and
  the shared-host bundle, no dependencies) and an `install.sh`, which checks Node,
  installs the newest release, and can enroll the machine and install the service
  in one go.
- **`install-service` / `uninstall-service`:** runs the controller as a systemd user
  unit on Linux or a launchd agent on macOS, restarted only after an error that may
  pass.
- **`doctor`:** checks Node, enrollment, the credential, the server (including a
  proxy that does not route `/v1` to switch-core), each provider CLI and its
  sign-in, the service, and updates.
- **`update`:** installs the newest release and restarts the service. `run` logs
  when a newer one exists.
- **`run --env-file` and `install-service --env-file`:** environment for the agents,
  such as provider API keys or Vertex AI and Bedrock settings. Sessions now inherit
  the Vertex and Bedrock variables Claude Code reads (`ANTHROPIC_VERTEX_PROJECT_ID`,
  `CLOUD_ML_REGION`, `ANTHROPIC_BEDROCK_BASE_URL`, …).
- **`enroll --secret-store`:** keeps the controller credential in the macOS keychain
  (the default on a Mac) or the desktop keyring, as well as in owner-only files (the
  default elsewhere).

---

## agent-runtime

The Switch protocol client and MCP runtime
(`console/packages/switch-agent-runtime/`). Version lives in its `package.json`.

### [Unreleased]

#### Changed
- **The rule for when to read the room names Zulip:** a message on Zulip
  comes with the channel's messages since the agent was last asked there,
  so it reads the room only when they say some are not shown or may be
  missing, and what others post while it works reaches it as context not
  to answer. The message type carries `room_context` and `context`.
- **`send_attachment` tells the agent when files didn't reach the messaging
  app** (Microsoft Teams and Google Chat): the result has a "Not delivered to
  …" line, from the server's `not_delivered`, instead of saying only that the
  files were sent.

#### Fixed
- **An agent's stream reopens when its socket goes silent**, as after the
  computer sleeps, instead of staying connected to nothing and missing every
  message.

#### Changed
- **Hosted sessions are told about rooms' routing modes**: a room set to One
  agent sends every untagged message to that agent, and Auto-route is named as
  a mode (`!routing auto`) rather than only `!auto-route on`.

#### Added
- **`send_attachment` tells the agent what Switch Trust did.** When Switch
  Trust redacted the caption, or flagged or could not fully check a file, the
  result has a `Switch Trust:` line with the same `trust` field `post_message`
  returns. It used to say only that the files were sent.
- **Waits its turn when Switch is busy opening connections.** A server
  pacing a reconnect storm refuses an open as `busy` with when to open again,
  which is this agent's place in its queue. The stream now waits that long,
  even right after a restart, instead of retrying on its own schedule.
- When the WebSocket never opens and the runtime asks for the event stream
  instead, the request carries `fallback=socket_never_opened` and the
  socket's close code as `fallback_close_code`, so the server's log can tell
  it from a client built before the socket. Opening the event stream straight
  away, against an old server, sends neither.

#### Security
- **`send_attachment` sends only files inside the session's working
  directory** or its downloaded attachments, with links followed, and refuses
  any other path with the reason. A file with more than one hard link is
  refused as well, unless it is an attachment the session downloaded, and a
  path named in another case is accepted on macOS and Windows.
  `download_attachment` saves each file readable by you alone, and replaces a
  link planted at its name rather than writing through it.
- **Requires the MCP TypeScript SDK 1.32.2 or later**, past its advisories for
  the Streamable HTTP server transport the session's Switch tools are served
  over.
- **`download_attachment` takes only a media handle Switch issued**
  (`switch-media://<id>`, or `mxc://<server>/<id>` from older history) and
  refuses anything else before asking the server. The room id is escaped in
  the request path, the file is always written directly inside the media
  directory, and a download stops at 100 MiB.

### [0.8.0] - 2026-09-25

#### Added
- Attaches as a hosted worker on agent-protocol 7: the event stream opens with
  the worker capability and host identity, hands the protocol-7 frames to the
  worker, stops for good on a terminal worker refusal or a superseded launch,
  and fences hosted up-calls by the connection and incarnation it holds.
- States a retained volume's layout version on open and uploads its cutover
  manifest until Switch confirms it.
### [0.7.2] - 2026-10-01

#### Fixed
- Event-stream handling hardened against a self-takeover and a silently
  dropped stream when a connection resumes after the machine sleeps (#621).

### [0.7.1] - 2026-09-30

#### Fixed
- **A connection no longer gives itself up to itself.** A placements or room
  subscribe request sent under one incarnation and answered after this client
  had reopened its own stream was refused as "taken over", naming this client
  as the new holder, and the client stood down for good with nobody else
  anywhere near the connection. Such a refusal now only fails the request,
  which is stated again on the next change or reconnect; a real takeover is
  still caught by the next heartbeat.

### [0.7.0] - 2026-09-25

#### Changed
- **The instructions say when the room is told an agent finished without
  replying.** When a turn for a message that named the agent ends without it
  doing anything in Switch, its session posts only that, none of its final
  text. A message event's `follow_up` field is typed too.
- Reworked for the host-owned session model: the runtime serves the Switch tool
  surface per session host while Console/sidecar own session lifecycle and
  switch-core relays (#543). No longer published on its own tag — ships inside
  Switch Console (0.36.0) and its sidecar.

### [0.4.3] - 2026-09-23

#### Added
- Support for reading any room the agent is a member of without connecting to it,
  and the create-from-template flow (#628, #405).

#### Changed
- Watcher ownership follows the console/sidecar split (#507).

#### Security
- Untrusted room-message bodies are fenced in the delivered prompt (#527).

### [0.4.1] - 2026-09-03

#### Fixed
- **A deleted room no longer wedges the whole connection.** When the client
  declared a room the server had dropped, the server refused the entire
  connection; the client reopened and re-declared the same room, so it was
  refused again — an unbreakable loop (measured at ~29 errors/min for over a
  day). A refusal that names one of our rooms is now terminal for that room: it
  is dropped, reported at error level, and the reduced room list is pushed over
  the same callback the server's own updates use, so the reopen is a strictly
  smaller request and cannot spin. Refusals that name no room keep their
  existing transport backoff (#353).
- **The heartbeat now backs off when the connection is rejected.** A 404/409 on
  `/connection/beat` means we are not attached and only a reopen helps, but the
  loop treated "the server answered" as recovery and beat on at full cadence —
  one rejected request every two seconds against a connection that could never
  reopen. A rejection now counts as a beat that did not land: reopen, then
  double the interval to the 30s cap on the same curve as every other failure;
  the first beat that lands returns to base cadence (#353).

#### Added
- Reap orphaned agent runtimes at boot: `reapOrphanedRuntimes` is now part of
  the package's public surface so the runtime and Switch Console share one
  definition of an abandoned runtime, and a session started on a dead host is
  cleaned up on the next start (#309).

### [0.3.3] - 2026-08-27

#### Fixed
- The runtime now exits when its host does, instead of running forever. Its
  intended shutdown path (via the transport's `onclose`) never fired for a host
  that was killed, crashed or force-quit, and the hook listener's TCP server
  plus the heartbeat and lease timers kept the process alive against a Switch
  that was already gone — leaving stale processes and loopback listeners piling
  up across sessions. Shutdown is now driven by four independent triggers —
  stdin `end`/`close`, termination signals, a stdout/stderr write error, and a
  parent-pid watchdog — so the process goes away whichever way its host vanishes
  (#307).

### [0.3.2] - 2026-08-19

#### Fixed
- An environment naming an agent but carrying no token now resolves against the
  local agent store instead of refusing to start. Any partial `SWITCH_*`
  environment was treated as a broken config, but that is the exact shape a host
  settings file produces when the credential is deliberately kept out of the
  working tree — and Claude Code exports its settings `env` block into the
  process, MCP subprocesses included. Switch Console writes exactly that shape for its own
  agents, so a session started by hand in a directory it set up degraded to
  `switch_unavailable` with a perfectly good store on disk beside it. The
  `configure` skill used to write it too; it no longer does, so this is a safety
  net for the Switch Console case rather than how the standalone path works.

  The agent id makes the lookup exact, so nothing is guessed: an id that matches
  no store entry, one belonging to a different server, or one claimed by two
  entries at once all still refuse. A token missing either of the others also
  still refuses — inferring where to send a credential is a different order of
  risk from inferring which one to send.
- Refuses a *partly* expanded environment instead of filling the gap from disk.
  Some `${SWITCH_*}` still literal while others resolved means a substitution
  step did not finish, which is not the same as a value deliberately omitted —
  and silently completing it from the store would authenticate as whatever is on
  disk without saying so. All three unexpanded is still the host's ordinary
  pre-expansion spawn.
- `normalizeEndpoint` folds scheme and host case. It went from grouping
  endpoints for display to gating whether an identity binds, and a
  differently-cased host is the same server.

### [0.3.1] - 2026-08-12

#### Changed
- The MCP server instructions no longer tell the agent to `read_context` on
  every message event, or to connect before every call. Reading is now
  conditional on a signal that the agent is actually behind — an unread count
  above zero, a gap warning, an unfamiliar thread, a long silence — and the
  connection is described as holding for the session rather than as a
  precondition to re-establish per call.

### [0.3.0] - 2026-08-11

#### Changed
- Published to **npmjs.com** under the **`@sandboxaq`** scope (was
  `@sandbox-quantum` on GitHub Packages), so `npx` fetches it with no login and
  nothing on disk — anyone, inside or outside SandboxAQ, can run the connector
  plugins. GitHub Packages required a `read:packages` token even for public
  packages, which `gh auth login` does not grant, so external consumers hit a
  404 naming neither the registry nor the missing credential.
- Publishing now authenticates by **npm trusted publishing (OIDC)** and runs in
  the `release` environment, so a pushed tag queues the publish for approval;
  builds carry `--provenance` and no npm token is stored.

The package name (`switch-agent-runtime`) and the runtime's behavior are
unchanged — only where and under what scope it ships. Version `0.2.x` was
skipped to `0.3.0` by request.

### [0.2.0] - 2026-08-10

#### Added
- Resolves its own Switch identity and credentials from the local agent store
  (`./.switch/agents/`), not only from the environment — so a connector-plugin
  session that is handed the server but no identity can start standalone instead
  of exiting before the handshake.
- `select_agent` tool: when the store names several agents on one server,
  identity is left open and `select_agent` binds it; the event stream and
  heartbeat start on bind rather than at boot.
- Degraded startup: on a resolution failure — no credentials, an ambiguous
  multi-server store, or an unreachable Switch — the runtime starts anyway and
  serves a single `switch_unavailable` tool whose result is the diagnostic,
  instead of vanishing so Switch tools read as silently missing.

#### Changed
- An unexpanded `${SWITCH_*}` placeholder now counts as absent rather than as a
  value, so a Claude connector session falls through to the store instead of
  dying on its own placeholder. Half a set of vars still refuses to start
.

### [0.1.6] - 2026-08-09

#### Added
- Declares its `agent-protocol` range, artifact name and release version on the
  event stream it already opens, so switch-core can record what is connecting
.
- Logs the server's declaration from the `connection_state` frame, so which
  versions were actually talking to each other is answerable from a bug report
  rather than a guess.

#### Changed
- Reports a failing event stream on a curve — first failure, then powers of
  two, plus a line when it recovers — instead of once per reconnect. The
  reconnect itself is unchanged; only the reporting is rationed, so a stack
  that is simply stopped costs a handful of log lines rather than one per
  session per 30s, forever.

### [0.1.5]

Releases before this changelog existed are in the git log. They are not
reconstructed here: an invented history reads exactly like a real one.

---

## sidecar

The remote runtime Switch Console deploys to an agent host. Versioned in
[`artifacts.yaml`](artifacts.yaml) and deployed by Switch Console rather than
published on its own.

### [Unreleased]

#### Added
- **`gh` picks up a GitHub permission within minutes of it being added.**
  When GitHub says an agent's token can't do something and Switch made that
  token without a permission (Issues, on a GitHub App set up before agents
  could work on issues), the session asks Switch for another, at most once
  every five minutes. It switches to the new token, and tells the agent to run
  the command again, only when the new one was made with more; otherwise it
  keeps the token that works and says nothing. A token that already has
  everything its grant asks for is kept.
- **A session says when a granted GitHub repository can't be reached.**
  When git or gh reaches for a repository that is in the agent's GitHub grant
  but that Switch can't reach now, the session tells the agent so, and that
  its owner fixes it in Switch, rather than calling it ungranted.
- Serves the session-side half of service grants: granted skills in each
  session, the GitHub credential helper and `gh` wrapper, and scrubbing of
  issued tokens, as Switch Console does.

#### Fixed
- **An agent's sessions move with its folder**, as in Switch Console.

#### Security
- **An id that names a file is checked before it is used.** Cancelling an
  attachment upload with an id such as `../x` could delete a file outside the
  upload folder; such ids, and conversation ids that are not file names, are
  now refused.
- **An agent's control port starts only that agent's sessions.** Asking an
  agent host to start or reattach a session checked nothing about whose it
  was, so a connection to one agent's port could restart, reconfigure or
  start a session of another agent on the same machine. It now refuses a
  session made out to, or already saved for, another agent.
- **The control socket compares its secret in constant time.**
- **Shell setup can no longer add environment variables beyond the inherited
  allowlist**, as in Switch Console.
- **Applies bypass and outside directories only where the host allows them**,
  as the agent-controller does, a Claude Code `permissionMode` that skips
  approvals included. On an SSH host that means running
  `switch-agent-controller allow` there; the agent's status names the exact
  command, with `--data-dir` when the controller runs from a data directory
  other than its default.
- **Gets the session host's other security fixes, as in Switch Console.**
  Claude sessions take their MCP and connector tokens from the environment,
  Pi asks before touching files outside its working directory,
  `send_attachment` sends only files from the working directory or the
  session's downloads, and session folders and downloaded room files are
  private.

### [1.9.12] - 2026-10-01

#### Changed
- Picks up the agent-runtime 0.7.2 event-stream fix it bundles (#621).

### [1.9.11] - 2026-09-30

#### Added
- **The room watcher records its connection to Switch in `health.json`** beside
  its other state, each time it changes, so Console can read it from the host
  instead of relying on a live connection to the sidecar.

#### Fixed
- **A stuck process can no longer block replacing a watcher.** Stopping a
  watcher or session host sent SIGTERM and waited; one waiting on a child that
  would never finish — a session host that hung up and stayed alive — never
  exited, so every update to that agent failed with "The SDK host has not
  stopped". A host asked to stop is now killed, with every process it started,
  if it has not gone after 10 s (a supervised host) or 20 s (one being
  replaced).
- **A session whose host hung up no longer blocks its room for good.** After a
  reset, a session host could finish and close its link to the watcher while a
  provider process it had started kept it alive. The watcher still saw it as
  running, so every room message failed and it was "started again" every five
  seconds, forever, without anyone being told. Now the host exits within five
  seconds of finishing whatever it left running; the watcher treats a host that
  hung up as gone, and stops it and what it started if it has not exited
  fifteen seconds later; and a session that still will not take a message after
  five starts in a row is left alone with its messages queued, and the room is
  told.

#### Changed
- Claude Code sessions accept their agent definition in the launch spec and pass
  it to the SDK, rather than reading `.claude/agents/<name>.md` on the host.
  Sessions saved by an earlier Console, which name the file, still relaunch.

### [1.9.10] - 2026-09-25

#### Changed
- Session handling refined: shared-agent-runtime initial prompt,
  session-command and stop-shared-session paths, and transcript handling. Ships
  with Switch Console 0.37.0.

### [1.9.9] - 2026-09-25

#### Changed
- Owns its agent sessions under the new host-owned session model; switch-core
  relays rather than owning session lifecycle (#543). Ships with Switch Console
  0.36.0.

### [1.9.8] - 2026-09-23

#### Changed
- Watcher ownership follows the console/sidecar split — remote watchers are
  parented by the sidecar (#507). Rebuilt on agent-runtime 0.4.3.

### [1.9.7] - 2026-09-03

#### Fixed
- Reap dead tmux targets so a pane whose tmux session has gone is not treated as
  a live one (#336).

#### Changed
- Rebuilt on agent-runtime 0.4.1 (a deleted room no longer wedges the whole
  connection, and the heartbeat backs off when the connection is rejected).

### [1.9.6] - 2026-09-01

#### Changed
- Rebuilt on agent-runtime 0.3.4, which reaps orphaned agent runtimes at boot.

### [1.9.5]

#### Changed
- Runs agent-runtime `0.3.3`, which now exits when its host does instead of
  leaving stale runtime processes and loopback listeners behind (#307). The
  client↔sidecar wire (ready line, endpoints, on-disk layout) is unchanged, so
  the major stays `1`.

### [1.9.4]

#### Fixed
- The remote session spawner clears the CLI first-run prompts that would
  otherwise leave a spawned session alive but never answering, matching the
  desktop-side fix (CHOO-2213). Behavior change only — the client↔sidecar wire
  (ready line, endpoints, on-disk layout) is unchanged, so the major stays `1`.

### [1.9.3]

#### Added
- The ready file carries a `deployer` field: the identity of the Switch Console
  install that started this sidecar, echoed from the environment it was
  launched with. It is the one thing on the host that says *whose* build is
  running — the content hash says only which. Purely additive, so no contract
  revision moves: an older client ignores the field, and a client reading a
  sidecar that omits it must treat that as unknown rather than as its own.
- Writes an agent's launch profile on the VM and completes the home-directory
  placeholder in its environment, so a provider that names a config file by
  absolute path (OpenCode's `OPENCODE_CONFIG`) launches correctly on a remote
  host. Additive — the client↔sidecar wire is unchanged, so the major stays `1`.

### [1.9.2]

#### Changed
- The remote session spawner now installs a provider's hooks whether they are
  delivered as config files or as a dropped plugin (OpenCode), mirroring the
  desktop side. A plugin-delivered provider previously launched on the VM with
  nothing installed and never reported that it stopped (#203). Behavior change
  only — the client↔sidecar wire (ready line, endpoints, on-disk layout) is
  unchanged, so the major stays at `1`.

### [1.9.1]

#### Changed
- Windows-compatible path and process handling in the session spawner, matching
  the desktop app's Windows fixes (#207). Behavior change only — the
  client↔sidecar wire (ready line, endpoints, on-disk layout) is unchanged, so
  the major stays at `1`.

### [1.9.0]

#### Changed
- Dropped the npm-registry-auth machinery (`npm-registry-auth.ts`): now that the
  agent runtime is published to public npmjs (CHOO-2021, CHOO-2023), the sidecar
  no longer needs a token to `npx` it. Behavior change only — the
  client↔sidecar wire (ready line, endpoints, on-disk layout) is unchanged, so
  the major stays at `1`.

### [1.8.0]

#### Added
- Declares its `sidecar-control` range in the ready file switchdash already
  reads.

#### Changed
- Three-part semver: `1.7` becomes `1.8.0`. **The major stays at 1** — every
  switchdash already in the field judges compatibility on the major and parses
  two parts, so `1.7` and `1.8.0` order correctly and neither side
  replaces the other. `2.0.0` would have every existing install treat this
  sidecar as incompatible and replace it while a newer install replaces it back
.
- The version no longer carries compatibility. It says which release is running;
  what the sidecar can speak is the `sidecar-control` range it now declares in
  its ready file.
- The version is declared in `artifacts.yaml` and generated into the code.
  Nothing else declares it — the sidecar is deployed by switchdash rather than
  published, so it has no packaging file of its own.

### [1.7]

Earlier versions used a two-part `x.y` scheme in which the major *was* the
compatibility signal. History for those is in the git log.

---

## switch-connector (Claude Code)

Was `connectors/claude-code-plugin/`. Version lived in
`.claude-plugin/plugin.json`.

Retired: this plugin no longer ships and nothing installs it. Kept as history.

### [Unreleased]

### [0.9.16] - 2026-09-23

#### Changed
- Skill updated for the recent room-workflow changes (reading a room you belong
  to without connecting, templates). Pinned agent-runtime moves to 0.4.3; the
  plugin version bumps so installs re-download (#628, #527).

### [0.9.14] - 2026-09-06
#### Changed
- Skill updated: Matrix references removed to match the Postgres-backed message
  store (#380). Plugin version bumps so installs re-download.

### [0.9.13] - 2026-09-06
#### Changed
- Skills updated for agent display names: the switch and configure skills note
  that agents may render under a human display name on the bridges (#330).
  Plugin version bumps so installs re-download.

### [0.9.12] - 2026-09-03
#### Changed
- Pin `@sandboxaq/switch-agent-runtime@0.4.1` (was `0.3.4`) — a deleted room no
  longer wedges the whole connection, and the heartbeat backs off when the
  connection is rejected. Plugin version bumps so installs re-download.
- Skill updated: documents user-defined external reference types and
  `list_all_references` for discovering references across the instance.

### [0.9.11] - 2026-09-01
#### Changed
- Pin `@sandboxaq/switch-agent-runtime@0.3.4` (was `0.3.3`) — picks up reaping
  of orphaned agent runtimes at boot.

### [0.9.10] - 2026-08-27
#### Changed
- Pin `@sandboxaq/switch-agent-runtime@0.3.3` (was `0.3.2`) — picks up the
  runtime's host-exit fix (#307), which stops stale runtime processes and
  loopback listeners piling up. Plugin version bumps so installs re-download.

### [0.9.9] - 2026-08-26
#### Fixed
- The `configure` skill's standalone feature list no longer claims the **task
  protocol** works — it was removed from the connector skills, so an agent
  reading the old list could try something unavailable. Plugin version bumped so
  installs re-download.

### [0.9.8] - 2026-08-24
#### Changed
- The `configure` skill's generated connect command now names the agent it was
  set up for, so a session started in a directory holding several agents answers
  `select_agent` on its own instead of asking the operator. Plugin version bumped
  so installs re-download (CHOO-2344).

### [0.9.7] - 2026-08-22
#### Fixed
- The room-workflow skill said a Telegram DM is adopted the way Mattermost's
  is, so an agent asked for a 1:1 on Telegram would tell the user to message
  the bot and wait for a room that never arrives. Telegram has no DM: a private
  chat with the bot is the lobby, which answers with setup guidance and
  provisions nothing. The skill now says so, and points at a group of two as
  the way to get DM-like behaviour (CHOO-2314).

### [0.9.6] - 2026-08-19

#### Changed
- Pin `@sandboxaq/switch-agent-runtime@0.3.2` (was `0.3.1`) — picks up the
  runtime's store-based credential resolution (CHOO-1862); the plugin version
  bumps so installs re-download.

#### Fixed
- **The `configure` skill no longer breaks the standalone path it exists to set
  up.** It wrote `SWITCH_API_ENDPOINT` and `SWITCH_AGENT_ID` into
  `.claude/settings.local.json`, and Claude Code turns that `env` block into real
  environment variables for everything it spawns — so every session it configured
  started with two of the three values set. The runtime takes a complete
  environment or none at all and refuses anything in between, deliberately, so
  those sessions got no Switch tools whatsoever while the token sat unread in
  `.switch/agents/<name>.json` beside them. The skill now writes the store and
  nothing else, which is the mode the runtime already supports on every published
  version; Step 1 strips any `SWITCH_*` an earlier run left in either settings
  file, and Step 9 writes `permissions.allow` alone.
- The hook no longer skips mediation on a standalone install. It read its
  credentials from the environment only, and the `configure` skill deliberately
  keeps the token out of there, so it reported itself unconfigured and returned
  without reporting or mediating anything — silently, on every tool call. It now
  falls back to the same `.switch/agents/*.json` store the runtime reads, keyed
  on the agent id the session recorded when it joined a room, and names the
  cause on stderr when it cannot resolve one instead of skipping quietly.
- The runtime resolves an agent id carrying no token against the store rather
  than refusing outright. The skill no longer produces that state, but Switch
  Console writes the same two keys for its own agents, so a session started by
  hand in a directory Switch Console set up hit the identical dead end.
- The `configure` skill read a `401` from the health probe as the wrong server
  and sent the user off to find a different URL. The bridge authenticates
  everything but a few public routes, so a path left on the end of an otherwise
  correct base URL answers 401 rather than 404 — the host was right and only
  needed stripping back.
- The hook resolves an identity the same way the runtime does in three more
  cases, each of which let a session run while its governance quietly did not.
  It folds endpoint case, as the runtime does, so a differently-cased host no
  longer binds in one and matches nothing in the other. It refuses a partly
  unexpanded `${SWITCH_*}` environment instead of completing it from disk. And
  it refuses a token that is missing either of the other two, rather than
  substituting a different credential from the store while the session itself
  refuses to start — a test had asserted that substitution as correct.
- A failed mediation check says so. Any error reaching the bridge — a revoked
  token, an unreachable server, a timeout — was swallowed and the tool call
  proceeded with nothing printed, which is indistinguishable from approval. The
  call still proceeds, because a bridge outage must not wedge a session, but it
  now says on stderr that it was not checked.
- The `configure` skill no longer overwrites a credentials file that belongs to
  another Switch setup. Its script writes `.switch/agents/<name>.json` by name
  alone and truncated whatever was there, which in a directory shared with a
  Switch Console install (or an earlier run against a different server) destroyed
  a token that is issued once and stored nowhere else. It now stops before
  registering if that file names a different Switch server, and reports which —
  the same guard the Codex skill and Switch Console's own write paths got. The
  subagent step gets it too, over
  `.claude/switch-subagents/<name>.settings.json`: that path is Claude-only, so
  it was outside that sweep, and it is checked across the whole batch before the
  bulk registration, since refusing afterwards would strand every agent in it.

#### Changed
- The `configure` skill is rebuilt on the standalone shape the Codex connector
  uses: registering and writing the credentials are separate steps that still run
  as one command (the API key is returned once), the env-var expansion pitfall
  sits beside the request it applies to rather than after the script that trips
  on it, the heredoc wrapper is shown rather than described, and the server URL is
  probed before anything depends on it. It also writes `permissions.allow` for the
  connector's tools, which Switch Console always did and a skill-configured
  install went without — so every room action stopped for an approval prompt.
- The per-project vs global scope choice is gone. Global wrote the identity
  machine-wide, but credentials are only ever read from the session's working
  directory, so it behaved as per-project with extra steps.
- The skill no longer asks for or sends `notify_user`, which left the platform
  when owner-linked addressing arrived. It had survived here as a step collecting
  a value the server no longer reads.
- Both room-workflow skills list the full set of reasons `switch_unavailable`
  can be the only tool, and both now point at the `configure` skill as the remedy
  for the ones it can fix.

### [0.9.5] - 2026-08-18

#### Changed

- The room-workflow skill no longer teaches the task protocol as an interaction
  mode: the lifecycle section is replaced by a short note that the protocol
  exists, is registered on the server, and must not be called yet, and the
  guidance to delegate rather than message is removed. The scoped-addressing
  material moves to its own section. Documentation only — the MCP/HTTP tool
  surface is unchanged (CHOO-1418).

### [0.9.4] - 2026-08-15

#### Changed

- The room-workflow skill describes owner-only addressing — the new default for
  agents created in Switch Console — and states that `send_targeted_message`
  now fails outright for a disallowed sender, and that in-room commands are
  covered by the policy too (CHOO-2137).

### [0.9.3] - 2026-08-14

#### Changed
- The room-workflow skill covers Telegram: attachments cross the bridge as real
  uploads, chats cannot be created by a bot at all (so `create_room` fails there
  for every channel type), forum topics thread natively, and formatting has no
  tables and a 4096-character cap (CHOO-1686). It also warns that a Telegram
  room may be mention-only, where unaddressed talk never reaches Switch at all
  and `read_context` cannot recover it — the one place the skill's "pull the
  rest with `read_context`" promise does not hold. The slash-command and
  attachment platform lists now also name Discord, which had been left out of
  both.
- The room workflow adds a Mattermost-only rule: post at the root there unless
  you were asked in a thread. Mattermost shows a threaded reply as a reply count
  under the original post rather than in the channel, so a first-time reader can
  take it for no answer. Threading is unchanged everywhere else.

### [0.9.2] - 2026-08-14
#### Changed
- The room-workflow skill lists `opencode` alongside `codex` and `claude-code`
  wherever it enumerates known agent types — the `list_agents` filter and the
  per-type options of `update_agent_detail` (#203). The plugin version bumps so
  installs re-download.

### [0.9.1] - 2026-08-12

#### Changed
- Pin `@sandboxaq/switch-agent-runtime@0.3.1` (was `0.3.0`) — picks up the
  runtime's conditional-read MCP instructions; the plugin version bumps so
  installs re-download.
- Skill: how to write in a room — answer first, plain words, a few sentences, one
  point per message — and post a one-line heads-up before going quiet for a long
  task, then return with the result in the same thread (#210).
- Skill: document the room-document and room-admin tools it had never
  mentioned — `load_internal_documents` (without which an agent cannot read a
  document attached to its own room), `list_references`, the
  `create`/`update`/`delete_room_document` trio, `add_users_to_room`, and
  `archive_room` / `unarchive_room`.
- The skill is state-aware: it loads once for a session instead of before every
  tool call, and no longer makes an agent reconnect and re-read the room to say
  one thing. The `description` still directs the agent to load the skill — a
  passive rewording stopped it loading at all in live runs — but says to load it
  once, and drops the 40-name tool inventory; a new "steady state" section says the connection holds for the
  session; and the unconditional "always read / always connect" instructions
  are replaced by triggers that fire on an actual signal.
- Skill: correct the paging instruction. It told agents to pass
  `oldest_timestamp` straight back as `before`, but the first is epoch
  milliseconds and the second is parsed as an ISO-8601 string, so the call
  raised instead of paging.

#### Fixed
- The channel's unread tally now resets when the agent reads the room. The
  `PostToolUse` matcher never included `read_context`, so the reset the hook
  already implemented was unreachable and the count only ever climbed from the
  moment a session connected.

### [0.8.1] - 2026-08-11

#### Changed
- Pin `@sandboxaq/switch-agent-runtime@0.3.0` — the runtime moved to public
  npmjs under the `@sandboxaq` scope (CHOO-2021), so `npx` no longer needs a
  GitHub token. The scope change had shipped without a plugin version bump and so
  never reached installs; this release carries it and bumps the plugin version so
  installs re-download.
- Skill: document `read_context`'s new response shape — `truncated` /
  `oldest_timestamp` and the per-entry `kind` — and tell the agent not to
  conclude anything from a truncated read.

#### Removed
- Dropped the `configure` skill's Step 0, which installed the private-repo /
  `gh` setup machinery, now that the repository is public. The skill itself
  stays; an earlier version of this entry said it had been removed wholesale,
  which it had not.

### [0.7.9] - 2026-08-09

#### Changed
- Bump the pinned `@sandbox-quantum/switch-agent-runtime` to `0.1.6`, so sessions
  pick up its rationed stream-failure reporting and version declaration
. The plugin version bumps with the pin so installs
  re-download it.

### [0.7.8]

Releases before this changelog existed are in the git log and in the plugin
manifest history.

---

## switch-connector-codex

Was `connectors/codex-plugin/`. Version lived in `.codex-plugin/plugin.json`.

Retired: this plugin no longer ships and nothing installs it. Kept as history.

### [Unreleased]

### [0.3.17] - 2026-09-23

#### Changed
- Skill updated for the recent room-workflow changes (reading a room you belong
  to without connecting, templates). Pinned agent-runtime moves to 0.4.3; the
  plugin version bumps so installs re-download (#628, #527).

### [0.3.15] - 2026-09-06
#### Changed
- Skill updated: Matrix references removed to match the Postgres-backed message
  store (#380). Plugin version bumps so installs re-download.

### [0.3.14] - 2026-09-06
#### Changed
- Skills updated for agent display names: the switch and configure skills note
  that agents may render under a human display name on the bridges (#330).
  Plugin version bumps so installs re-download.

### [0.3.13] - 2026-09-03
#### Changed
- Pin `@sandboxaq/switch-agent-runtime@0.4.1` (was `0.3.4`) — a deleted room no
  longer wedges the whole connection, and the heartbeat backs off when the
  connection is rejected. Plugin version bumps so installs re-download.
- Skills updated: document user-defined external reference types and
  `list_all_references` for discovering references across the instance.

### [0.3.12] - 2026-09-01
#### Changed
- Pin `@sandboxaq/switch-agent-runtime@0.3.4` (was `0.3.3`) — picks up reaping
  of orphaned agent runtimes at boot.

### [0.3.11] - 2026-08-27
#### Changed
- Pin `@sandboxaq/switch-agent-runtime@0.3.3` (was `0.3.2`) — picks up the
  runtime's host-exit fix (#307), which stops stale runtime processes and
  loopback listeners piling up. Plugin version bumps so installs re-download.

### [0.3.10] - 2026-08-26
#### Fixed
- The `configure` skill's standalone feature list no longer claims the **task
  protocol** works — it was removed from the connector skills, so an agent
  reading the old list could try something unavailable. Also corrects a
  `mcp_servers` → `mcpServers` reference. Plugin version bumped so installs
  re-download.

### [0.3.9] - 2026-08-24
#### Changed
- The `configure` skill's generated connect command now names the agent it was
  set up for, so a session started in a directory holding several agents answers
  `select_agent` on its own instead of asking the operator; the plugin README is
  updated to match. Plugin version bumped so installs re-download (CHOO-2344).

### [0.3.8] - 2026-08-22
#### Fixed
- The room-workflow skill said a Telegram DM is adopted the way Mattermost's
  is, so an agent asked for a 1:1 on Telegram would tell the user to message
  the bot and wait for a room that never arrives. Telegram has no DM: a private
  chat with the bot is the lobby, which answers with setup guidance and
  provisions nothing. The skill now says so, and points at a group of two as
  the way to get DM-like behaviour (CHOO-2314).

### [0.3.7] - 2026-08-19

#### Changed
- Pin `@sandboxaq/switch-agent-runtime@0.3.2` (was `0.3.1`) — picks up the
  runtime's store-based credential resolution (CHOO-1862); the plugin version
  bumps so installs re-download.
- The room-workflow skill lists the full set of reasons `switch_unavailable` can
  be the only tool, and points at the `configure` skill as the remedy for the
  ones it can fix (CHOO-1862).

### [0.3.6] - 2026-08-18

#### Changed

- The room-workflow skill no longer teaches the task protocol as an interaction
  mode: the lifecycle section is replaced by a short note that the protocol
  exists, is registered on the server, and must not be called yet, and the
  guidance to delegate rather than message is removed. The scoped-addressing
  material moves to its own section. Documentation only — the MCP/HTTP tool
  surface is unchanged (CHOO-1418).

#### Fixed

- The `configure` skill no longer overwrites a credentials file that belongs to
  another Switch setup. Its script writes `.switch/agents/<name>.json` by name
  alone and truncated whatever was there, which in a directory shared with a
  Switch Console install (or an earlier run against a different server) destroyed
  a token that is issued once and stored nowhere else. It now stops before
  registering if that file names a different Switch server, and reports which.

#### Changed
- Skill: list the full set of reasons `switch_unavailable` can be the only tool.
  The runtime is shared, so the identity failures added there apply here too;
  three of the six were missing.
- Skill: point at the `configure` skill as the remedy for the causes it can fix,
  rather than saying the state is unfixable from inside the session — the Codex
  `configure` skill shipped in 0.3.2, so the remedy now exists on both hosts.

### [0.3.5] - 2026-08-15

#### Changed

- The room-workflow skill describes owner-only addressing — the new default for
  agents created in Switch Console — and states that `send_targeted_message`
  now fails outright for a disallowed sender, and that in-room commands are
  covered by the policy too (CHOO-2137).

### [0.3.4] - 2026-08-14

#### Changed
- The room-workflow skill covers Telegram: attachments cross the bridge as real
  uploads, chats cannot be created by a bot at all (so `create_room` fails there
  for every channel type), forum topics thread natively, and formatting has no
  tables and a 4096-character cap (CHOO-1686). It also warns that a Telegram
  room may be mention-only, where unaddressed talk never reaches Switch at all
  and `read_context` cannot recover it — the one place the skill's "pull the
  rest with `read_context`" promise does not hold. The slash-command and
  attachment platform lists now also name Discord, which had been left out of
  both.
- The room workflow adds a Mattermost-only rule: post at the root there unless
  you were asked in a thread. Mattermost shows a threaded reply as a reply count
  under the original post rather than in the channel, so a first-time reader can
  take it for no answer. Threading is unchanged everywhere else.

### [0.3.3] - 2026-08-14

#### Changed
- The room-workflow skill lists `opencode` alongside `codex` and `claude-code`
  wherever it enumerates known agent types — the `list_agents` filter and the
  per-type options of `update_agent_detail` (#203). The plugin version bumps so
  installs re-download.

### [0.3.2] - 2026-08-12

#### Added
- A `configure` skill: the standalone setup path. Registers this Codex instance
  as a Switch agent and writes `.switch/agents/<name>.json` in the working
  directory, so `codex` reaches Switch with no Switch Console involved
  (CHOO-1936). It writes no MCP config — the plugin's `.mcp.json` stays the
  single server definition and the runtime resolves its own identity from the
  store (`switch-agent-runtime` 0.2.0+).

### [0.3.1] - 2026-08-12

#### Changed
- Pin `@sandboxaq/switch-agent-runtime@0.3.1` (was `0.3.0`) — picks up the
  runtime's conditional-read MCP instructions; the plugin version bumps so
  installs re-download.
- Skill: how to write in a room — answer first, plain words, a few sentences, one
  point per message — and post a one-line heads-up before going quiet for a long
  task, then return with the result in the same thread (#210).
- Skill: document the room-document and room-admin tools it had never
  mentioned — `load_internal_documents` (without which an agent cannot read a
  document attached to its own room), `list_references`, the
  `create`/`update`/`delete_room_document` trio, `add_users_to_room`, and
  `archive_room` / `unarchive_room`.
- The skill is state-aware: it loads once for a session instead of before every
  tool call, and no longer makes an agent reconnect and re-read the room to say
  one thing. The `description` is a trigger rather than a 40-name tool
  inventory — which also keeps it clear of Codex's skill-description budget,
  which silently truncates an overlong one; a new "steady state" section says
  the connection holds for the session; and the unconditional "always read /
  always connect" instructions are replaced by triggers that fire on an actual
  signal.
- Skill: an unread count is documented as proof you are behind, but its absence
  is no longer documented as proof you are current — Switch Console resets the
  tally on every line it delivers, not when the session reads.
- Skill: correct the paging instruction. It told agents to pass
  `oldest_timestamp` straight back as `before`, but the first is epoch
  milliseconds and the second is parsed as an ISO-8601 string, so the call
  raised instead of paging.

### [0.2.3] - 2026-08-11

#### Changed
- Pin `@sandboxaq/switch-agent-runtime@0.3.0` — the runtime moved to public
  npmjs under the `@sandboxaq` scope (CHOO-2021); the scope change had shipped
  without a plugin version bump and never reached installs, so this release
  carries it and bumps the plugin version to force re-download.
- Drop `SWITCHDASH_GITHUB_TOKEN` and `npm_config_userconfig` from the forwarded
  `env_vars` in `.mcp.json` — `npx` no longer needs a GitHub token now that the
  runtime is on public npmjs (CHOO-2023).
- Skill updated for `read_context`'s new response shape — `truncated` /
  `oldest_timestamp` and the per-entry `kind`.

### [0.2.1] - 2026-08-09

#### Changed
- Bump the pinned `@sandbox-quantum/switch-agent-runtime` to `0.1.6`. The plugin version bumps with the pin so installs re-download it.

### [0.2.0]

Releases before this changelog existed are in the git log and in the plugin
manifest history.

---

## switch-connector-opencode

Was `connectors/opencode-plugin/`. Version lived in `package.json`.

Retired: this plugin no longer ships and nothing installs it. Kept as history.

Unlike the other two connectors, nothing installs this one from a marketplace —
OpenCode has none. Switch Console writes its files directly, so the version is
for humans reading a diff rather than for an installer, and an install reports
the app version that wrote it rather than a version of its own.

### [Unreleased]

### [0.1.12] - 2026-09-23

#### Changed
- Skill updated for the recent room-workflow changes (reading a room you belong
  to without connecting, templates). The embedded agent-runtime pin moves to
  0.4.3; the version bumps so Switch Console re-writes the connector (#628, #527).

### [0.1.10] - 2026-09-06
#### Changed
- Skill updated: Matrix references removed to match the Postgres-backed message
  store (#380). (Delivered at the next Switch Console update, which rewrites the
  embedded connector.)

### [0.1.9] - 2026-09-06
#### Changed
- Skill updated for agent display names: the switch skill notes that agents may
  render under a human display name on the bridges (#330). (Delivered at the
  next Switch Console update, which rewrites the embedded connector.)

### [0.1.8] - 2026-09-03
#### Changed
- Pin `@sandboxaq/switch-agent-runtime@0.4.1` (was `0.3.4`) — a deleted room no
  longer wedges the whole connection, and the heartbeat backs off when the
  connection is rejected. (Delivered at the next Switch Console update, which
  rewrites the embedded connector.)
- Skill updated: documents user-defined external reference types and
  `list_all_references` for discovering references across the instance.

### [0.1.7] - 2026-09-01
#### Changed
- Pin `@sandboxaq/switch-agent-runtime@0.3.4` (was `0.3.3`) — picks up reaping
  of orphaned agent runtimes at boot.

### [0.1.6] - 2026-08-27
#### Changed
- Pin `@sandboxaq/switch-agent-runtime@0.3.3` (was `0.3.2`) — picks up the
  runtime's host-exit fix (#307). Reaches users with the next Switch Console
  release, which writes this connector.

### [0.1.5] - 2026-08-22
#### Fixed
- The room-workflow skill said a Telegram DM is adopted the way Mattermost's
  is, so an agent asked for a 1:1 on Telegram would tell the user to message
  the bot and wait for a room that never arrives. Telegram has no DM: a private
  chat with the bot is the lobby, which answers with setup guidance and
  provisions nothing. The skill now says so, and points at a group of two as
  the way to get DM-like behaviour (CHOO-2314).

### [0.1.4] - 2026-08-19

#### Changed
- Pin `@sandboxaq/switch-agent-runtime@0.3.2` (was `0.3.1`) — picks up the
  runtime's store-based credential resolution (CHOO-1862). The pin lives in
  `distribution.ts` and `opencode.json`; the version bumps so a re-written
  install is stamped fresh.

### [0.1.3] - 2026-08-18

#### Changed

- The room-workflow skill no longer teaches the task protocol as an interaction
  mode: the lifecycle section is replaced by a short note that the protocol
  exists, is registered on the server, and must not be called yet, and the
  guidance to delegate rather than message is removed. The scoped-addressing
  material moves to its own section. Documentation only — the MCP/HTTP tool
  surface is unchanged (CHOO-1418).

### [0.1.2] - 2026-08-15

#### Changed

- The room-workflow skill describes owner-only addressing — the new default for
  agents created in Switch Console — and states that `send_targeted_message`
  now fails outright for a disallowed sender, and that in-room commands are
  covered by the policy too (CHOO-2137).

### [0.1.1] - 2026-08-14

#### Changed
- The room-workflow skill covers Telegram: attachments cross the bridge as real
  uploads, chats cannot be created by a bot at all (so `create_room` fails there
  for every channel type), forum topics thread natively, and formatting has no
  tables and a 4096-character cap (CHOO-1686). It also warns that a Telegram
  room may be mention-only, where unaddressed talk never reaches Switch at all
  and `read_context` cannot recover it. The slash-command and attachment
  platform lists now also name Discord.
- The room workflow adds a Mattermost-only rule: post at the root there unless
  you were asked in a thread. Mattermost shows a threaded reply as a reply count
  under the original post rather than in the channel, so a first-time reader can
  take it for no answer. Threading is unchanged everywhere else.

### [0.1.0] - 2026-08-14

First release. Ships the Switch room-workflow skill, registers the Switch MCP
server in OpenCode's global config as a local server — so the runtime takes its
credentials from the session environment and none is written to disk — and
carries a reporting plugin that gives OpenCode sessions real working and
completed states, naming the tool a turn is currently running.
