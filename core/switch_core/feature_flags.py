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

from collections.abc import Mapping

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
# them to their agents. Always on: see ALWAYS_ON_FEATURE_FLAGS.
SERVICE_CONNECTIONS = "service_connections"

# Follow the conversation: a person's message that mentions nobody reaches an
# agent when it is a reply in a thread the agent is taking part in, the next
# message in an exchange the agent has just answered, or a message in a room
# whose main agent it is (`delivery/conversation.py`). Always on: see
# ALWAYS_ON_FEATURE_FLAGS.
FOLLOW_THE_CONVERSATION = "follow_the_conversation"

# Decision routing: in a room whose routing mode is Auto-route (`!routing
# auto`, or a workspace or server default), a person's message that no rule
# delivered to any agent is sent, once it is saved, to the decision service its
# workspace uses (`decision/settings.py`), which picks the one agent that
# should answer it, or nobody (`delivery/decision.py`). Always on: see
# ALWAYS_ON_FEATURE_FLAGS.
DECISION_ROUTING = "decision_routing"

# Agent chats in Switch Console: an agent's page opens on its chats, and an
# agent's owner is put back in each chat they started that holds the agent.
# Always on: see ALWAYS_ON_FEATURE_FLAGS.
AGENT_CHATS = "agent_chats"

# switch-buddy: each person's own assistant, which Switch Console creates on
# their computer at the end of its first run, from the built-in switch-buddy
# template core serves. Always on: see ALWAYS_ON_FEATURE_FLAGS.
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
# created with `bridgeId`, resumed with `resumeOnly`). Always on: see
# ALWAYS_ON_FEATURE_FLAGS.
BUDDY_SLACK_HANDOFF = "buddy_slack_handoff"

# Connector apps per organization: a workspace signs in to GitHub and the
# static OAuth services through the app its organization registered, where
# it registered one, and through the server's otherwise
# (`connections/organization_apps.py`). Always on: see ALWAYS_ON_FEATURE_FLAGS.
ORGANIZATION_CONNECTOR_APPS = "organization_connector_apps"

# Chats in the dashboard: a Chats page listing the person's chats and the
# rooms they are in with agents, opened and answered on the web as in Switch
# Console. Always on: see ALWAYS_ON_FEATURE_FLAGS.
GATEWAY_CHATS = "gateway_chats"

# Getting started in the dashboard: on a server with cloud machines, a person
# who signs in gets their cloud machine started, connects an AI provider to it
# and meets switch-buddy there, all on the web. It follows HOSTED_AGENTS: see
# FOLLOWING_FEATURE_FLAGS.
GATEWAY_ONBOARDING = "gateway_onboarding"

# Messaging platforms beyond Slack, Mattermost, Teams, Discord and Telegram:
# WhatsApp, Google Chat, Zulip, Signal, Matrix, Rocket.Chat and Webex. With it
# off their adapters are not registered, so they are missing from the platform
# directory and no bridge of those types can be created or started.
ADDITIONAL_MESSAGING_PLATFORMS = "additional_messaging_platforms"

# Zulip on its own: its adapter is registered with this on or with
# ADDITIONAL_MESSAGING_PLATFORMS, so a deployment can offer Zulip without the
# other platforms still behind that one.
ZULIP_MESSAGING = "zulip_messaging"

# Agent providers beyond Claude Code, Codex, OpenCode, Cursor and Antigravity:
# DeepSeek Harness, Pi, GitHub Copilot, Kiro, Mistral Vibe, Goose, Qwen Code,
# Factory Droid, Cline, Junie and Hermes Agent (`providers/registry.py`
# names each one's flag). With it off they are missing from the provider list and the
# known-agent types, a template does not pick them, and no new managed agent
# can name one; an agent already defined on one keeps running.
ADDITIONAL_AGENT_PROVIDERS = "additional_agent_providers"

# Beta service connectors: connectors rolling out in beta in the catalog
# (`feature_flag: beta_connectors` in `connection.yaml`). With it off
# (default in prod), those entries appear as Coming soon and cannot be
# connected or granted. With it on (dev/staging), they become connectable with
# a Beta badge while still respecting org/workspace switches.
BETA_CONNECTORS = "beta_connectors"

# Grok Build, which Cursor became: the `cursor` provider (its id and its
# agents unchanged) is labelled Grok Build, names `grok login` as its sign-in,
# and its machines look for Grok Build's `grok` before Cursor's `agent`,
# install Grok Build's CLI, and take an xAI API key. Off, the provider is
# Cursor's CLI exactly as before. Agent controllers act on it themselves: each
# status answer carries it (CONTROLLER_FEATURE_FLAGS).
GROK_BUILD = "grok_build"

# Custom connectors: people add their own remote MCP servers beside the
# catalog's (`connections/custom.py`). With it off the `/custom-connectors`
# routes are not mounted and the broker resolves no custom slug, so none is
# listed, granted, issued or shown to an agent; the table is kept.
CUSTOM_CONNECTORS = "custom_connectors"

