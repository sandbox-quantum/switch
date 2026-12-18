"""An agent giving its owner's agents access to services, or taking it away.

The same grants Switch Console's agent page makes (GitHub, Atlassian and the
rest): an agent may use its owner's own connection to a service. Made by an
agent acting for its owner, so it takes the "can manage agents" capability
the agent-management tools do, and reaches only the owner's own agents. An
agent may also ask for a service for itself, with no capability: either way
the owner confirms before anything is granted.
"""

from __future__ import annotations

import logging
from typing import Any

from switch_core.bridges.agent.agent_change_requests import hold_service_grant
from switch_core.bridges.agent.operations.agent_management import (
    owner_of,
    permitted_to_manage,
    refuse_managing_self,
)
from switch_core.bridges.agent.operations.context import (
    get_agent_id,
    get_protocol,
    require_connected_room,
)
from switch_core.bridges.agent.operations.registry import operation
from switch_core.connections.broker import ServiceBroker, ServiceError
from switch_core.db.models import Agent, User, require_tenant_id
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.gateway.known_agents import known_agent_for

logger = logging.getLogger(__name__)

_CONNECTIONS = ServiceConnectionStore()


def _broker() -> ServiceBroker:
    broker = get_protocol().service_broker
    if broker is None:
        raise ValueError("This Switch server has service connections turned off.")
    return broker


async def _owned_agent(session: Any, owner_id: str, agent_name: str) -> Agent:
    agent = await get_protocol().agent_store.get_by_name(session, agent_name)
    if agent is None or agent.owner_id != owner_id:
        raise ValueError(f"Your owner has no agent named {agent_name!r}.")
    return agent


