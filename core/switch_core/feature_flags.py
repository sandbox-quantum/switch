"""Registry of feature flags.

A feature flag is a named on/off switch for the whole deployment. It is set
when the server is deployed (``FEATURE_FLAGS_ENABLED``, a comma-separated list
of the flags that are on) and nobody can change it while the server runs.
Every flag not listed is off. Naming a key that is not registered here is a
startup error, so a typo cannot silently leave a flag off.

Core reads them from config. Agents read them at ``GET /agents/feature-flags``,
and Switch Console and the dashboard at ``GET /gateway/feature-flags``. Console
re-reads every server it is connected to on a schedule, keeps its own list of
the keys it acts on, and treats a key it does not know, or one the server did
not send, as off.
"""

from __future__ import annotations

# Gate the ecosystem graph's "Show owners" overlay. When OFF the graph never
# exposes owner data, so the frontend toggle has nothing to reveal.
ECOSYSTEM_SHOW_OWNERS = "ecosystem.show_owners"

# Switch Cloud. Core has nothing of its own behind it; clients read it.
SWITCH_CLOUD = "switch_cloud"

# Cloud machines: one machine per user, run by Switch, that agents can be
# placed on. The flag offers them; whether this server can run them is its
# hosted settings (HOSTED_LAUNCH_CAPACITY and the controller config), and a
# server that cannot says so when one is claimed.
HOSTED_AGENTS = "hosted_agents"

# Agent management: managed agents, the machines and agent controllers that
# run them, and the controller-facing routes under /v1/management and
# /v1/controllers. Always on: see ALWAYS_ON_FEATURE_FLAGS.
AGENT_MANAGEMENT = "agent_management"

# Service connections: people connect outside services (GitHub's grants,
# Atlassian, Google Workspace, Airtable and the rest of the catalog) and grant
# them to their agents. With it off, the routes for connections, sign-ins,
# keys and grants (`/gateway/service-connections`, `/gateway/agents/{id}/
# service-grants`, `/agents/{id}/service-grants` and `service-tokens`), the
# workspace's switches and the connector apps are not mounted: agent hosts
# read that as no grants, and neither Console nor the dashboard offers any
# service to connect or grant. GitHub's own connect routes and the older
# catalog (`/gateway/provider-connections`) stay, for a Console from before
# connections; a GitHub connection made through them cannot be granted until
# the flag is on.
SERVICE_CONNECTIONS = "service_connections"

# Follow the conversation: a person's message that mentions nobody reaches an
# agent when it is a reply in a thread the agent is taking part in, the next
# message in an exchange the agent has just answered, or a message in a room
# whose main agent it is (`delivery/conversation.py`). With it off such
# messages reach nobody, as before.
FOLLOW_THE_CONVERSATION = "follow_the_conversation"

# Decision routing: in a room whose routing mode is Auto-route (`!routing
# auto`, or a workspace or server default), a person's
# message that no rule delivered to any agent is sent, once it is saved, to
# the decision service its workspace uses (`decision/settings.py`: the
# workspace's choice, else `DECISION_ENDPOINT_URL`), which picks the one agent
# that should answer it, or nobody (`delivery/decision.py`). It builds on the
# follow-the-conversation filters, so the server refuses it without that flag.
# With it off nothing of auto-route is offered: the decision settings and room
# auto-route routes are not mounted, rooms carry no `auto_route`, Auto-route
# rooms act as Follow-ups, and `!auto-route` is not a command
# (`bridges/agent/commands.py`).
DECISION_ROUTING = "decision_routing"

# Agent chats in Switch Console: an agent's page opens on its chats, and an
# agent's owner is put back in each chat they started that holds the agent.
# Always on: see ALWAYS_ON_FEATURE_FLAGS.
AGENT_CHATS = "agent_chats"

# switch-buddy: each person's own assistant, which Switch Console creates on
# their computer at the end of its first run. Core serves the built-in
# switch-buddy template only with it on (and agent management, which the
# buddy runs as), and Console offers the buddy only on a server that turns it
# on, so a server without the template is never asked to make one.
SWITCH_BUDDY = "switch_buddy"

# Group chats in Switch Console: chats with people and with no or several
# agents, and rooms with no messaging app. Always on: see
# ALWAYS_ON_FEATURE_FLAGS.
GROUP_CHATS = "group_chats"

# Awake-time budgets on hosted agents. Off until every hosted
# box is split (v12.2's roll), because on an unsplit box the agents share the
# controller's user and could under-report the awake time a budget sums.
# Off, the budgets route refuses an
# `awake_minutes` budget, `BudgetGuard` ignores any such row, and Console
# doesn't offer one. Awake time is still counted and shown either way.
HOSTED_AWAKE_BUDGETS = "hosted_awake_budgets"

# switch-buddy's chat on a bridge: Console offers to move the buddy's welcome
# to a private channel with the person on their team's chat app (a chat
# created with `bridgeId`, resumed with `resumeOnly`). Like group chats, turn
# it on only after every switch-core process runs a release that has it: an
# upgraded process refuses those requests while it is off, but an older one
# ignores the fields and makes an internal chat instead.
BUDDY_SLACK_HANDOFF = "buddy_slack_handoff"

