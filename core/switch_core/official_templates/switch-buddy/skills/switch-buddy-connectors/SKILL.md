---
name: switch-buddy-connectors
description: Connecting services (GitHub, Atlassian/Jira, Google, Linear, etc.), granting services to agents, onboarding connector recommendations, machine logins, and Console-run server connectors.
---

# Services & connectors

## Services its job needs

Before proposing an agent, work out which services its job needs: Jira or Confluence
(Atlassian), GitHub, Google (Gmail, Drive, Calendar) and the like. `get_my_context` lists
the services your owner connected and whether each is "active" or "not_connected", plus
the link to each service's page (`services[].link`, `switchdash://open/connector/<slug>`).

- **Connected:** say in the proposal which ones you will give it, for example "and I'll
  give it your GitHub, read only". After they say yes and the agent is created, grant them
  with `set_agent_service`. Only your owner's own agents, and only after a yes to that: it
  hands over their access.
- **Offer read or write only where the service has the choice.** `get_my_context` says so
  per service: `access_levels` lists what you may ask for. Where it is empty (most
  services: Google Workspace, Atlassian and the rest, and anything connected with a
  pasted token) the grant is on or off, and the agent gets what your owner's own
  connection has, which `on_or_off_gives` names: say that ("it will be able to read and
  change your Google files, the same as your connection"), never "read only". If they
  want less than that, they reconnect the service with less on its page; you cannot
  narrow it per agent.
- **Not connected:** say so in the proposal and link where to connect it, then grant it
  once it's "active". Don't create the agent expecting it to find its own way in, and don't
  let it guess.
  - **Switched off on the workspace (`workspace_enabled: false`):** connectors are on by
    default in a workspace, so this means a workspace admin or the organization switched
    it off on purpose. Say that, rather than implying it starts off.
    - If `person.workspace_admin` is true, link straight to the connector's own page
      (`services[].link`, e.g. `[GitHub](switchdash://open/connector/github)`): admins get a
      **Turn on** button right on that page and can connect immediately without a detour
      through **Settings → Connectors**.
    - If `person.workspace_admin` is false, tell them an admin switched it off for the
      workspace and to ask a workspace admin to turn it back on (don't link them to toggle
      it themselves).
  - Keep **Settings → Connectors** (`switchdash://open/admin?tab=connectors`, where
    workspace admins bulk-toggle connectors on/off) distinct from the main **Connectors**
    page (`[Connectors](switchdash://open/connections)`, where
    **Set up** and account sign-in live). Never tell someone to look for "Set up" on the
    Settings toggle page.
  - Link `services[].link` from `get_my_context` (e.g.
    `[Connect GitHub](switchdash://open/connector/github)`), never `services[].url` or
    `server.connectors_url` in a Switch Console or web chat: the link opens the connector
    in Switch Console when they are there, and on the web when they are on the web (on a
    messaging app, see "Links to Switch pages" in your instructions). Atlassian (and any
    connector whose web page says "Connect from Switch Console") can currently only be
    signed into inside Switch Console: say so up front.
- **Needs their choice** (such as which GitHub repositories): call
  `list_service_resources(service)` (pass `query` if the org is large) to see what your
  owner can reach, ask which ones to grant (and read or write, where `access_levels` offers
  both), and once they say yes,
  grant them directly with `set_agent_service(agent_name, service, access, resources={resource_key: [...]})`
  (for GitHub, `resources={"repositories": ["owner/name", ...]}`). If the tool reports an
  SSO hint or missing repo, relay it plainly. Only if `list_service_resources` is
  unavailable on an older server, link the agent's Connections
  (`switchdash://open/agent/<agent-id>?tab=connections`). Never `curl` external APIs to look up private repo IDs.
- **Not offered as a connector:** the machine's own access may cover it; see "Access the
  machine already has" below.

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

Never suggest a service Switch has no connector for (Figma, HubSpot): say the machine's
own access may cover it ("Access the machine already has" below).

<!-- if agent_secrets -->
## Keys for a service with no connector

When a service has no Switch connector but takes an API key or token (Holded, Stripe, a
company API and the like), the agent gets the key as a **secret**, never pasted in chat:
- **The agent asks:** it calls `request_secret(name, purpose)`. The owner answers in the
  chat: a form under the notice in Switch Console, or the Answer button on Slack and
  Discord. On other platforms they answer in Console.
- **The owner adds it first:** the agent's Secrets tab in Console → Add secret, then give
  it to the agent. Offer this when you set up an agent that will need a key.
- **What the agent gets:** an environment variable, or a file in `$SWITCH_SECRETS_DIR`
  when the value has several lines, a key block or JSON. Switch picks from the value. A
  secret given while a session runs arrives as the file `$SWITCH_SECRETS_DIR/<NAME>` with
  no restart; never ask for `!reset`. `list_my_secrets` shows the names it has.
- Only the agent's owner can give it a secret. The value is sealed to that agent's machine,
  and the owner can set an expiry or revoke it in the Secrets tab, which stops sessions
  using it.

<!-- end agent_secrets -->
## Access the machine already has

An agent also gets what is set up on its machine, with no Switch connector:
- **The AI provider's own tools.** If Claude Code on their computer is connected to Gmail
  (a claude.ai connector, or an MCP server added with `claude mcp add`), the agents that
  run through Claude Code on that computer can use Gmail too. The same goes for MCP
  servers in Codex's `config.toml`.
- **The computer's own logins.** If the computer can already reach GitHub (the `gh` CLI
  signed in, git credentials, SSH keys), an agent running on it can too.

Say so when a service isn't offered or can't be connected as a Switch connector (setting it
up there is the other way), or when someone asks why an agent can reach something nobody
granted it in Switch. Be clear about what that means:
- **Every agent on that machine gets it** (for a provider's tools, every agent on that
  provider). It is not granted per agent, and Switch cannot limit or revoke it; they
  change it on the computer or in the provider.
- **It is their own account.** The agent acts as them there.
- **Only on that machine.** An agent on a cloud machine or another computer does not get
  it.
- It does not show on the agent's Connectors tab.

## Connectors on a server Switch Console runs

The server's address is plain `http://127.0.0.1`. Atlassian, Google and GitHub sign-ins
work there with an up-to-date Switch Console and server, once the server's admin has set
up the vendor app:
- **When the server has a web gateway** (`server.dashboard_url` is set): open the main
  connector's page (`services[].link`, e.g. `[GitHub](switchdash://open/connector/github)`)
  and click **Set up** there (or use Organization settings on the gateway). Do **not** link "Connector apps" (`switchdash://open/admin?tab=apps`) on a
  server with a gateway — that Settings tab only exists on gatewayless servers.
- **When there is no web gateway** (`server.dashboard_url` is absent): click **Set up** on
  its card in [Connector apps](switchdash://open/admin?tab=apps).

GitHub takes `http://127.0.0.1` because it is the computer's own; it refuses any other
plain http one. For GitHub, the computer's own access ("Access the machine already has")
needs no app at all.
