"""A person's service connections, and the grants on their agents.

Connections are listed and disconnected by the person who holds them; grants
are listed, set and removed by the agent's owner, on their own connection.
Someone else's agent answers 404, as a missing one does. A workspace's admins
also see everyone connected to a service and every agent granted it, and may
end someone else's connection; nobody, admins included, grants on a
connection that is not their own. The credential broker
(`connections/broker.py`) makes every change and runs the checks; this module
turns its refusals into the gateway's `{"detail": ...}`.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.addressing import parse_policy
from switch_core.config import SwitchConfig
from switch_core.connections.adapters import ServiceAdapter
from switch_core.connections.adapters.github import GitHubAdapter
from switch_core.connections.adapters.github_placement import grant_state
from switch_core.connections.adapters.oauth import OAuthAdapter
from switch_core.connections.broker import (
    KEY_CONSENT,
    CheckedKey,
    ServiceBroker,
    ServiceError,
    effective_tools,
    get_service_broker,
)
from switch_core.connections.custom import CustomEntry, icon_data_url
from switch_core.connections.flows import (
    ServiceFlows,
    connect_levels,
    get_service_flows,
)
from switch_core.connections.loader import (
    AccessLevel,
    ApiKeyField,
    ConnectionDefinition,
    ConnectionMethod,
    PasteMethod,
    PasteMethodName,
    app_name,
    app_owner,
)
from switch_core.connections.oauth_clients import (
    cimd_document,
    core_callback,
    is_https_url,
)
from switch_core.connections.taxonomy import (
    resolve_categories,
    serialize_categories,
)
from switch_core.db.models import (
    Agent,
    ServiceConnection,
    ServiceGrant,
    Tenant,
    User,
    require_tenant_id,
)
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.db.stores.workspace_service_store import ServiceSwitch
from switch_core.gateway.auth import (
    get_current_user,
    get_tenant_is_admin,
    require_tenant_admin,
)
from switch_core.gateway.dependencies import (
    current_telemetry,
    get_config,
    get_session,
)
from switch_core.gateway.known_agents import known_agent_for
from switch_core.telemetry import emit_safely
from switch_core.telemetry.ages import age_days
from switch_core.telemetry.people import report_service_connected, service_of

router = APIRouter()
STORE = ServiceConnectionStore()


def service_refusal(error: ServiceError) -> JSONResponse:
    """A refusal as the gateway answers one: `detail` the message, as every
    client already reads it, with the reason `code` and whether a retry can
    succeed beside it."""
    return JSONResponse(
        status_code=error.status_code,
        content={
            "detail": error.message,
            "code": error.code,
            "retryable": error.retryable,
        },
    )


async def _owned_agent(session: AsyncSession, agent_id: str, user: User) -> Agent:
    agent = await session.scalar(
        select(Agent).where(
            Agent.tenant_id == require_tenant_id(), Agent.id == agent_id
        )
    )
    if agent is None or agent.owner_id != user.id:
        raise HTTPException(status_code=404, detail="Agent not found.")
    return agent


async def _grant_view(
    session: AsyncSession, broker: ServiceBroker, agent: Agent, grant: ServiceGrant
) -> dict:
    entry = broker.catalog_entry(grant.service)
    access: AccessLevel = "write" if grant.access == "write" else "read"
    connection = await STORE.get_connection(session, grant.owner_id, grant.service)
    return {
        # Made for another account than the one connected now, so it gives
        # no access (`grant_account_changed`) until it is made again.
        "account_changed": (
            connection is None or grant.account_id != connection.account_id
        ),
        "service": grant.service,
        "name": grant.service if entry is None else entry.definition.name,
        "access": grant.access,
        "tool_mode": grant.tool_mode,
        "tools": list(grant.tools),
        "destructive_mode": "allow" if grant.destructive_mode == "allow" else "off",
        "allowed_destructive_tools": list(grant.allowed_destructive_tools),
        "effective_tools": (
            []
            if entry is None
            else effective_tools(entry, access, grant.tool_mode, list(grant.tools))
        ),
        "resources": dict(grant.resources),
        "reach": _reach_view(grant),
        "summary": await broker.summary(
            session, agent.display_name or agent.name, grant, connection
        ),
    }


def _reach_view(grant: ServiceGrant) -> dict[str, Any] | None:
    """For a grant that keeps what its owner chose (GitHub's), how much of
    it is reached now: `state` ok, partial or no_access, each repository
    chosen with its state, and for one missing why and where to fix it, and
    when that was last checked. None for one that keeps nothing."""
    chosen = dict(grant.chosen_resources)
    repositories = chosen.get("repositories")
    if not isinstance(repositories, list) or not repositories:
        return None
    return {
        "state": grant_state(chosen),
        "repositories": [
            {
                "id": repo.get("id"),
                "name": repo.get("name"),
                "state": repo.get("state"),
                "reason": repo.get("reason"),
                "fix_url": repo.get("fix_url"),
            }
            for repo in repositories
            if isinstance(repo, dict)
        ],
        "checked_at": None
        if grant.reach_checked_at is None
        else grant.reach_checked_at.isoformat(),
    }


@router.get("/service-connections")
async def list_service_connections(
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    flows: Annotated[ServiceFlows, Depends(get_service_flows)],
) -> dict[str, Any]:
    """Every catalog service, and every custom connector the person may
    see, with the person's connection to each."""
    connections = {
        connection.service: connection
        for connection in await STORE.list_connections(session, user.id)
    }
    switches = await broker.workspace_switches(session)
    entries = []
    for entry in broker.catalog.values():
        definition = entry.definition
        entries.append(
            {
                **await _listed(
                    session,
                    broker,
                    flows,
                    definition,
                    connections.get(definition.slug),
                    None if switches is None else switches[definition.slug],
                ),
                "custom": None,
            }
        )
    custom = broker.custom_connectors
    if custom is not None:
        entries.extend(
            await custom_items(
                session,
                broker,
                flows,
                custom.visible_to(user.id),
                user=user,
                is_admin=is_admin,
                connections=connections,
            )
        )
    return {
        "categories": serialize_categories(),
        "connections": entries,
    }


async def custom_items(
    session: AsyncSession,
    broker: ServiceBroker,
    flows: ServiceFlows,
    custom: list[CustomEntry],
    *,
    user: User,
    is_admin: bool,
    connections: dict[str, ServiceConnection],
) -> list[dict[str, Any]]:
    """Custom connectors as the services list shows them: as a catalog
    entry is, and what is the connector's own under `custom`."""
    if not custom:
        return []
    workspace = await session.scalar(
        select(Tenant.name).where(Tenant.id == require_tenant_id())
    )
    adders = {
        row.id: row.name
        for row in await session.execute(
            select(User.id, User.name).where(
                User.id.in_({entry.owner_id for entry in custom})
            )
        )
    }
    items = []
    for entry in custom:
        item = await _listed(
            session,
            broker,
            flows,
            entry.connection.definition,
            connections.get(entry.slug),
            ServiceSwitch(True, "workspace"),
        )
        item.update(
            {
                "category": entry.category,
                "categories": resolve_categories(entry.category),
                "keywords": [],
                "description": entry.description,
                "publisher": workspace,
                # Only the links that were given: clients read a missing one as unset.
                "links": entry.links,
                "auth_type": entry.auth_type,
                "decided_by": None,
                "custom": {
                    "audience": entry.audience,
                    "added_by": {
                        "id": entry.owner_id,
                        "name": adders.get(entry.owner_id, ""),
                    },
                    "added_at": entry.created_at.isoformat(),
                    "url": entry.url,
                    "header_name": entry.header_name,
                    "header_prefix": entry.header_prefix,
                    "icon_data_url": icon_data_url(entry.icon, entry.icon_mime),
                    "can_edit": is_admin or entry.owner_id == user.id,
                    "can_change_audience": is_admin,
                },
            }
        )
        items.append(item)
    return items


async def _listed(
    session: AsyncSession,
    broker: ServiceBroker,
    flows: ServiceFlows,
    definition: ConnectionDefinition,
    connection: ServiceConnection | None,
    switch: ServiceSwitch | None,
) -> dict[str, Any]:
    """One service as the services list shows it, with the person's
    connection to it and its switch in the workspace (None on a server
    without the switch)."""
    standing = await broker.standing(session, definition.slug)
    unavailable = standing.unavailable
    reconnect = (
        None if connection is None else broker.reconnect_reason(standing, connection)
    )
    web_sign_in = (
        standing.connectable
        and standing.sign_in_unavailable is None
        and flows.web_ready(definition)
    )
    return {
        "slug": definition.slug,
        "name": definition.name,
        "category": definition.category,
        "categories": resolve_categories(
            definition.category, definition.secondary_categories
        ),
        "keywords": list(definition.keywords),
        "description": definition.description,
        "publisher": definition.publisher,
        "links": None if definition.links is None else definition.links.model_dump(),
        # The vendor's MCP servers its agents' sessions call, if any.
        "mcp_urls": []
        if definition.mcp is None
        else [server.url for server in definition.mcp.servers],
        "enabled": broker.is_enabled(definition.slug),
        "beta": broker.is_beta(definition.slug),
        "auth_type": definition.auth.type,
        "connectable": standing.connectable,
        "configured": unavailable is None,
        "unavailable_reason": None if unavailable is None else unavailable.reason,
        # Why, for a client to say what each person can do about it:
        # `UnavailableCode` in `connections/broker.py`.
        "unavailable_code": None if unavailable is None else unavailable.code,
        # Why a person cannot sign in to it here though pasting a
        # credential connects it (GitHub with no App set up), or null.
        "sign_in_unavailable_reason": None
        if standing.sign_in_unavailable is None
        else standing.sign_in_unavailable.reason,
        # Whether it waits on the server's operator setting up its app
        # under Connectors, so a client can offer them that.
        "server_setup_needed": standing.server_setup_needed,
        # Whose app it signs in through here: "organization" where the
        # workspace's organization saved its own, else "server".
        "app_source": standing.source,
        # Whose registered app a sign-in goes through, for an entry
        # whose app the server's operator or an organization
        # registers at the vendor: "organization" or "server"; null
        # for any other (GitHub says its App in `github_app_slug`).
        # Null too while it cannot be signed in to here (no app set
        # up, say), since no app would be gone through.
        "sign_in_app": standing.source
        if definition.auth.oauth is not None
        and definition.auth.oauth.registration == "static"
        and unavailable is None
        and standing.sign_in_unavailable is None
        else None,
        # Whether that app is the server's and still awaits the
        # vendor's review (`SERVICE_APPS_IN_REVIEW`), so the vendor's
        # consent page will warn that it is unverified.
        "app_in_review": standing.source == "server"
        and unavailable is None
        and standing.sign_in_unavailable is None
        and flows.app_in_review(app_owner(definition)),
        # The GitHub App it signs in through, as its URL names it
        # (github.com/apps/<slug>), so a person can tell which; null
        # for any other service, or with no App.
        "github_app_slug": standing.adapter.app_slug
        if isinstance(standing.adapter, GitHubAdapter)
        else None,
        # Why it can be granted for reading only here, for a form to
        # say beside the write choice it disables; null where writing
        # can be granted too.
        "read_only_reason": broker.read_only(standing, definition.slug),
        # Whether a workspace admin left it on for this workspace.
        "workspace_enabled": switch is None or switch.enabled,
        # Whether the workspace's organization locked it on or off,
        # out of the workspace admin's reach.
        "organization_locked": switch is not None and switch.locked,
        # Which setting `workspace_enabled` comes from, as the
        # workspace's own switches name it (`Decider`); null on a
        # server without the workspace switch.
        "decided_by": None if switch is None else switch.decided_by,
        # A grant hands the agent the owner's own token: it is on or
        # off, at the connection's level, and lasts the token's life.
        # So does one on a credential the person pasted for a service
        # that otherwise mints its tokens (a GitHub token).
        "pass_through": (
            definition.token is not None and definition.token.kind == "pass_through"
        )
        or (connection is not None and connection.method != "oauth"),
        # A pass-through grant that still names Read or Write: the
        # entry sorts its MCP tools by level, and the session host
        # offers a grant only its level's.
        "grant_levels": (
            definition.tools_by_level
            and definition.mcp is not None
            and (connection is None or connection.method == "oauth")
        ),
        # The levels follow the vendor's own labels on its tools
        # (MCP annotations), not lists in Switch, for people to be told.
        "levels_from_vendor": definition.uses_vendor_tool_labels,
        "token_lifetime": (
            None if definition.token is None else definition.token.max_lifetime
        ),
        # What limits agent access beyond that lifetime, for people
        # to read; null for most services.
        "agent_access_note": (
            None if definition.token is None else definition.token.note
        ),
        # Whether a sign-in can start and finish in the browser, from
        # the gateway: false where it can't be connected here at all,
        # where it returns only to Switch Console's listener, and for
        # a key.
        "web_sign_in": web_sign_in,
        # The levels a person may connect at, lowest first, for a
        # client to offer before signing in; the sign-in asks for the
        # highest where none is named.
        "connect_levels": connect_levels(definition),
        # The entries that replace this one: it is not connected
        # anew, and its connections keep working until moved.
        "replaced_by": list(definition.replaced_by),
        # The connector app it signs in through, as Connector apps
        # lists it: its own, or the entry's whose app it shares.
        "app": {
            "slug": app_owner(definition),
            "name": app_name(broker.catalog, definition)
            if app_owner(definition) in broker.catalog
            else definition.name,
        },
        # What the levels offered leave out, in one line for people
        # to read (an access profile's limit); null for most services.
        "access_limit": (
            None if definition.access is None else definition.access.limit
        ),
        # What the vendor's admin must allow before a web sign-in can
        # come back here, with this server's callback to allow; null
        # where the vendor needs nothing, or the web can't sign in.
        "web_allow_list": web_allow_list(definition, flows) if web_sign_in else None,
        # Whether the dashboard can also sign in with a manual step:
        # back to the loopback address, which the person pastes
        # back, with no admin approval at the vendor.
        "manual_sign_in": standing.connectable
        and standing.sign_in_unavailable is None
        and flows.offers_manual(definition),
        # The ports Switch Console's listener may take a sign-in back
        # on, for a vendor that matches them; null for any port.
        "loopback_ports": (
            None
            if definition.auth.oauth is None
            else definition.auth.oauth.loopback_ports
        ),
        # What a person pastes to connect a service connected with a
        # key, and where they make one; null for any other.
        "key": _key_form(definition),
        # What a person picks before signing in, for an OAuth entry
        # that asks (a vendor's site), each from its fixed list; null
        # for any other.
        "sign_in_choices": _sign_in_choices(definition, standing.adapter),
        # What a person may paste in place of signing in (a token,
        # or keys), each with its fields; picked choices (a site) are
        # the sign-in's. Empty for a service that takes none here.
        "paste": [
            _paste_form(method) for method in broker.paste_methods(definition.slug)
        ],
        "status": broker.connection_status(standing, connection),
        # Why the connection must be reconnected, as a code and a
        # sentence, where its status says it must: `token_refused`
        # asks for a new pasted credential. Null otherwise.
        "reconnect_code": None if reconnect is None else reconnect[0],
        "reconnect_reason": None if reconnect is None else reconnect[1],
        "consent": None if connection is None else connection.consent,
        "external_identity": (
            None
            if connection is None or not connection.external_identity
            else connection.external_identity
        ),
        # Whether the caller may disconnect it: their own connection,
        # the only one listed here, while they have one.
        "can_revoke": connection is not None,
        # How the person connected (`oauth`, `token` or `keys`), and
        # what they picked from the entry's lists to (a site); null
        # when not connected.
        "method": None if connection is None else connection.method,
        "choices": None if connection is None else dict(connection.choices),
        # What a connection made with a credential pasted in place of
        # a sign-in reaches, said in place of its level; null for any
        # other, a key connection included.
        "access_note": (
            None
            if connection is None
            or connection.method == "oauth"
            or definition.adapter == "api_key"
            else _pasted_reach(connection.method)
        ),
    }


def _pasted_reach(method: str) -> str:
    return (
        "Reaches what your token allows."
        if method == "token"
        else "Reaches what your keys allow."
    )


def _paste_form(method: PasteMethod) -> dict[str, Any]:
    return {
        "method": method.name,
        "label": method.label,
        "fields": [_field(field) for field in method.fields],
        "help_url": method.help_url,
        "create_url": method.create_url,
        "manage_url": method.manage_url,
        "tip": method.tip,
        # `vendor`: it ends on the date it was made to end; `never`: only
        # the vendor can revoke it.
        "expires": method.expires,
        "access_note": _pasted_reach(method.name),
    }


@router.get("/service-connections/{service}/agents")
async def list_service_agents(
    service: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
) -> list[dict[str, Any]]:
    """The person's own agents in this workspace, each with its grant on
    `service` if it has one, and whether others can address it."""
    _enabled_entry(broker, service, user)
    agents = list(
        await session.scalars(
            select(Agent)
            .where(Agent.tenant_id == require_tenant_id(), Agent.owner_id == user.id)
            .order_by(Agent.name)
        )
    )
    grants = {
        grant.agent_id: grant
        for grant in await session.scalars(
            select(ServiceGrant).where(
                ServiceGrant.tenant_id == require_tenant_id(),
                ServiceGrant.owner_id == user.id,
                ServiceGrant.service == service,
            )
        )
    }
    connection = await STORE.get_connection(session, user.id, service)
    account = None if connection is None else connection.account_id
    entries = []
    for agent in agents:
        grant = grants.get(agent.id)
        entries.append(
            {
                "agent_id": agent.id,
                "name": agent.display_name or agent.name,
                "granted": grant is not None,
                # Made for another account than the one connected now.
                "account_changed": grant is not None and grant.account_id != account,
                # What it is granted, for a page that shows and changes it.
                "grant": None
                if grant is None
                else await _grant_view(session, broker, agent, grant),
                # Whether Switch Console starts it, and so may grant it a
                # service: one on its own runtime cannot be.
                "grantable": known_agent_for(agent) is not None,
                "addressing_open": await _others_can_address(session, agent, user),
            }
        )
    return entries


@router.get("/service-connections/{service}/tool-levels", response_model=None)
async def get_tool_levels(
    service: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
) -> dict[str, list[str]] | JSONResponse:
    """What each level of the person's connection to `service` offers, where
    the vendor's own tool labels decide: `read`, the tools it marks
    read-only; `write`, the rest; `never`, those no grant is offered."""
    _enabled_entry(broker, service, user)
    try:
        return await broker.tool_levels(session, owner_id=user.id, service=service)
    except ServiceError as error:
        return service_refusal(error)


def _enabled_entry(broker: ServiceBroker, service: str, user: User) -> None:
    if not broker.is_enabled(service):
        raise HTTPException(status_code=404, detail=f"No service named {service!r}.")
    try:
        broker.require_usable(service, user.id)
    except ServiceError as error:
        raise HTTPException(status_code=404, detail=error.message) from None


@router.get("/service-connections/{service}/client-metadata.json")
async def get_client_metadata(
    service: str,
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
    flows: Annotated[ServiceFlows, Depends(get_service_flows)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> JSONResponse:
    """Public OAuth Client ID Metadata Document (MCP CIMD) for `service`.

    Fetched by the vendor's authorization server during OAuth authorization.
    Constructed strictly from server configuration (`GATEWAY_PUBLIC_URL` and
    `ID_SERVER_NAME`), never from request headers, and performs no database
    queries or secret access. Returns 404 for unknown, disabled, non-CIMD, or
    feature-flag-off services, or when `GATEWAY_PUBLIC_URL` is not `https://`.
    """
    definition = broker.cimd_definition(service)
    if definition is None or not is_https_url(flows.public_url):
        raise HTTPException(status_code=404, detail="Not found.")
    assert definition.auth.oauth is not None
    assert flows.public_url is not None
    return JSONResponse(
        content=cimd_document(
            public_url=flows.public_url,
            server_name=config.id_server_name,
            service=service,
            modes=definition.auth.oauth.redirect,
            loopback_ports=definition.auth.oauth.loopback_ports,
        ),
        headers={"Cache-Control": "public, max-age=300"},
    )


@router.get("/service-connections/{service}/workspace")
async def service_in_workspace(
    service: str,
    admin: Annotated[User, Depends(require_tenant_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
) -> dict[str, Any]:
    """Who in this workspace uses `service`, for its admins: everyone
    connected, with how many of their agents are granted it, and every agent
    granted it, whoever owns it."""
    _enabled_entry(broker, service, admin)
    tenant_id = require_tenant_id()
    standing = await broker.standing(session, service)
    granted = {
        owner_id: count
        for owner_id, count in (
            await session.execute(
                select(ServiceGrant.owner_id, func.count(ServiceGrant.id))
                .where(
                    ServiceGrant.tenant_id == tenant_id,
                    ServiceGrant.service == service,
                )
                .group_by(ServiceGrant.owner_id)
            )
        ).tuples()
    }
    people = [
        {
            "user_id": person.id,
            "name": person.name,
            # As its owner sees it: one made through an app since replaced
            # needs reconnecting.
            "status": broker.connection_status(standing, connection),
            "connected_at": connection.created_at.isoformat(),
            "agents": granted.get(person.id, 0),
            # Someone else's: an admin's own is disconnected, not revoked.
            "can_revoke": person.id != admin.id,
        }
        for connection, person in (
            await session.execute(
                select(ServiceConnection, User)
                .join(User, User.id == ServiceConnection.user_id)
                .where(
                    ServiceConnection.tenant_id == tenant_id,
                    ServiceConnection.service == service,
                )
                .order_by(User.name, User.id)
            )
        ).tuples()
    ]
    agents = []
    for grant, agent, owner in (
        await session.execute(
            select(ServiceGrant, Agent, User)
            .join(
                Agent,
                (Agent.tenant_id == ServiceGrant.tenant_id)
                & (Agent.id == ServiceGrant.agent_id),
            )
            .join(User, User.id == ServiceGrant.owner_id)
            .where(ServiceGrant.tenant_id == tenant_id, ServiceGrant.service == service)
            .order_by(Agent.name, Agent.id)
        )
    ).tuples():
        agents.append(
            {
                "agent_id": agent.id,
                "name": agent.display_name or agent.name,
                "owner_id": owner.id,
                "owner_name": owner.name,
                "grant": await _grant_view(session, broker, agent, grant),
                # Whether others than its owner can address it, and so have
                # it act as its owner on this connector.
                "addressing_open": await _others_can_address(session, agent, owner),
            }
        )
    return {"people": people, "agents": agents}


@router.delete("/service-connections/{service}/people/{user_id}", response_model=None)
async def revoke_service_connection(
    service: str,
    user_id: str,
    admin: Annotated[User, Depends(require_tenant_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
) -> dict[str, Any] | JSONResponse:
    """End someone else's connection, for a workspace admin: the grants on it
    go with it, and what was issued is revoked. Their own, an admin
    disconnects as anyone does."""
    if user_id == admin.id:
        raise HTTPException(
            status_code=409,
            detail="That is your own connection: disconnect it instead.",
        )
    try:
        warning = await broker.revoke_connection(session, admin.id, user_id, service)
    except ServiceError as error:
        return service_refusal(error)
    return {"warning": warning}


def _field(field: ApiKeyField) -> dict[str, Any]:
    return {
        "name": field.name,
        "label": field.label,
        "secret": field.secret,
        "help": field.help,
        "choices": field.choices,
    }


def web_allow_list(
    definition: ConnectionDefinition, flows: ServiceFlows
) -> dict[str, str] | None:
    """What the vendor's admin allows before a web sign-in comes back to
    Core's callback, which is named whole for them to copy."""
    oauth = definition.auth.oauth
    if (
        oauth is None
        or oauth.allow_list is None
        or flows.public_url is None
        or flows.on_loopback
    ):
        return None
    return {
        "admin": oauth.allow_list.admin,
        "steps": oauth.allow_list.steps,
        "docs": oauth.allow_list.docs,
        "callback_url": core_callback(flows.public_url, app_owner(definition)),
    }


def _key_form(definition: ConnectionDefinition) -> dict[str, Any] | None:
    sign_in = definition.auth.api_key
    if definition.adapter != "api_key" or sign_in is None:
        return None
    return {
        "fields": [_field(field) for field in sign_in.fields],
        "help_url": sign_in.help_url,
    }


def _sign_in_choices(
    definition: ConnectionDefinition, adapter: ServiceAdapter | None
) -> list[dict[str, Any]] | None:
    """What a person picks before signing in. A choice the app pins (the
    account it was made in) is offered as its one value, `pinned`, and left
    out where no app pins it yet, since nothing can be signed in to then."""
    oauth = definition.auth.oauth
    if definition.adapter != "oauth" or oauth is None or not oauth.choices:
        return None
    pinned = adapter.pinned_choices if isinstance(adapter, OAuthAdapter) else {}
    fields: list[dict[str, Any]] = []
    for field in oauth.choices:
        if field.pattern is None:
            fields.append({**_field(field), "pinned": False})
        elif field.name in pinned:
            fields.append(
                {**_field(field), "choices": [pinned[field.name]], "pinned": True}
            )
    return fields


class KeyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fields: dict[str, str]


@router.put("/service-connections/{service}/key", response_model=None)
async def connect_with_key(
    service: str,
    body: KeyBody,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
) -> dict[str, Any] | JSONResponse:
    """Connect a service with a pasted key, once its vendor accepts the key.

    The key is checked with the vendor before anything is stored, and never
    sent back. Re-pasting replaces it in place, keeping the grants.
    """
    try:
        broker.require_usable(service, user.id)
        await broker.require_workspace_enabled(session, service)
        broker.require_connectable_anew(service)
        await session.commit()
        checked = await broker.check_key(service, body.fields)
    except ServiceError as error:
        return service_refusal(error)
    name = broker.definition(service).name
    linked = await _link_pasted(
        session,
        broker,
        user,
        service,
        checked,
        method="keys",
        taken=f"This {name} key's account",
    )
    if isinstance(linked, JSONResponse):
        return linked
    report_service_connected(current_telemetry(), service, "token")
    return {"warning": linked, "external_identity": checked.label}


class PasteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    method: PasteMethodName
    fields: dict[str, str]
    # What the person picked for the entry's choices (a site); {} for an
    # entry that offers none.
    choices: dict[str, str]


@router.put("/service-connections/{service}/paste", response_model=None)
async def connect_with_paste(
    service: str,
    body: PasteBody,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
) -> dict[str, Any] | JSONResponse:
    """Connect a service that signs in with OAuth by pasting a credential in
    its place (`method`: a token, or keys, as the services list's `paste`
    offers), at the site picked in `choices`.

    The credential is checked at the service's MCP server before anything is
    stored, and never sent back. The connection is named by the account the
    vendor says the credential acts as, or by the credential where it will
    not say. It reaches whatever the credential allows at the vendor, so its
    consent is `write` and a grant on it is on or off. Pasting again, or
    signing in, replaces it in place. The grants keep working where the
    vendor names the same account. Where the connection is named by the
    credential, a new credential is another account, so each agent must be
    granted again (`grant_account_changed`).
    """
    try:
        await broker.require_workspace_enabled(session, service)
        broker.require_connectable_anew(service)
        checked = await broker.check_paste(
            session, service, body.method, body.fields, body.choices
        )
    except ServiceError as error:
        return service_refusal(error)
    linked = await _link_pasted(
        session,
        broker,
        user,
        service,
        checked,
        method=body.method,
        taken=f"This {broker.definition(service).name} account",
    )
    if isinstance(linked, JSONResponse):
        return linked
    report_service_connected(current_telemetry(), service, "token")
    return {
        "warning": linked,
        "external_identity": checked.label,
        "method": body.method,
        "choices": checked.choices,
    }


async def _link_pasted(
    session: AsyncSession,
    broker: ServiceBroker,
    user: User,
    service: str,
    checked: CheckedKey,
    *,
    method: ConnectionMethod,
    taken: str,
) -> str | None | JSONResponse:
    """Link a pasted credential its vendor accepted to `user`, unless its
    account is linked to someone else here (`taken` names it, for the
    refusal); the warning `connect` returns, or the refusal."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"service-link:{require_tenant_id()}:{service}"},
    )
    holder = await session.scalar(
        select(ServiceConnection.user_id).where(
            ServiceConnection.tenant_id == require_tenant_id(),
            ServiceConnection.service == service,
            ServiceConnection.user_id != user.id,
            ServiceConnection.account_id == checked.account_id,
        )
    )
    if holder is not None:
        return JSONResponse(
            status_code=409,
            content={
                "detail": (
                    f"{taken} is already linked to another Switch user in this "
                    "Switch workspace. Remove that link first."
                ),
                "code": "account_linked_elsewhere",
                "retryable": False,
            },
        )
    try:
        return await broker.connect(
            session,
            user_id=user.id,
            service=service,
            consent=KEY_CONSENT,
            granted_scopes=[],
            account_id=checked.account_id,
            external_identity=checked.label,
            secret=checked.secret,
            oauth_client_id=None,
            method=method,
            choices=checked.choices,
        )
    except ServiceError as error:
        return service_refusal(error)


@router.delete("/service-connections/{service}", response_model=None)
async def disconnect_service(
    service: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
) -> dict[str, Any] | JSONResponse:
    """Disconnect: the grants on it go with it, and what was issued is revoked."""
    # Read before it goes, for how long it was connected.
    connected_at = await session.scalar(
        select(ServiceConnection.created_at).where(
            ServiceConnection.user_id == user.id,
            ServiceConnection.service == service,
        )
    )
    try:
        warning = await broker.disconnect(session, user.id, service)
    except ServiceError as error:
        return service_refusal(error)
    emit_safely(
        current_telemetry(),
        "service_disconnected",
        {"service": service_of(service), "age_days": age_days(connected_at)},
    )
    return {"warning": warning}


@router.get("/agents/{agent_id}/service-grants")
async def list_service_grants(
    agent_id: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
) -> dict[str, Any]:
    """The agent's grants, and whether others can address it."""
    agent = await _owned_agent(session, agent_id, user)
    grants = await STORE.list_grants(session, agent.id)
    return {
        "grants": [
            await _grant_view(session, broker, agent, grant) for grant in grants
        ],
        "addressing_open": await _others_can_address(session, agent, user),
    }


async def _others_can_address(session: AsyncSession, agent: Agent, owner: User) -> bool:
    """Whether someone other than the owner, or any agent, may address the
    agent: what makes its grants usable by them."""
    policy = parse_policy(agent.addressing_policy)
    if policy.is_open():
        return True
    identities = await ExternalUserStore().get_by_user(session, owner.id)
    return policy.admits_others(
        owner_identity_ids={identity.id for identity in identities}
    )


class GrantBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    access: Literal["read", "write"] | None = None
    tool_mode: Literal["allow", "deny"] | None = None
    tools: list[str] | None = None
    destructive_mode: Literal["off", "allow"] | None = None
    allowed_destructive_tools: (
        list[Annotated[str, Field(min_length=1, max_length=256)]] | None
    ) = Field(default=None, max_length=256)
    resources: dict[str, Any]


@router.put("/agents/{agent_id}/service-grants/{service}", response_model=None)
async def set_service_grant(
    agent_id: str,
    service: str,
    body: GrantBody,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
) -> dict[str, Any] | JSONResponse:
    """Create or replace the grant. With no `access` it reads."""
    agent = await _owned_agent(session, agent_id, user)
    if known_agent_for(agent) is None:
        raise HTTPException(
            status_code=422,
            detail=(
                f"{agent.display_name or agent.name} runs on its own runtime, not "
                "one Switch Console starts, so nothing would start its service "
                "tools. It cannot be granted services."
            ),
        )
    try:
        grant, warning = await broker.set_grant(
            session,
            agent=agent,
            actor_id=user.id,
            service=service,
            access=body.access,
            tool_mode=body.tool_mode,
            tools=body.tools,
            resources=body.resources,
            destructive_mode=body.destructive_mode,
            allowed_destructive_tools=body.allowed_destructive_tools,
        )
    except ServiceError as error:
        return service_refusal(error)
    emit_safely(
        current_telemetry(), "agent_service_granted", {"service": service_of(service)}
    )
    return {
        "grant": await _grant_view(session, broker, agent, grant),
        "warning": warning,
    }


# How soon a page may ask GitHub again about the same grant.
CHECK_AGAIN_AFTER = timedelta(seconds=30)


@router.post("/agents/{agent_id}/service-grants/{service}/check", response_model=None)
async def check_service_grant(
    agent_id: str,
    service: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
) -> dict[str, Any] | JSONResponse:
    """Check the grant with its service now, and place it again on what it
    reaches: a repository added back on GitHub comes back. Asked of the
    service at most once every 30 seconds per grant."""
    agent = await _owned_agent(session, agent_id, user)
    grant = await STORE.get_grant(session, agent.id, service)
    if grant is None:
        raise HTTPException(status_code=404, detail="No such grant.")
    if grant.reach_checked_at is None or (
        datetime.now(UTC) - grant.reach_checked_at > CHECK_AGAIN_AFTER
    ):
        try:
            grant = await broker.place_grant(
                session, grant.id, actor_id=user.id, trigger="check"
            )
        except ServiceError as error:
            return service_refusal(error)
    return {"grant": await _grant_view(session, broker, agent, grant)}


class DropBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repository_ids: list[int]


@router.post("/agents/{agent_id}/service-grants/{service}/drop", response_model=None)
async def drop_service_grant_repositories(
    agent_id: str,
    service: str,
    body: DropBody,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
) -> dict[str, Any] | JSONResponse:
    """Forget repositories the grant chose and no longer reaches."""
    agent = await _owned_agent(session, agent_id, user)
    grant = await STORE.get_grant(session, agent.id, service)
    if grant is None:
        raise HTTPException(status_code=404, detail="No such grant.")
    try:
        grant = await broker.drop_repositories(
            session, grant, set(body.repository_ids), user.id
        )
    except ServiceError as error:
        return service_refusal(error)
    return {"grant": await _grant_view(session, broker, agent, grant)}


@router.delete("/agents/{agent_id}/service-grants/{service}", response_model=None)
async def remove_service_grant(
    agent_id: str,
    service: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    broker: Annotated[ServiceBroker, Depends(get_service_broker)],
) -> dict[str, Any] | JSONResponse:
    """Remove the grant; tokens issued under it are revoked."""
    agent = await _owned_agent(session, agent_id, user)
    grant = await STORE.get_grant(session, agent.id, service)
    if grant is None:
        raise HTTPException(status_code=404, detail="No such grant.")
    try:
        warning = await broker.revoke_grant(session, grant, user.id)
    except ServiceError as error:
        return service_refusal(error)
    return {"warning": warning}
