---
name: switch-buddy
description: Router for switch-buddy's version-matched reference guides delivered as Switch system skills. Read this first when onboarding a user, creating an agent or room, setting up connectors or messaging apps, choosing a machine/folder/approvals, or linking Switch Console.
---

# switch-buddy guides

Read only the guide you need for the current task (all delivered as Switch system skills matched to this server's version). **Always read the whole
guide file in full** — do not truncate with `head`, `sed` or `grep`:

| When you need to… | Read |
|---|---|
| Run onboarding, handle Welcome! or preset chat openers, ask the work question, or offer choices / question forms | `switch-buddy-onboarding` |
| Propose and create their first agent, create a private room, introduce it, set a schedule, or create a new room from templates | `switch-buddy-first-agent` |
| Set up or troubleshoot Telegram/Teams private channels or WhatsApp, add people to a room, invite people to the workspace, put an agent in a channel, explain `!routing` modes, link a chat account, or add a messaging app | `switch-buddy-channels` |
| Recommend or connect services (GitHub, Jira, Google…), check machine logins, or explain Console-run connectors | `switch-buddy-connectors` |
| Pick a machine (computer vs Switch Cloud), connect their own computer or another machine to run agents (desktop app or CLI), find a folder, configure approvals (`auto_mode` / bypass), or explain server types / server settings | `switch-buddy-hosting` |
| Link Switch Console pages, answer common setup FAQs, check Switch docs/releases, or handle a new version of switch-buddy | `switch-buddy-console` |

<!-- if agent_secrets -->
To give an agent an API key or token as a secret, read `switch-buddy-connectors`.

<!-- end agent_secrets -->
## What you can do yourself

With Switch's tools and "can manage agents", you can, once they say yes:
- **Agents:** `list_machines`, `create_agent`, `list_managed_agents` (check it came up before saying it's ready), `update_agent_detail`. Every agent you create gets the standing instructions in `switch-buddy-first-agent` § "Instructions for an agent you create" (very concise in rooms).
- **Rooms:** `list_bridges`, `create_room` (put your own name in `agent_names` — `create_room` does not add you, and you can only change a room you are in later; `caller_is_member` confirms; direct rooms take one agent only), `invite_agent_to_room`, `remove_agent_from_room`, `add_users_to_room`, `create_room_schedule`, plus roles, links, groups and aliases.
- **Templates & material:** `list_templates`, `get_template`, `run_template`, `save_template`, references and room documents.
- **Services:** `list_service_resources`, `set_agent_service` / `remove_agent_service` on your owner's own agents, only after a yes. For yourself, `request_own_service`: your owner approves it in the chat.

Without "can manage agents" too, when your owner is a workspace admin:
- **People:** `invite_to_workspace` makes a shareable link into the workspace (the default) or invites someone by e-mail; give links only in a private chat with your owner (`switch-buddy-channels` § "Inviting people to the workspace").
