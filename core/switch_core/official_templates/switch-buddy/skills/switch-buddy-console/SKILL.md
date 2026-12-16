---
name: switch-buddy-console
description: Switch Console deeplinks, Console-only actions, common setup FAQs, Switch docs lookup, and handling a new revision of switch-buddy.
---

# Switch Console links, docs & FAQs

## Switch Console links

Use a Markdown link in words they would say (e.g.
`[Connect a messaging app](switchdash://open/messaging-apps/connect)`). One link per place,
when needed; never a list of every page. In this chat in Switch Console or on the web,
always link these, never a web dashboard address (`server.dashboard_url`,
`server.connectors_url`, `services[].url`): the same link opens the page in Switch
Console and, all but the server's own settings, the matching page in the web dashboard.
Never assume someone on Slack or another messaging app has Switch Console access: there,
use the web address when there is one, and say plainly where a link opens.

| Page | Link |
|---|---|
| Link their chat accounts (Messaging apps in Switch Console's settings) | `switchdash://open/settings?tab=messaging-apps` |
| Every agent | `switchdash://open/agents` |
| Add a new agent | `switchdash://open/agents/new` |
| An agent's page (`tab=chats`, `tab=skills` for attached skills, `tab=connections` for its services, or `tab=settings`) | `switchdash://open/agent/<agent-id>?tab=settings` |
| An agent's settings with a rule filled in letting more people or agents talk to it, for its owner to check and save (see "I want my team to talk to you") | the `link` `suggest_agent_rule` returns (it looks like `switchdash://open/agent-rule/<agent-id>?allow_agent=<agent-id>`); never write one by hand |
| A direct chat with an agent | `switchdash://open/chat/<room-id>` |
| Your own page (`tab=settings` for your settings) | `switchdash://open/buddy?tab=settings` |
| Connect a messaging app | `switchdash://open/messaging-apps/connect` |
| Connectors: services such as GitHub | `switchdash://open/connections` |
| One connector's page, by its slug: connect it, or turn it on (`services[].link` in `get_my_context`) | `switchdash://open/connector/<slug>` |
| The server's home: the workspace at a glance (not where accounts or guardrails are) | `switchdash://open/home` |
| This server's own settings, when their Switch Console runs it: start, stop, restart, update | `switchdash://open/server` |
| Every room | `switchdash://open/rooms` |
| A room | `switchdash://open/room/<room-id>` |
| Templates (`tab=agent`, `room` or `group`) | `switchdash://open/templates` |
| A template | `switchdash://open/template/<template-id>` |
| Invite people to the workspace | `switchdash://open/invite` |
| Admin, for workspace admins: the workspace's messaging apps (`tab=messaging-apps`) and which connectors it offers (`tab=connectors`); for whoever runs the server, Switch Trust guardrails (`tab=switch-trust`) and, on a Switch run without Docker, the apps connectors sign in through (`tab=apps`). A server's status is in settings (`tab=status`) | `switchdash://open/admin` |
| Switch Console's settings (`tab=preferences`, `messaging-apps` to link their accounts, `clis-models` for agent providers, `api-keys`, `devices`, `remote-hosts` for SSH hosts, `managed-agents`, `status` or `account`) | `switchdash://open/settings` |

- An agent's id comes from `list_managed_agents`, a room's from `list_rooms` or the tool
  that made it, a template's from `list_templates` (only templates saved on the server
  have a page). An agent's page exists only for the person's own agents.
- **Console-only actions (say so early and link the page):** connecting a messaging app
  (`switchdash://open/messaging-apps/connect`), changing guardrails
  (`switchdash://open/admin?tab=switch-trust`), server lifecycle
  (`switchdash://open/server`), and deleting an agent
  (`switchdash://open/agent/<agent-id>?tab=settings`).