# Skills: the skills Library (people write skills and attach them to their
# agents) and delivering attached skills to those agents. Off, the Library's
# routes are not mounted (`gateway/app.py`), an assignment built while it is
# off leaves attached skills out (`management/service.py`), and `read_skill`
# serves only the skills an agent's template gave it. A controller re-reads
# its assignment only when the revision moves, so flipping the flag reaches an
# agent at its next change: one that synced with skills attached keeps them
# until then, and one that synced while it was off gets them back only then.
# A template's own skills (switch-buddy's) are not behind it, and nothing
# saved is deleted.
SKILLS = "skills"


def skills_enabled(flags: Mapping[str, bool]) -> bool:
    """Whether this deployment turned skills on: every skills gate asks this."""
    return flags.get(SKILLS, False)


# Agent secrets: people keep secrets in Switch Console, sealed to a machine's
# key, and give them to their agents, and agents ask their owner for one
# (`request_secret`). Off, the gateway's `/agent-secrets` routes and the
# agent's `secret-deliveries` route are not mounted, an agent's
# `secret-grants` lists none, the tools refuse, and a chat platform's Answer
# form gives nothing. Nothing saved is deleted.
AGENT_SECRETS = "agent_secrets"


def agent_secrets_enabled(flags: Mapping[str, bool]) -> bool:
    """Whether this deployment turned agent secrets on: every gate asks this."""
    return flags.get(AGENT_SECRETS, False)


# Plug-ins: what a workspace installs on top of Switch from one manifest (a
# store keeping items in rooms, a web app's screens, room kinds and their
# actions, agents, settings). Off, the gateway's `/plugins` and room-item
# routes and the stores' change notices are not mounted (`gateway/app.py`,
# `main.py`), the agent tools for plug-ins and room items are not offered
# (`bridges/agent/app.py`), and a plug-in's screens are no place for sign-in
# to hand back to (`plugins/urls.py`). Nothing saved is deleted, and rooms of
# a plug-in's kind still refuse to be made any other way.
PLUGINS = "plugins"

# A server running its own box cluster for one organization, installed with
# the switch-server chart, which always turns this on. On, the cluster
# dashboard's routes are mounted for that organization's admins
# (`gateway/cluster_dashboard.py`): the whole cluster's counts, version and
# cost, and the box cluster's self-check intake. Off (every other server,
# Switch Cloud included), both answer 404 as routes that don't exist.
# Set only by FEATURE_FLAGS_ENABLED, never at runtime.
PRIVATE_CLUSTER = "private_cluster"


def plugins_enabled(flags: Mapping[str, bool]) -> bool:
    """Whether this deployment turned plug-ins on: every plug-in gate asks this."""
    return flags.get(PLUGINS, False)


# Local app connectors in Switch Console (Blender, Unreal Engine): Settings →
# Local apps, the Local Tool Broker, local/managed MCP tool provisioning, and
# applying `local_apps:` from templates. Core has nothing of its own behind it
# (like SWITCH_CLOUD); Switch Console reads it.
LOCAL_APPS = "local_apps"


# Flags a machine's agent controller acts on itself, what it looks for and
# runs on the machine: every status answer carries each one's value
# (`management/service.py`). A controller treats one it is not sent as off.
CONTROLLER_FEATURE_FLAGS: frozenset[str] = frozenset({GROK_BUILD})

# Flags that need another flag on: the server refuses a configuration with
# the key on and any of its values off, and tools that turn flags off one at a
# time (scripts/e2e_surface.py) turn the dependants off with it.
FLAG_REQUIRES: dict[str, frozenset[str]] = {
    CUSTOM_CONNECTORS: frozenset({SERVICE_CONNECTIONS})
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
    {
        AGENT_MANAGEMENT,
        AGENT_CHATS,
        GROUP_CHATS,
        SERVICE_CONNECTIONS,
        FOLLOW_THE_CONVERSATION,
        DECISION_ROUTING,
        SWITCH_BUDDY,
        BUDDY_SLACK_HANDOFF,
        ORGANIZATION_CONNECTOR_APPS,
        GATEWAY_CHATS,
    }
)

# Flags that are on exactly when another flag is: each key is reported as its
# value, whatever FEATURE_FLAGS_ENABLED says about the key itself. The key is
# still accepted there, so a deployment that names one keeps starting.
FOLLOWING_FEATURE_FLAGS: dict[str, str] = {GATEWAY_ONBOARDING: HOSTED_AGENTS}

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
        ORGANIZATION_CONNECTOR_APPS,
        GATEWAY_CHATS,
        GATEWAY_ONBOARDING,
        ADDITIONAL_MESSAGING_PLATFORMS,
        ZULIP_MESSAGING,
        ADDITIONAL_AGENT_PROVIDERS,
        BETA_CONNECTORS,
        GROK_BUILD,
        CUSTOM_CONNECTORS,
        SKILLS,
        AGENT_SECRETS,
        PLUGINS,
        PRIVATE_CLUSTER,
        LOCAL_APPS,
    }
)