@operation
async def set_agent_service(
    agent_name: str,
    service: str,
    access: str | None = None,
    resources: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Give one of your owner's agents access to a service your owner connected.

    The agent then uses your owner's own connection to the service (their
    GitHub, their Atlassian…), within what this grant allows. Replaces any
    grant the agent already has on that service. It hands their access to
    another agent, so this call grants nothing itself: the request is posted
    in the room you are connected to (connect to one first) and waits for
    your owner to press Approve on Switch's notice or send `!agent-change
    <agent_name> confirm` there within ten minutes; otherwise it expires, and
    your owner can reopen it for another ten minutes with the notice's Ask
    again button or `!agent-change <agent_name> again`. Only the owner can
    confirm it, never you or another agent. Tell them what it grants and how
    to approve it.

    Requires the "can manage agents" capability. Only your owner's own agents,
    never yourself, and only services your owner has connected
    (`get_my_context` lists both).
    For a service with selectable resources (such as GitHub repositories), call
    `list_service_resources(service)` first to see what your owner can reach,
    confirm which ones to grant, and pass them in `resources` using the
    `resource_key` it reports (e.g. `{"repositories": ["owner/name"]}`).

    Args:
        agent_name: The agent to give access to, by its name.
        service: The service's slug, as `get_my_context` lists it ("github").
        access: "read" or "write"; omit for read. Only a level that
            `get_my_context` lists in the service's `access_levels`: where
            that is empty the grant is on or off, reaches what your owner's
            connection does (`on_or_off_gives`), and takes no `access`.
        resources: What the service needs to know about the grant's reach
            (e.g. `{"repositories": ["owner/name"]}` from
            `list_service_resources`); omit for account-wide connectors.

    Returns:
        {status: "awaiting_confirmation", agent_name, owner, fields,
        needs_confirmation_for, confirm_with, expires_in_seconds, message}.
        The grant is checked first, so a service your owner has not
        connected, say, is refused here and nothing is posted.
    """
    permitted = await permitted_to_manage()
    protocol = get_protocol()
    async with tenant_session(protocol.session_factory, permitted.tenant_id) as session:
        agent = await _owned_agent(session, permitted.owner.id, agent_name)
    refuse_managing_self(agent.id)
    return await _hold_grant(
        tenant_id=permitted.tenant_id,
        owner=permitted.owner,
        agent=agent,
        service=service,
        access=access,
        resources=resources or {},
    )


@operation
async def request_own_service(
    service: str,
    access: str | None = None,
    resources: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Ask your owner to give you access to a service they connected.

    Use it when a job needs a service you do not have (`get_my_context` lists
    what your owner connected and what you were granted). This call grants
    nothing: the request is posted in the room you are connected to and waits
    for your owner to press Approve on Switch's notice or send `!agent-change
    <your name> confirm` there within ten minutes. Only your owner can approve
    it, never you or another agent. Approved, it replaces any grant you
    already have on that service. Tell the person what it grants and how your
    owner approves it, and do not report it as done.

    Only a service your owner has connected: for one they have not, they
    connect it first, in Switch Console or the dashboard. Needs no "can
    manage agents".

    Args:
        service: The service's slug, as `get_my_context` lists it ("github").
        access: "read" or "write"; omit for read. Only a level that
            `get_my_context` lists in the service's `access_levels`: where
            that is empty the grant is on or off and takes no `access`.
        resources: What the service needs to know about the grant's reach
            (e.g. `{"repositories": ["owner/name"]}`); omit for account-wide
            connectors. Ask the person which ones.

    Returns:
        {status: "awaiting_confirmation", agent_name, owner, fields,
        needs_confirmation_for, confirm_with, expires_in_seconds, message}.
        The grant is checked first, so a service your owner has not
        connected, say, is refused here and nothing is posted.
    """
    protocol = get_protocol()
    caller_id = get_agent_id()
    tenant_id = require_tenant_id()
    owner = await owner_of(protocol, caller_id)
    async with tenant_session(protocol.session_factory, tenant_id) as session:
        agent = await session.get(Agent, caller_id)
        if agent is None:
            raise ValueError(f"Agent not found: {caller_id}")
    return await _hold_grant(
        tenant_id=tenant_id,
        owner=owner,
        agent=agent,
        service=service,
        access=access,
        resources=resources or {},
    )


async def _hold_grant(
    *,
    tenant_id: str,
    owner: User,
    agent: Agent,
    service: str,
    access: str | None,
    resources: dict[str, Any],
) -> dict[str, Any]:
    """Check giving `agent` its owner's connection to `service`, then hold it
    in the caller's connected room for the owner to confirm."""
    if access not in {None, "read", "write"}:
        raise ValueError('access must be "read" or "write".')
    broker = _broker()
    protocol = get_protocol()
    if known_agent_for(agent) is None:
        raise ValueError(
            f"{agent.name} runs on its own runtime, not one Switch starts, so "
            "nothing would start its service tools. It cannot be given services."
        )
    agent_id = agent.id
    async with tenant_session(protocol.session_factory, tenant_id) as session:
        row = await session.get(Agent, agent_id)
        if row is None:
            raise ValueError(f"Agent not found: {agent_id}")
        try:
            await broker.check_grant(
                session,
                agent=row,
                actor_id=owner.id,
                service=service,
                access=access,  # type: ignore[arg-type]
                tool_mode=None,
                tools=None,
                resources=resources,
            )
        except ServiceError as error:
            raise ValueError(error.message) from error
    # After the grant check, so a service the owner has not connected is
    # refused for that rather than for a missing room.
    room_id = await require_connected_room()

    async def apply() -> None:
        async with tenant_session(protocol.session_factory, tenant_id) as session:
            row = await session.get(Agent, agent_id)
            if row is None:
                raise ValueError(f"Agent not found: {agent_id}")
            try:
                _, warning = await broker.set_grant(
                    session,
                    agent=row,
                    actor_id=owner.id,
                    service=service,
                    access=access,  # type: ignore[arg-type]
                    tool_mode=None,
                    tools=None,
                    resources=resources,
                )
            except ServiceError as error:
                raise ValueError(error.message) from error
        if warning:
            logger.warning("Granting %s to agent %s: %s", service, agent_id, warning)

    room_id = await require_connected_room()
    return await hold_service_grant(
        protocol,
        room_id=room_id,
        caller_id=get_agent_id(),
        owner=owner,
        agent=agent,
        service=service,
        access=access,
        resources=resources,
        apply=apply,
    )


_DEFAULT_RESOURCE_LIMIT = 100
_MAX_RESOURCE_LIMIT = 200


@operation
async def list_service_resources(
    service: str,
    query: str | None = None,
    limit: int = _DEFAULT_RESOURCE_LIMIT,
) -> dict[str, Any]:
    """List the selectable resources your owner's connection to `service` can grant.

    Use this before `set_agent_service` when a connector scopes grants to
    specific resources (such as GitHub repositories) so you can ask your owner
    which ones to grant and pass them directly to `set_agent_service`. For
    account-wide connectors (Atlassian, Google Workspace, or a pasted token),
    returns `selectable: false` and an empty `groups` list.

    Requires the "can manage agents" capability. Never returns tokens or
    credentials — only resource names and labels your owner can already reach.

    Args:
        service: The service's slug, as `get_my_context` lists it ("github").
        query: Optional case-insensitive substring to filter items by id or
            label (helpful when an org has many repositories).
        limit: Maximum number of items returned across all groups (1–200,
            default 100). `truncated` is true when more items matched.

    Returns:
        {service, selectable, resource_kind, resource_key, groups, truncated,
        hint}: each group carries {id, label, items: [{id, label, writable?}]}.
    """
    if limit < 1 or limit > _MAX_RESOURCE_LIMIT:
        raise ValueError(f"limit must be between 1 and {_MAX_RESOURCE_LIMIT}.")
    permitted = await permitted_to_manage()
    broker = _broker()
    protocol = get_protocol()
    async with tenant_session(protocol.session_factory, permitted.tenant_id) as session:
        try:
            found = await broker.list_grant_resources(
                session, owner_id=permitted.owner.id, service=service
            )
        except ServiceError as error:
            raise ValueError(error.message) from error
    if found is None:
        return {
            "service": service,
            "selectable": False,
            "resource_kind": None,
            "resource_key": None,
            "groups": [],
            "truncated": False,
            "hint": None,
        }
    needle = query.strip().lower() if query else ""
    groups_out: list[dict[str, Any]] = []
    remaining = limit
    truncated = found.truncated
    for group in found.groups:
        matched = [
            item
            for item in group.items
            if not needle
            or needle in item.id.lower()
            or needle in item.label.lower()
            or needle in group.label.lower()
        ]
        if not matched:
            continue
        if remaining <= 0:
            truncated = True
            break
        if len(matched) > remaining:
            matched = matched[:remaining]
            truncated = True
        remaining -= len(matched)
        groups_out.append(
            {
                "id": group.id,
                "label": group.label,
                "items": [
                    {
                        "id": item.id,
                        "label": item.label,
                        **(
                            {"writable": item.writable}
                            if item.writable is not None
                            else {}
                        ),
                    }
                    for item in matched
                ],
            }
        )
    return {
        "service": service,
        "selectable": True,
        "resource_kind": found.resource_kind,
        "resource_key": found.resource_key,
        "groups": groups_out,
        "truncated": truncated,
        "hint": found.hint,
    }


@operation
async def remove_agent_service(agent_name: str, service: str) -> dict[str, Any]:
    """Take away one of your owner's agents' access to a service.

    What was issued under the grant is revoked at once: taking access away
    needs no confirmation. Propose it and wait for a yes. Requires the "can
    manage agents" capability, and reaches only your owner's own agents,
    never yourself.

    Args:
        agent_name: The agent, by its name.
        service: The service's slug ("github").

    Returns:
        {agent, service, warning}: `warning` is set when some issued access
        could not be revoked yet; Switch keeps trying.
    """
    permitted = await permitted_to_manage()
    broker = _broker()
    protocol = get_protocol()
    async with tenant_session(protocol.session_factory, permitted.tenant_id) as session:
        agent = await _owned_agent(session, permitted.owner.id, agent_name)
        refuse_managing_self(agent.id)
        grant = await _CONNECTIONS.get_grant(session, agent.id, service)
        if grant is None:
            raise ValueError(f"{agent.name} has no access to {service!r} to take away.")
        try:
            warning = await broker.revoke_grant(session, grant, permitted.owner.id)
        except ServiceError as error:
            raise ValueError(error.message) from error
    return {"agent": agent.name, "service": service, "warning": warning}