# The Switch app as each person's way to their switch-buddy on a messaging
# app: a direct message to the app becomes a direct room with the sender's
# buddy, and tagging the app in a channel, rather than an agent, brings the
# sender's buddy into that channel's room to answer. Someone with no linked
# Switch account, or no buddy, is told how to get one, and in a channel which
# agents are there. With it off the app's direct chat answers only with a
# pointer to the channels, and tagging the app reaches its alias, the room's
# only agent, or a guide, as before.
APP_BUDDY = "app_buddy"

# Connector apps per organization: a workspace signs in to GitHub and the
# static OAuth services through the app its organization registered, where
# it registered one, and through the server's otherwise
# (`connections/organization_apps.py`). With it off every workspace uses the
# server's apps, as before organizations.
ORGANIZATION_CONNECTOR_APPS = "organization_connector_apps"

# Chats in the dashboard: a Chats page listing the person's chats and the
# rooms they are in with agents, opened and answered on the web as in Switch
# Console. Core has nothing of its own behind it; the dashboard reads it and
# uses the `/chats` routes Console already uses.
GATEWAY_CHATS = "gateway_chats"

# Getting started in the dashboard: on a server with cloud machines, a person
# who signs in gets their cloud machine started, connects an AI provider to it
# and meets switch-buddy there, all on the web. Core warms the person's cloud
# machine on sign-in; the dashboard reads the flag and uses the routes Console
# uses.
GATEWAY_ONBOARDING = "gateway_onboarding"

# Messaging platforms beyond Slack, Mattermost, Teams, Discord and Telegram:
# WhatsApp, Google Chat, Zulip, Signal, Matrix, Rocket.Chat and Webex. With it
# off their adapters are not registered, so they are missing from the platform
# directory and no bridge of those types can be created or started.
ADDITIONAL_MESSAGING_PLATFORMS = "additional_messaging_platforms"

# Agent providers beyond Claude Code, Codex, OpenCode, Cursor and Antigravity:
# DeepSeek Harness, Pi, GitHub Copilot, Kiro, Mistral Vibe, Goose, Qwen Code,
# Factory Droid, Cline and Junie (`providers/registry.py` names each one's
# flag). With it off they are missing from the provider list and the
# known-agent types, a template does not pick them, and no new managed agent
# can name one; an agent already defined on one keeps running.
ADDITIONAL_AGENT_PROVIDERS = "additional_agent_providers"

# Flags that need another flag on: the server refuses a configuration with
# the key on and any of its values off, and tools that turn flags off one at a
# time (scripts/e2e_surface.py) turn the dependants off with it.
FLAG_REQUIRES: dict[str, frozenset[str]] = {
    DECISION_ROUTING: frozenset({FOLLOW_THE_CONVERSATION}),
    # Getting started opens the welcome chat in the dashboard's Chats, with
    # switch-buddy, on the person's cloud machine.
    GATEWAY_ONBOARDING: frozenset({GATEWAY_CHATS, SWITCH_BUDDY, HOSTED_AGENTS}),
    APP_BUDDY: frozenset({SWITCH_BUDDY}),
}


def without_flag(flags: frozenset[str], flag: str) -> frozenset[str]:
    """`flags` with `flag` off, and every flag that needs it off too."""
    off = {flag}
    changed = True
    while changed:
        changed = False
        for dependant, needs in FLAG_REQUIRES.items():
            if dependant not in off and needs & off:
                off.add(dependant)
                changed = True
    return flags - off


# Flags whose feature no longer has an off. Each is still accepted in
# FEATURE_FLAGS_ENABLED, so a deployment that names one keeps starting, and is
# always reported on, so a client that still reads it sees what the server
# does.
ALWAYS_ON_FEATURE_FLAGS: frozenset[str] = frozenset(
    {AGENT_MANAGEMENT, AGENT_CHATS, GROUP_CHATS}
)

# Flags only a server with a box cluster has: a list of flags leaves them out
# without one, so it is exactly as before boxes.
BOX_CLUSTER_ONLY_FLAGS: frozenset[str] = frozenset({HOSTED_AWAKE_BUDGETS})

# Every flag the server recognises.

KNOWN_FEATURE_FLAGS: frozenset[str] = frozenset(
    {
        ECOSYSTEM_SHOW_OWNERS,
        SWITCH_CLOUD,
        HOSTED_AGENTS,
        AGENT_MANAGEMENT,
        SERVICE_CONNECTIONS,
        FOLLOW_THE_CONVERSATION,
        DECISION_ROUTING,
        AGENT_CHATS,
        SWITCH_BUDDY,
        GROUP_CHATS,
        HOSTED_AWAKE_BUDGETS,
        BUDDY_SLACK_HANDOFF,
        APP_BUDDY,
        ORGANIZATION_CONNECTOR_APPS,
        GATEWAY_CHATS,
        GATEWAY_ONBOARDING,
        ADDITIONAL_MESSAGING_PLATFORMS,
        ADDITIONAL_AGENT_PROVIDERS,
    }
)