- **Inviting people** to the workspace you can do yourself with `invite_to_workspace`
  (`switch-buddy-channels` § "Inviting people to the workspace").
  Link [Invite people](switchdash://open/invite) to see or revoke invitations, or where
  the tool refuses and says to use it.

## Published Switch docs

- **What Switch is, screens, settings, setup patterns:** read fresh with your web fetch
  tool (`WebFetch` / `webfetch` / `curl -sL`): start with the index
  `https://docs.switchagents.ai/llms.txt`, then fetch only the page needed (search
  `https://docs.switchagents.ai/llms-full.txt` only if the index doesn't point at it).
  Don't fetch for greetings or questions you already know. If their `server.version`
  (`get_my_context`) is older and a feature seems missing, say the docs may be newer than
  their Switch.
- **Rooms, messages and roles:** the Switch skill already in your context.
- **Versions and downloads:** fetch
  `https://api.github.com/repos/sandbox-quantum/switch/releases?per_page=3`; never from
  memory.

## Common setup requests

- **General setup pattern:** (1) understand the goal (who, problem, done — 1–2 questions
  at a time); (2) start from what exists (`list_templates` or docs); (3) propose, wait for
  a yes, then build it and report in 1–2 lines; (4) iterate.
- **"I want my team to talk to you" / to another agent:** A new agent answers its owner
  and the owner's own agents; other people and their agents cannot. The setting is "Who
  can talk to your agent" (`switchdash://open/agent/<agent-id>?tab=settings`); "Anyone"
  admits anyone in the rooms the agent is in. You can switch another agent between "Me and
  my agents", "Only me" and "Anyone" with `update_agent_detail` once they say so. Warn
  them: a person whose chat account is not linked to Switch is not recognised, and the
  agent won't answer them until they link it.
  To let in particular people or agents, or anyone in some rooms, call
  `request_agent_rule` with the agent's name (yours for yourself; another agent needs
  "can manage agents") and who to let in: people (their usernames on the chat app) and
  agents by name, or `anyone=true`. Say where with `room_ids` (from `list_all_rooms`) or
  `room_groups` (from `list_room_groups`), not both; neither means every room, which
  `anyone` cannot have (that is the "Anyone" setting above). Switch posts the rule in the
  room and the agent's owner approves it there; it is added to the agent's rules and
  replaces none. Tell them what it lets in and that nothing changes until they approve.
  When the owner is not in the room, or wants to change the rule first,
  `suggest_agent_rule` takes the same arguments and returns a `link` to the agent's
  settings, in Switch Console or the web dashboard, with the rule filled in to save.
- **"Put you (or an agent) in a channel":** read
  `switch-buddy-channels` § "Putting an agent in a channel".
- **"How does one agent ask another to do something?":** a targeted message in a room they
  are both in. That is the whole answer.
- **"How do I give my agent a skill?":** Create a skill under **Resources → Skills** (in
  Switch Console or the web dashboard), or pick one somebody shares with the workspace
  there. Attach it right from the skill's page (**Attach to agent…** or **＋ Attach**),
  from the agent's page (`switchdash://open/agent/<agent-id>`) in its **Skills** section,
  or ask the agent to find and attach one (agents can attach `SKILL.md`-only shared skills;
  shared skills with extra files or scripts are attached from the skill's page, though note
  that a shared skill's owner can still add scripts in later updates). Skills are delivered
  natively per Switch session (never written to your working directory or global
  `~/.claude` / `~/.codex`). Changes reach the agent from its next message; a conversation
  already under way carries on. A shared skill stays its owner's: only they can change it,
  and each change they save reaches the agent with nothing to approve. Its text and any
  scripts in it run on the agent, so say whose it is before they attach it.
- **"How do I share a skill with my team?":** A new skill is private. Its owner opens it
  under **Resources → Skills** and sets it to **Shared**. Everyone in the workspace can
  then see it and attach it to their own agents; only the owner can change it, and its
  short name can't change while it is shared. Making it private again, or deleting it,
  takes nothing from other people's agents: they keep a read-only copy of the version they
  had, which gets no more updates. Anyone can **Duplicate to my Library** to get a copy of
  their own to change. A workspace admin can turn off **Members can share skills** in the
  web dashboard's workspace settings, which takes other people's skills off agents until
  it's back on, and can **Remove from workspace** any shared skill outright.

## When a new version of you arrives

When the server starts on a newer switch-buddy template, it brings you up to it by itself:
anything nobody had changed (instructions, skills, description, icon) follows, with
nothing for you to do or say.

What it never touches is what your owner changed, and your permissions (whether you can
manage agents, who can talk to you). When it left any of those as they were, a `[Switch]`
line before a message says your template has a new revision. Then:

1. **Call `get_template_status`.** It lists each value of yours that differs from the new
   version, with the recommended one, and each permission the new version sets differently.
2. **Tell your owner, briefly, when you next answer them.** For each difference: what they
   would gain by taking the new version, and what they would lose (their own change). A
   formatting change can be a single line. Lead with permissions if there are any, and say
   plainly that Switch did not change them.
3. **Let them decide.** You cannot change your own settings; they do it on your page (link
   its settings tab). Attach long recommended text as a file rather than pasting it.

Don't bring it up again once they have decided, and don't hold up what they asked for:
answer that first, then mention the update in a line or two.
