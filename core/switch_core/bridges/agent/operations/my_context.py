"""`get_my_context`: where an agent is, and for whom, in one read.

An assistant like switch-buddy has to know who it is talking to, what kind of
server it runs on, and how that person's workspace is set up before it can
say anything useful about setting something up: whether Slack is installed
with the official app or would need an app of the person's own, whether their
chat account is linked, which services they connected and which agents use
them. Each of those lives in a different table; this answers them together,
from the server's own data at the moment of asking.

It shows what the agent's owner may see and nothing more: the workspace's
messaging apps, which every member sees, and otherwise the owner's own
connections, agents and machines. Machines, and how Switch runs the owner's
agents on them, are the agent-management surface, so only an agent its owner
lets manage agents (`can_manage_agents`) is shown them.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core import messaging_platforms
from switch_core.addressing import policy_kind
from switch_core.bridges.agent.operations.agent_management import management_port
from switch_core.bridges.agent.operations.context import get_agent_id, get_protocol
from switch_core.bridges.agent.operations.registry import operation
from switch_core.bridges.agent.registration_bootstrap import (
    acting_owner_id,
    is_bootstrap_owner,
)
from switch_core.connections.adapters.github_placement import (
    grant_state,
    missing_repositories,
)
from switch_core.db.models import (
    Agent,
    MessagingInstall,
    ServiceConnection,
    ServiceGrant,
    Tenant,
    TenantMember,
    User,
    require_tenant_id,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.version import switch_core_version

_CONNECTIONS = ServiceConnectionStore()
# The most workspace members `get_my_context` names.
_PEOPLE_LISTED = 200


@operation
async def get_my_context() -> dict[str, Any]:
    """Who you are talking for, and how their Switch is set up, in one read.

    Call it at the start of a conversation in which you help someone set
    something up or explain their setup, and again when what you need may have
    changed. It reads the server as it is now. Shows only what your owner may
    see: the workspace's messaging apps, and otherwise your owner's own
    connections, agents and machines.

    Returns:
        {you, person, workspace, server, messaging_apps, services, agents},
        and `machines` when you may manage agents (`you.can_manage_agents`).

        `you`: {name, can_manage_agents, grants}, the agent making the call.
        `grants` are the services your owner granted you, each {service,
        access, account, state, repositories, missing_repositories,
        withheld_permissions}:
        `access` "read" or "write", `account` the owner's account at the
        service the grant was made as (a GitHub login), or null where that
        account is no longer connected, `state` "ok", "partial" (some of
        the GitHub repositories granted are not reached now: a token
        reaches the rest), "no_access" (none are), "not_connected" (your
        owner disconnected the service), "account_changed" (your owner
        connected another account since, and must grant it to you again) or
        "reconnect_needed" (your owner must connect the service again), as
        Switch last saw it: asking for a token checks again.
        `repositories` are the GitHub repositories a token reaches,
        "owner/name", or null where the grant names none (a pasted token, or
        a grant made before names were kept: then
        `gh api installation/repositories` lists them).
        `missing_repositories` are those granted and not reached now, each
        {name, reason}: "not_in_installation" (the GitHub App isn't given
        that repository on GitHub), "app_not_installed" (the App isn't
        installed on its account), "sso_hidden" (your owner must authorize
        the organization's single sign-on and connect GitHub again),
        "suspended" (the App's installation there is suspended),
        "other_account" (one grant reaches one account's repositories),
        "not_writable" (your owner can't push to it) or "unreachable"
        (GitHub no longer shows it). Your owner fixes these on GitHub's page
        in Switch.
        `withheld_permissions` are what your last token was made without,
        each {permission, level, given, missing_from, account, url}: a
        GitHub permission such as "issues" the grant's level asks for at
        `level`, given only at `given` (null for not at all). Where
        `missing_from` is "app", the Switch GitHub App itself does not ask
        for it: the App's owner, `account`, adds it in the App's settings at
        `url` (null where GitHub gives no page), usually whoever set Switch
        up, and then installations accept it. Where it is "installation",
        the App asks for it but its installation on `account` has not
        accepted it: an owner of that account accepts it on GitHub at `url`
        (the installation's settings page). Tokens have it within about ten
        minutes of that, and every token within the hour. `missing_from`,
        `account` and `url` are null where Switch could not read what the App
        asks for.
        `person`: your owner, {name, email, workspace_role, workspace_admin,
        runs_server}. `workspace_role` is "admin" or "member".
        `workspace_admin` is whether they may set up messaging apps and invite
        people: an admin of the workspace, or the server's own
        administrator, which `runs_server` marks.
        `workspace`: {id, name, members, people}. `people` is who is in
        the workspace, each {name, email, role}: what to name someone by when
        adding them to a room on no messaging app, or letting them talk to an
        agent. At most 200 are listed; `members` is how many there are.
        `server`: {kind, version, features, dashboard_url, connectors_url}.
        `kind` is "switch_cloud", "managed_by_console" (Switch Console runs it,
        on this computer or a host it set up) or "self_hosted". `features` lists
        the feature flags this server turned on. `dashboard_url` is the web
        dashboard origin when this server has one (else null), and
        `connectors_url` is its workspace-scoped Connectors page; in a
        message, link `switchdash://open/connections` instead, which opens
        Connectors wherever it is read.

        `messaging_apps`: {connected, how_to_add}.
        `connected` lists the workspace's messaging apps, each {id, platform,
        name, status, is_default, installed_with, your_account_linked,
        your_account_link, your_usernames}. `id` is the `bridge_id` that `create_room` takes.
        `installed_with` is "official_app" (the Switch app, added with one
        click) or "own_app" (an app someone created and pasted tokens from).
        `your_account_linked` is whether your owner's account on that platform
        is linked to their Switch user; until it is, agents that answer only
        their owner do not recognise them there.
        `your_account_link` says more: "verified" (linked and confirmed from
        the chat account), "unverified" (linked before links needed
        confirming; it works, and Console asks them to confirm it), "pending"
        (waiting for them to post, from that account, the code Console
        shows them, so it does not count yet: they started linking, or an
        admin required them to confirm an older link) or "none".
        `your_usernames` are your owner's usernames on that app, empty until
        their account is linked. People are named by these, never by their
        Switch name, in `create_room`'s and `add_users_to_room`'s `user_names`
        on a room on that app.
        `how_to_add` lists every platform this server can connect, each
        {platform, name, path, who}. `path` is "official_app" when this server
        offers the Switch app for it (Add to Slack, or adding the bot to a
        chat) and "own_app" when someone has to create an app on the
        platform and paste its tokens. `who` is "admins" or "anyone".

        `services`: what agents can be given access to (GitHub and the like),
        each {slug, name, link, url, available, unavailable_reason,
        unavailable_code, workspace_enabled, connection, access_levels,
        on_or_off_gives, agents_using}. `link`
        is the link to write in a message for that connector's page
        (`switchdash://open/connector/<slug>`): Switch Console opens it in
        the app, the web chat on its own Connectors page, and a messaging app
        gets a link that opens it. `url` is the same page on the web dashboard
        (`/connectors/<slug>`) when this server has one, else null: for a
        browser, not a chat. `available` is whether
        your owner can use it here: this server has it set up and the
        workspace has it on. `unavailable_code` says why this server can't,
        one of "switched_off" (its operator turned it off), "needs_https" (it
        can't work on this server), "app_not_set_up" (its operator can set it
        up under Settings → Connector apps in Switch Console),
        "organization_app_unusable" (the app your organization saved for it
        can't be used), "not_set_up", "not_fully_set_up" or
        "key_never_expires" (it connects with a key that never expires,
        which Switch does not hand to agents).
        Connectors are on by default in a workspace: `workspace_enabled` is
        false where a workspace admin or the organization switched it off,
        which a workspace admin changes under Settings → Connectors in Switch
        Console; until then nobody in it can connect it or give it to agents.
        `connection` is your owner's: "not_connected", "active",
        "needs_reauthorization" (including one made through an app this server
        no longer uses) or "error"; only an "active" one can be given to an
        agent. `access_levels` is what `set_agent_service`'s `access` may be
        for this service on your owner's connection: ["read", "write"],
        ["read"] where writing would be refused, or [] where a grant is on or
        off and takes no `access` at all (most services, and any connected
        with a pasted token or keys). Never offer a level that is not listed.
        For an on-or-off service, `on_or_off_gives` is what a grant reaches:
        "read" or "write" as your owner allowed when connecting, "credential"
        for whatever their pasted token or keys allow, null until they
        connect; to narrow it they reconnect the service with less.
        `agents_using` names your owner's agents granted it. Empty
        when this server has service connections off.

        `agents`: your owner's agents, each {id, name, display_name,
        who_can_talk, can_manage_agents, services}, and `managed` when you may
        manage agents. `who_can_talk` is "owner_only",
        "owner_and_owner_agents", "anyone" or "custom".
        `managed` is null for an agent Switch does not run on a machine, else
        {machine, desired_state, auto_mode, auto_approve, process}.
        `auto_mode` is whether the provider's automatic review decides which
        actions need approval; `auto_approve` is bypass, running every tool
        without asking anyone whatever `auto_mode` says.

        `machines`: your owner's machines as `list_machines` reports them, or
        null when this server does not run agent management. Left out, like
        each agent's `managed`, unless you may manage agents.
    """
    protocol = get_protocol()
    tenant_id = require_tenant_id()
    async with tenant_session(protocol.session_factory, tenant_id) as session:
        caller = await protocol.agent_store.get(session, get_agent_id())
        if caller is None:
            raise ValueError(f"Unknown agent: {get_agent_id()}")
        owner_id = await acting_owner_id(session, caller)
        if owner_id is None:
            raise PermissionError(
                f"Agent {caller.name} has no owner, so there is nobody whose "
                "context it could describe."
            )
        owner = await session.get(User, owner_id)
        if owner is None:
            raise PermissionError(f"Agent {caller.name}'s owner no longer exists.")
        tenant = await session.get(Tenant, tenant_id)
        role = await protocol.user_store.effective_tenant_role(
            session, tenant_id, owner.id
        )
        members = await session.scalar(
            select(func.count())
            .select_from(TenantMember)
            .where(TenantMember.tenant_id == tenant_id)
        )
        people = [
            {"name": person.name, "email": person.email, "role": membership.role}
            for person, membership in (
                await session.execute(
                    select(User, TenantMember)
                    .join(TenantMember, TenantMember.user_id == User.id)
                    .where(TenantMember.tenant_id == tenant_id)
                    .order_by(User.name, User.id)
                    .limit(_PEOPLE_LISTED + 1)
                )
            ).all()
            if not is_bootstrap_owner(person)
        ][:_PEOPLE_LISTED]
        agents = await protocol.agent_store.get_by_owner(session, owner.id)
        usernames_by_bridge: dict[str, list[str]] = {}
        link_by_bridge: dict[str, str] = {}
        for identity, claim in await protocol.external_user_store.claims_of_user(
            session, owner.id
        ):
            usernames_by_bridge.setdefault(identity.bridge_id, []).append(
                identity.external_username
            )
            if claim.verified_at is not None:
                link_by_bridge[identity.bridge_id] = "verified"
            else:
                link_by_bridge.setdefault(identity.bridge_id, "unverified")
        for (
            identity,
            _request,
        ) in await protocol.external_user_store.link_requests_of_user(
            session, owner.id
        ):
            link_by_bridge.setdefault(identity.bridge_id, "pending")
        installed_bridges = set(
            await session.scalars(
                select(MessagingInstall.bridge_id).where(
                    MessagingInstall.status == "active",
                    MessagingInstall.bridge_id.is_not(None),
                )
            )
        )
        connections = {
            connection.service: connection
            for connection in await _CONNECTIONS.list_connections(session, owner.id)
        }
        own_grants = []
        for grant in await _CONNECTIONS.list_grants(session, caller.id):
            connection = connections.get(grant.service)
            state = _grant_state(
                grant,
                connection,
                await _connection_status(
                    session, protocol.service_broker, grant.service, connection
                ),
            )
            own_grants.append(
                {
                    "service": grant.service,
                    "access": grant.access,
                    "account": None
                    if connection is None
                    or state == "account_changed"
                    or not connection.external_identity
                    else connection.external_identity,
                    "state": state,
                    "repositories": grant.resources.get("repository_names"),
                    "missing_repositories": [
                        {
                            "name": repo.get("name"),
                            "reason": repo.get("reason"),
                        }
                        for repo in missing_repositories(dict(grant.chosen_resources))
                    ],
                    "withheld_permissions": list(grant.withheld_permissions),
                }
            )
        grants = {
            agent.id: [
                grant.service
                for grant in await _CONNECTIONS.list_grants(session, agent.id)
            ]
            for agent in agents
        }
        switched_off = (
            set()
            if protocol.service_broker is None
            else await protocol.service_broker.workspace_disabled(session)
        )
        bridges = await protocol.bridge_store.get_listed(session)
        dashboard_base = getattr(protocol.config, "dashboard_base_url", None)
        services = await _services(
            session,
            protocol,
            owner.id,
            connections,
            agents,
            grants,
            switched_off,
            dashboard_base=dashboard_base,
            tenant_id=tenant_id,
        )

    admin = role == "admin" or owner.role == "admin"
    agent_entries: list[dict[str, Any]] = [
        {
            "id": agent.id,
            "name": agent.name,
            "display_name": agent.display_name,
            "who_can_talk": policy_kind(agent.addressing_policy),
            "can_manage_agents": agent.can_manage_agents,
            "services": grants[agent.id],
        }
        for agent in agents
    ]
    context: dict[str, Any] = {
        "you": {
            "name": caller.name,
            "can_manage_agents": caller.can_manage_agents,
            "grants": own_grants,
        },
        "person": {
            "name": owner.name,
            "email": owner.email,
            "workspace_role": role,
            "workspace_admin": admin,
            "runs_server": owner.role == "admin",
        },
        "workspace": {
            "id": tenant_id,
            "name": tenant.name if tenant is not None else None,
            "members": members,
            "people": people,
        },
        "server": {
            "kind": protocol.config.deployment_kind,
            "version": switch_core_version(),
            "features": sorted(
                key for key, enabled in protocol.config.feature_flags.items() if enabled
            ),
            "dashboard_url": dashboard_base,
            "connectors_url": _dashboard_url(dashboard_base, tenant_id, "/connectors"),
        },
        "messaging_apps": {
            "connected": [
                {
                    "id": bridge.id,
                    "platform": bridge.type,
                    "name": bridge.display_name,
                    "status": bridge.status,
                    "is_default": bridge.is_default,
                    "installed_with": (
                        "official_app" if bridge.id in installed_bridges else "own_app"
                    ),
                    "your_account_linked": bridge.id in usernames_by_bridge,
                    "your_account_link": link_by_bridge.get(bridge.id, "none"),
                    "your_usernames": sorted(usernames_by_bridge.get(bridge.id, [])),
                }
                for bridge in bridges
            ],
            "how_to_add": _how_to_add(protocol),
        },
        "services": services,
        "agents": agent_entries,
    }
    if not caller.can_manage_agents:
        return context

    port = management_port()
    managed = (
        {
            entry["agent_id"]: entry
            for entry in await port.list_managed_agents(tenant_id, owner.id)
        }
        if port is not None
        else {}
    )
    for entry in agent_entries:
        run = managed.get(entry["id"])
        entry["managed"] = (
            {
                "machine": run.get("machine"),
                "desired_state": run.get("desired_state"),
                "auto_mode": run.get("auto_mode"),
                "auto_approve": run.get("auto_approve"),
                "process": (run.get("actual") or {}).get("process"),
            }
            if run is not None
            else None
        )
    context["machines"] = (
        await port.list_machines(tenant_id, owner.id) if port is not None else None
    )
    return context


async def _connection_status(
    session: AsyncSession,
    broker: Any,
    service: str,
    connection: ServiceConnection | None,
) -> str:
    """The owner's connection to `service` as the Connectors page shows it."""
    if connection is None:
        return "not_connected"
    if broker is None:
        return connection.status
    status: str = broker.connection_status(
        await broker.standing(session, service), connection
    )
    return status


def _grant_state(
    grant: ServiceGrant, connection: ServiceConnection | None, status: str
) -> str:
    """What stands in the way of a grant, as far as Switch's own records
    say, without asking the service."""
    if connection is None:
        return "not_connected"
    if grant.account_id != connection.account_id:
        return "account_changed"
    if status != "active":
        return "reconnect_needed"
    return grant_state(dict(grant.chosen_resources))


def _how_to_add(protocol: Any) -> list[dict[str, Any]]:
    service = protocol.install_service
    official = set(service.platforms()) if service is not None else set()
    entries = []
    for platform in sorted(protocol.collab_lifecycle.get_registered_types()):
        claimed = platform in official and service.installer(platform).installs_by_claim
        entries.append(
            {
                "platform": platform,
                "name": messaging_platforms.display_name(platform),
                "path": "official_app" if platform in official else "own_app",
                # Turning a platform on is an admin's; once on, anyone adds a
                # chat by adding the bot to it.
                "who": "anyone" if claimed else "admins",
            }
        )
    return entries


def _dashboard_url(base_url: str | None, tenant_id: str, path: str) -> str | None:
    if not base_url:
        return None
    return f"{base_url.rstrip('/')}{path}?{urlencode({'workspace': tenant_id})}"


async def _services(
    session: AsyncSession,
    protocol: Any,
    owner_id: str,
    connections: dict[str, ServiceConnection],
    agents: list[Agent],
    grants: dict[str, list[str]],
    switched_off: set[str],
    *,
    dashboard_base: str | None = None,
    tenant_id: str = "",
) -> list[dict[str, Any]]:
    broker = protocol.service_broker
    if broker is None:
        return []
    names = {agent.id: agent.display_name or agent.name for agent in agents}
    custom = broker.custom_connectors
    # The owner's own connectors and the workspace's, beside the catalog's.
    listed = [
        *broker.catalog.values(),
        *(
            []
            if custom is None
            else [entry.connection for entry in custom.visible_to(owner_id)]
        ),
    ]
    entries = []
    for entry in listed:
        definition = entry.definition
        if not broker.is_enabled(definition.slug):
            continue
        connection = connections.get(definition.slug)
        # Replaced by other entries (`replaced_by`): listed only for someone
        # still connected to it, and never as one to connect.
        replaced = bool(definition.replaced_by)
        if replaced and connection is None:
            continue
        standing = await broker.standing(session, definition.slug)
        unavailable = standing.unavailable
        workspace_enabled = definition.slug not in switched_off
        choices = broker.grant_choices(standing, definition.slug, connection)
        entries.append(
            {
                "slug": definition.slug,
                "name": definition.name,
                "url": _dashboard_url(
                    dashboard_base, tenant_id, f"/connectors/{definition.slug}"
                ),
                "link": f"switchdash://open/connector/{definition.slug}",
                "available": unavailable is None
                and standing.connectable
                and workspace_enabled
                and not replaced,
                "replaced_by": list(definition.replaced_by),
                "unavailable_reason": None
                if unavailable is None
                else unavailable.reason,
                "unavailable_code": None if unavailable is None else unavailable.code,
                "workspace_enabled": workspace_enabled,
                "connection": broker.connection_status(standing, connection),
                "access_levels": list(choices.levels),
                "on_or_off_gives": choices.gives,
                "agents_using": sorted(
                    names[agent_id]
                    for agent_id, services in grants.items()
                    if definition.slug in services
                ),
            }
        )
    return entries
