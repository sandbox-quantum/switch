from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.accounts.transfer import (
    AgentTransferFacts,
    agent_transfer_facts,
    agent_transfer_refusal,
)
from switch_core.addressing import (
    AddressingPolicy,
    lets_in_more,
    never_allows,
    parse_policy,
)
from switch_core.agent_display_name import InvalidDisplayName, normalise_display_name
from switch_core.agent_icon import (
    InvalidIconUrl,
    generated_icon_choices,
    normalise_icon_url,
    refuse_third_party_avatar,
)
from switch_core.authz import Principal, can, can_manage, owns, require_manage
from switch_core.bridges.agent.protocol.agent_core import (
    AgentCore,
    AgentExistsError,
    AgentRenameRefused,
)
from switch_core.bridges.agent.protocol.agent_detail import (
    AgentOptionsNotEditable,
    agent_room_memberships,
    apply_agent_options,
    assemble_agent_detail,
    build_agent_summaries,
    build_agent_summary,
    shown_to,
)
from switch_core.bridges.agent.protocol.statuses import overall_statuses
from switch_core.bridges.agent.protocol.types import (
    IntegrationProfile,
)
from switch_core.bridges.agent.registration_bootstrap import is_bootstrap_owner
from switch_core.chats.service import ChatService
from switch_core.config import SwitchConfig
from switch_core.db.audit import AuditAction, escalation_details, record_audit_event
from switch_core.db.models import Template, User, require_tenant_id
from switch_core.db.stores.agent_definition_store import (
    AgentDefinitionStore,
    PlacedDevice,
)
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.room_store import RoomStore, readable_by
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.auth import get_current_user, get_tenant_is_admin
from switch_core.gateway.chats import get_chat_service
from switch_core.gateway.dependencies import (
    get_agent_store,
    get_config,
    get_protocol,
    get_room_store,
    get_session,
    get_user_store,
)
from switch_core.gateway.known_agents import known_agent, offered_known_agents
from switch_core.gateway.paging import (
    LIST_PAGE_MAX,
    Cursor,
    Limit,
    decode_cursor,
    next_cursor,
    say_next,
)
from switch_core.gateway.schemas import (
    AgentCapabilities,
    AgentDetail,
    AgentDevice,
    AgentRooms,
    AgentSummary,
    AvatarSettingsResponse,
    BulkRegisterResult,
    DeleteAgentResponse,
    GatewayAgentDetail,
    GatewayAgentListEntry,
    GatewayAgentSummary,
    IconChoicesResponse,
    KnownAgentType,
    RegisterAgentResponse,
    RegisterKnownAgentRequest,
    RegisterKnownSubagentsRequest,
    RegisterKnownSubagentsResponse,
    RegisterOtherAgentRequest,
    RenameAgentRequest,
    RenameAgentResponse,
    UpdateAddressingPolicyRequest,
    UpdateAgentCanManageAgentsRequest,
    UpdateAgentDescriptionRequest,
    UpdateAgentDisplayNameRequest,
    UpdateAgentIconRequest,
    UpdateAgentManageAgentsTemplatesRequest,
    UpdateAgentMidTurnDeliveryRequest,
    UpdateAgentOptionsRequest,
)
from switch_core.gateway.subagent_registration import derive_subagent_registrations
from switch_core.official_templates import is_official, official_template
from switch_core.providers.registry import ProviderNotOffered, require_offered_provider
from switch_core.quotas import QuotaExceeded, require_agent_room
from switch_core.request_validation import public_errors

logger = logging.getLogger(__name__)

router = APIRouter()

_DEFINITIONS = AgentDefinitionStore()

# The most agents `GET /agents/rooms` takes at once, which keeps the request
# line well inside what proxies accept. Switch Console asks in batches of this
# size.
AGENT_ROOMS_PER_REQUEST = 100


def _has_known_spec(summary: AgentSummary) -> bool:
    """Whether Switch Console runs the agent from a spec it knows, which is
    what its options and its service tools come from."""
    return (
        summary.known_agent_type is not None
        and known_agent(summary.known_agent_type) is not None
    )


def _capabilities(
    summary: AgentSummary, principal: Principal, facts: AgentTransferFacts
) -> dict[str, Any]:
    """`AgentCapabilities` for one agent, from the rules its routes enforce."""
    manage = can_manage(principal, summary.owner_id)
    refusal = (
        agent_transfer_refusal(facts, to_owner=owns(principal, summary.owner_id))
        if manage
        else None
    )
    return AgentCapabilities(
        can_manage=manage,
        can_edit_options=manage and _has_known_spec(summary),
        can_rename=manage and not facts.in_family,
        can_transfer=manage and refusal is None,
        transfer_blocked_reason=refusal,
    ).model_dump()


def _with_capabilities(
    summary: AgentSummary, principal: Principal, facts: dict[str, AgentTransferFacts]
) -> GatewayAgentSummary:
    return GatewayAgentSummary(
        **shown_to(principal, summary).model_dump(),
        **_capabilities(summary, principal, facts[summary.id]),
    )


def _agent_gone(agent_id: str) -> HTTPException:
    return HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")


async def _summaries_for_caller(
    session: AsyncSession, summaries: list[AgentSummary], user: User, is_admin: bool
) -> list[GatewayAgentSummary]:
    """`summaries` with what `user` may do with each agent filled in, reading
    what that depends on for every agent at once. That is a read of its own,
    so an agent deleted since `summaries` were read has no facts, and is left
    out: it is gone."""
    principal = Principal(user.id, is_admin)
    facts = await agent_transfer_facts(
        session, require_tenant_id(), [summary.id for summary in summaries]
    )
    return [
        _with_capabilities(summary, principal, facts)
        for summary in summaries
        if summary.id in facts
    ]


async def _summary_for_caller(
    session: AsyncSession, summary: AgentSummary, user: User, is_admin: bool
) -> GatewayAgentSummary:
    found = await _summaries_for_caller(session, [summary], user, is_admin)
    if not found:
        raise _agent_gone(summary.id)
    return found[0]


async def _may_widen_addressing(
    session: AsyncSession, principal: Principal, owner_id: str | None
) -> bool:
    """Whether `principal` may let more people or agents address an agent:
    its owner, whose service access it acts with; or a workspace admin when
    the agent acts for no person, being owned by nobody or by the
    registration service account, which signs in to nothing and holds no
    one's service access. Without that, nobody could ever open such an agent."""
    if owns(principal, owner_id):
        return True
    if not principal.is_admin:
        return False
    if owner_id is None:
        return True
    owner = await session.get(User, owner_id)
    return owner is None or is_bootstrap_owner(owner)


async def _detail_for_caller(
    session: AsyncSession,
    detail: AgentDetail,
    user: User,
    is_admin: bool,
) -> GatewayAgentDetail:
    """`detail` with what `user` may do with the agent, and with each of its
    children, filled in; as `_summaries_for_caller`, without whatever has been
    deleted since `detail` was read."""
    principal = Principal(user.id, is_admin)
    facts = await agent_transfer_facts(
        session,
        require_tenant_id(),
        [detail.id, *(child.id for child in detail.children)],
    )
    if detail.id not in facts:
        raise _agent_gone(detail.id)
    owner = owns(principal, detail.owner_id)
    return GatewayAgentDetail(
        **shown_to(principal, detail).model_dump(exclude={"children"}),
        **_capabilities(detail, principal, facts[detail.id]),
        can_change_manage_agents=owner,
        can_widen_addressing=await _may_widen_addressing(
            session, principal, detail.owner_id
        ),
        can_grant_services=owner and _has_known_spec(detail),
        children=[
            _with_capabilities(child, principal, facts)
            for child in detail.children
            if child.id in facts
        ],
    )


def _sees_device(placed: PlacedDevice, user: User, is_admin: bool) -> bool:
    """A device is named to its owner, and to the workspace's admins, who see
    every device in it."""
    return is_admin or placed.owner_id == user.id


def _device_for(
    placed: PlacedDevice | None,
    user: User,
    is_admin: bool,
    owner_names: dict[str, str],
) -> AgentDevice | None:
    if placed is None or not _sees_device(placed, user, is_admin):
        return None
    return AgentDevice(
        id=placed.controller_id,
        name=placed.name,
        # The device's row names its owner, a user that exists, so this is found.
        owner_name=owner_names[placed.owner_id],
        removed=placed.revoked,
    )


@router.get("")
async def list_agents(
    session: Annotated[AsyncSession, Depends(get_session)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    response: Response,
    limit: Limit = LIST_PAGE_MAX,
    cursor: Cursor = None,
) -> list[GatewayAgentListEntry]:
    """The workspace's agents by name, a page at a time (`gateway/paging.py`)."""
    page, next_page = next_cursor(
        await agent_store.page(
            session,
            after=decode_cursor(cursor, by_time=False) if cursor else None,
            limit=limit,
        ),
        limit,
        lambda agent: (agent.name, agent.id),
        what="agents",
        cursor=cursor,
    )
    say_next(response, next_page)
    summaries = await build_agent_summaries(
        session,
        agent_store,
        page,
        await user_store.names_by_id(
            session, {agent.owner_id for agent in page if agent.owner_id}
        ),
    )
    agents = await _summaries_for_caller(session, summaries, user, is_admin)
    statuses = await overall_statuses(
        session,
        {agent.id: agent.connection_model for agent in agents},
        protocol.agent_session_store,
        protocol.connections,
    )
    devices = await _DEFINITIONS.devices(session, require_tenant_id())
    device_owners = await user_store.names_by_id(
        session,
        {
            placed.owner_id
            for placed in devices.values()
            if _sees_device(placed, user, is_admin)
        },
    )
    return [
        GatewayAgentListEntry(
            **agent.model_dump(),
            status=statuses[agent.id],
            device=_device_for(devices.get(agent.id), user, is_admin, device_owners),
        )
        for agent in agents
    ]


@router.get("/rooms")
async def list_agent_rooms(
    session: Annotated[AsyncSession, Depends(get_session)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    agent_id: Annotated[
        list[str], Query(min_length=1, max_length=AGENT_ROOMS_PER_REQUEST)
    ],
) -> list[AgentRooms]:
    """The rooms of every agent in `agent_id`, as `GET /agents/{agent_id}`
    lists them, in one request and the same few statements however many
    agents are asked about. An id with no agent behind it is left out."""
    agents = await agent_store.get_many(session, agent_id)
    memberships = await agent_room_memberships(
        session,
        agents=agents,
        visible=readable_by(user.id, is_admin=is_admin),
        room_store=room_store,
        agent_session_store=protocol.agent_session_store,
        room_role_store=protocol.room_role_store,
        connections=protocol.connections,
    )
    return [
        AgentRooms(agent_id=asked, rooms=memberships[asked])
        for asked in dict.fromkeys(agent_id)
        if asked in memberships
    ]


@router.delete("/by-name/{agent_name}")
async def delete_agent_by_name(
    agent_name: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> DeleteAgentResponse:
    agent = await agent_store.get_by_name(session, agent_name)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_name}")
    try:
        require_manage(
            Principal(user.id, is_admin),
            agent.owner_id,
        )
    except PermissionError:
        raise HTTPException(
            status_code=403,
            detail="Only the agent's owner or an admin can delete it.",
        )
    # Not held across the delete, which opens its own sessions and calls every bridge.
    await session.commit()
    try:
        deletion = await protocol.delete_agent(agent_name=agent_name)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    logger.info("Deleted agent via gateway by name: %s", agent_name)
    return DeleteAgentResponse(
        ok=True, bridge_cleanup_failures=deletion.bridge_failures
    )


@router.delete("/{agent_id}")
async def delete_agent(
    agent_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> DeleteAgentResponse:
    agent = await agent_store.get(session, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")
    try:
        require_manage(
            Principal(user.id, is_admin),
            agent.owner_id,
        )
    except PermissionError:
        raise HTTPException(
            status_code=403,
            detail="Only the agent's owner or an admin can delete it.",
        )
    # Not held across the delete, which opens its own sessions and calls every bridge.
    await session.commit()
    try:
        deletion = await protocol.delete_agent(agent_id=agent_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    logger.info("Deleted agent via gateway: %s", agent_id)
    return DeleteAgentResponse(
        ok=True, bridge_cleanup_failures=deletion.bridge_failures
    )


@router.get("/known-types")
async def list_known_agent_types(
    _user: Annotated[User, Depends(get_current_user)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> list[KnownAgentType]:
    return [
        KnownAgentType(
            key=key,
            connector_type=spec.connector_type,
            tool_count=len(spec.tools),
            options_schema=spec.options_schema.model_json_schema(),
        )
        for key, spec in offered_known_agents(config.feature_flags).items()
    ]


@router.get("/avatar-settings")
async def get_avatar_settings(
    _user: Annotated[User, Depends(get_current_user)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> AvatarSettingsResponse:
    """Whether a client may draw agents with icons from outside avatar
    services. Switch Console builds the same generated icons the bridges do,
    so it asks here rather than sending names the operator has kept in."""
    return AvatarSettingsResponse(
        third_party_avatars_enabled=config.third_party_avatars_enabled
    )


@router.get("/icon-choices")
async def list_icon_choices(
    _user: Annotated[User, Depends(get_current_user)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    name: Annotated[str, Query(min_length=1, max_length=128)],
    page: Annotated[int, Query(ge=0, le=1000)] = 0,
) -> IconChoicesResponse:
    """One page of generated icons for an agent called `name`: page 0 leads
    with the one an agent of that name gets when nobody picks an icon. An
    empty page, flagged as such, when third-party avatars are off."""
    if not config.third_party_avatars_enabled:
        return IconChoicesResponse(choices=[], third_party_avatars_enabled=False)
    return IconChoicesResponse(
        choices=generated_icon_choices(name, page), third_party_avatars_enabled=True
    )


@router.post("/register")
async def register_known_agent(
    req: RegisterKnownAgentRequest,
    user: Annotated[User, Depends(get_current_user)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    config: Annotated[SwitchConfig, Depends(get_config)],
) -> RegisterAgentResponse:
    spec = known_agent(req.agent_type)
    if spec is None:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown agent type: {req.agent_type}",
        )
    try:
        require_offered_provider(spec.provider.id, config.feature_flags)
    except ProviderNotOffered as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        options = spec.parse_options(req.options)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=public_errors(exc)) from exc

    integration_profile = spec.build_profile(options)
    metadata = {
        "known_agent_type": req.agent_type,
        "known_agent_options": options.model_dump(),
    }

    try:
        result = await protocol.register_agent(
            registration_path="gateway",
            name=req.name,
            description=req.description,
            icon_url=req.icon_url,
            display_name=req.display_name,
            connector_type=spec.connector_type,
            integration_profile=integration_profile,
            tools=spec.tools,
            models=spec.models,
            metadata=metadata,
            owner_id=user.id,
            overwrite=req.overwrite,
        )
    except AgentExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        # Covers InvalidIconUrl, which subclasses ValueError.
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return RegisterAgentResponse(
        id=result.agent_id,
        api_key=result.api_key,
        oauth_client_id=result.oauth_client_id,
    )


@router.post("/register-known-bulk")
async def register_known_subagents(
    req: RegisterKnownSubagentsRequest,
    user: Annotated[User, Depends(get_current_user)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    session: Annotated[AsyncSession, Depends(get_session)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> RegisterKnownSubagentsResponse:
    """Register many Claude Code subagents under one parent agent (session-authed).

    The owner-scoped counterpart of the agent-bridge `register-known-bulk`
    endpoint: the signed-in user must own the parent. Each child's Switch name
    is derived as ``<parent-name>.<subagent_name>``; a name clash fails the whole
    batch up front rather than leaving a partial set registered. Subagents
    inherit the parent's `channels_enabled` / `repo_dir` unless overridden in
    `options`.
    """
    spec = known_agent(req.agent_type)
    if spec is None:
        raise HTTPException(
            status_code=400, detail=f"Unknown agent type: {req.agent_type}"
        )
    if not req.subagents:
        raise HTTPException(status_code=400, detail="No subagents provided")

    parent = await agent_store.get(session, req.parent_agent_id)
    if parent is None:
        raise HTTPException(
            status_code=404, detail=f"Parent agent not found: {req.parent_agent_id}"
        )
    # Not an admin: the subagents would sit under someone else's agent, in
    # its working directory, as the caller's own with keys of their own.
    if not owns(Principal(user.id, is_admin), parent.owner_id):
        raise HTTPException(
            status_code=403,
            detail="Only the parent agent's owner can register its subagents.",
        )

    # Derive names + per-subagent options (inheriting parent settings); reject
    # in-batch duplicates before touching the DB.
    try:
        derived = derive_subagent_registrations(
            parent_name=parent.name,
            parent_metadata=parent.metadata_,
            base_options=req.options,
            subagents=[(s.subagent_name, s.description) for s in req.subagents],
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Pre-check existence so a clash fails the batch before any registration.
    if not req.overwrite:
        clashes = [
            d.name
            for d in derived
            if await agent_store.get_by_name(session, d.name) is not None
        ]
        if clashes:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Subagents already exist: "
                    + ", ".join(clashes)
                    + ". Pass overwrite=true to re-register."
                ),
            )
    # The whole batch against the quota, so it is refused before any is made.
    new = [d for d in derived if await agent_store.get_by_name(session, d.name) is None]
    try:
        await require_agent_room(session, protocol.quotas, user.id, parent.id, len(new))
    except QuotaExceeded as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Not held across registration, which opens its own session and calls every bridge.
    await session.commit()
    results: list[BulkRegisterResult] = []
    for d in derived:
        try:
            options = spec.parse_options(d.options)
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail=public_errors(exc)) from exc
        integration_profile = spec.build_profile(options)
        metadata = {
            "known_agent_type": req.agent_type,
            "known_agent_options": options.model_dump(),
        }
        try:
            result = await protocol.register_agent(
                name=d.name,
                description=d.description,
                connector_type=spec.connector_type,
                integration_profile=integration_profile,
                tools=spec.tools,
                models=spec.models,
                metadata=metadata,
                owner_id=user.id,
                parent_agent_id=parent.id,
                overwrite=req.overwrite,
            )
        except AgentExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        results.append(
            BulkRegisterResult(
                subagent_name=d.subagent_name,
                name=d.name,
                id=result.agent_id,
                api_key=result.api_key,
            )
        )

    return RegisterKnownSubagentsResponse(results=results)


@router.patch("/{agent_id}/options")
async def update_agent_options(
    agent_id: str,
    req: UpdateAgentOptionsRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> GatewayAgentSummary:
    """Replace a known-agent's options.

    Body must contain the full options payload (no partial merge). The new
    options are validated against the spec's `options_schema`, then the
    agent's `integration_profile` is rebuilt from them via
    `KnownAgent.build_profile` and persisted alongside the options — keeping
    the two in sync the same way `/agents/register` does.

    Only the agent's owner (or an admin) can update its options. Agents that
    were not registered via a known-agent type (e.g. `register-other`) have
    no editable options and return 400.
    """
    agent = await agent_store.get(session, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")

    try:
        require_manage(
            Principal(user.id, is_admin),
            agent.owner_id,
        )
    except PermissionError:
        raise HTTPException(
            status_code=403,
            detail="Only the agent's owner or an admin can update its options.",
        )

    try:
        await apply_agent_options(session, agent_store, agent, req.options)
    except AgentOptionsNotEditable as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=public_errors(exc)) from exc
    await session.commit()

    md = agent.metadata_ if isinstance(agent.metadata_, dict) else {}
    logger.info(
        "Updated options for agent %s (type=%s) by user %s",
        agent.name,
        md.get("known_agent_type"),
        user.name,
    )

    owner_name = user.name if agent.owner_id == user.id else None
    summary = await build_agent_summary(session, agent_store, agent, owner_name)
    return await _summary_for_caller(session, summary, user, is_admin)


@router.put("/{agent_id}/mid-turn-delivery")
async def update_mid_turn_delivery(
    agent_id: str,
    req: UpdateAgentMidTurnDeliveryRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> AgentSummary:
    """Choose what a message sent while the agent is working does: steer into
    the running turn where its sender may, or always queue behind it.

    Only the agent's owner (or an admin) can change it. It is sent with every
    message, so the next one follows it without restarting the agent.
    """
    agent = await agent_store.get(session, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")
    try:
        require_manage(Principal(user.id, is_admin), agent.owner_id)
    except PermissionError:
        raise HTTPException(
            status_code=403,
            detail="Only the agent's owner or an admin can change how it takes messages sent while it works.",
        )
    await agent_store.update(session, agent_id, mid_turn_delivery=req.mid_turn_delivery)
    await session.commit()
    await session.refresh(agent)
    return await build_agent_summary(
        session, agent_store, agent, user.name if agent.owner_id == user.id else None
    )


@router.put("/{agent_id}/icon")
async def update_agent_icon(
    agent_id: str,
    req: UpdateAgentIconRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    chat_service: Annotated[ChatService, Depends(get_chat_service)],
) -> GatewayAgentSummary:
    """Set, change, or clear an agent's icon (CHOO-2171).

    ``icon_url: null`` clears it, leaving the agent with no icon so the caller
    renders its own fallback. Only the agent's owner (or an admin) may change
    it. Unlike options, this applies to every agent regardless of how it was
    registered.

    The URL must be an absolute https address that is not the local machine or
    a private network — Switch dereferences it when a bridge needs the image
    as bytes, so an unconstrained URL would be a request made on the caller's
    behalf from inside our network. A rejected URL returns 400 rather than
    being stored and failing later at render time. So is an icon on an avatar
    service while the server has third-party avatars off, which no bridge
    would show.
    """
    agent = await agent_store.get(session, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")

    try:
        require_manage(
            Principal(user.id, is_admin),
            agent.owner_id,
        )
    except PermissionError:
        raise HTTPException(
            status_code=403,
            detail="Only the agent's owner or an admin can change its icon.",
        )

    try:
        icon_url = refuse_third_party_avatar(
            normalise_icon_url(req.icon_url),
            third_party_avatars=config.third_party_avatars_enabled,
        )
    except InvalidIconUrl as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await agent_store.update(session, agent_id, icon_url=icon_url)
    await session.commit()
    await session.refresh(agent)
    await chat_service.agent_changed(require_tenant_id(), agent_id)

    logger.info(
        "%s agent %s icon by user %s",
        "Cleared" if icon_url is None else "Set",
        agent.name,
        user.name,
    )

    owner_name = user.name if agent.owner_id == user.id else None
    summary = await build_agent_summary(session, agent_store, agent, owner_name)
    return await _summary_for_caller(session, summary, user, is_admin)


@router.put("/{agent_id}/name")
async def rename_agent(
    agent_id: str,
    req: RenameAgentRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> RenameAgentResponse:
    """Rename an agent: change the identifier people type and mention, and
    its display name with it.

    Only its owner (or an admin) may. Refused with 400 for a malformed or
    reserved name, or a clash with an alias, a role, or a handle on a chat
    platform; 409 when another agent has the name. A chat platform that could
    not be updated afterwards is listed in `bridge_failures`; the rename
    stands.
    """
    agent = await agent_store.get(session, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")
    try:
        require_manage(Principal(user.id, is_admin), agent.owner_id)
    except PermissionError:
        raise HTTPException(
            status_code=403,
            detail="Only the agent's owner or an admin can rename it.",
        )
    # Not held across the rename, which opens its own sessions and calls every bridge.
    await session.commit()
    try:
        result = await protocol.rename_agent(
            agent_id=agent_id, new_name=req.name, display_name=req.display_name
        )
    except AgentExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (AgentRenameRefused, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    logger.info(
        "Renamed agent %s from %s to %s by user %s",
        agent_id,
        result.old_name,
        result.new_name,
        user.name,
    )
    renamed = await agent_store.get(session, agent_id)
    assert renamed is not None
    await session.refresh(renamed)
    owner_name = user.name if renamed.owner_id == user.id else None
    return RenameAgentResponse(
        agent=await _summary_for_caller(
            session,
            await build_agent_summary(session, agent_store, renamed, owner_name),
            user,
            is_admin,
        ),
        old_name=result.old_name,
        bridge_failures=result.bridge_failures,
        templates_mentioning_old_name=result.templates_mentioning_old_name,
    )


@router.put("/{agent_id}/display-name")
async def update_agent_display_name(
    agent_id: str,
    req: UpdateAgentDisplayNameRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    chat_service: Annotated[ChatService, Depends(get_chat_service)],
) -> GatewayAgentSummary:
    """Set, change, or clear an agent's human display name.

    ``display_name: null`` (or a blank string) clears it, leaving the agent
    with only its identifier. Only the agent's owner (or an admin) may change
    it. Like the icon, this applies to every agent regardless of how it was
    registered.

    A name that is over-long or carries a line break is refused with 400 rather
    than stored to break a message header later.
    """
    agent = await agent_store.get(session, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")

    try:
        require_manage(
            Principal(user.id, is_admin),
            agent.owner_id,
        )
    except PermissionError:
        raise HTTPException(
            status_code=403,
            detail="Only the agent's owner or an admin can change its display name.",
        )

    try:
        display_name = normalise_display_name(req.display_name)
    except InvalidDisplayName as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await agent_store.update(session, agent_id, display_name=display_name)
    await session.commit()
    await session.refresh(agent)
    await protocol.update_bridge_identities(agent_id)
    await chat_service.agent_changed(require_tenant_id(), agent_id)

    logger.info(
        "%s agent %s display name by user %s",
        "Cleared" if display_name is None else "Set",
        agent.name,
        user.name,
    )

    owner_name = user.name if agent.owner_id == user.id else None
    summary = await build_agent_summary(session, agent_store, agent, owner_name)
    return await _summary_for_caller(session, summary, user, is_admin)


@router.put("/{agent_id}/description")
async def update_agent_description(
    agent_id: str,
    req: UpdateAgentDescriptionRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> GatewayAgentSummary:
    """Change an agent's description. Only its owner (or an admin) may; a
    blank description is refused with 400."""
    agent = await agent_store.get(session, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")

    try:
        require_manage(Principal(user.id, is_admin), agent.owner_id)
    except PermissionError:
        raise HTTPException(
            status_code=403,
            detail="Only the agent's owner or an admin can change its description.",
        )

    description = req.description.strip()
    if not description:
        raise HTTPException(status_code=400, detail="description must not be blank")

    await agent_store.update(session, agent_id, description=description)
    await session.commit()
    await session.refresh(agent)
    await protocol.update_bridge_identities(agent_id)

    logger.info("Set agent %s description by user %s", agent.name, user.name)

    owner_name = user.name if agent.owner_id == user.id else None
    summary = await build_agent_summary(session, agent_store, agent, owner_name)
    return await _summary_for_caller(session, summary, user, is_admin)


@router.post("/register-other")
async def register_other_agent(
    req: RegisterOtherAgentRequest,
    user: Annotated[User, Depends(get_current_user)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
) -> RegisterAgentResponse:
    # External agent registered without a known profile — give it a conservative
    # default profile (session_passive).
    default_profile = IntegrationProfile(
        connection_model="session_passive",
        message_exchange=True,
        pre_invocation_mediation=[],
        post_invocation_mediation=[],
        event_reporting=[],
    )

    try:
        result = await protocol.register_agent(
            registration_path="gateway",
            name=req.name,
            description=req.description,
            icon_url=req.icon_url,
            display_name=req.display_name,
            connector_type="external",
            integration_profile=default_profile,
            owner_id=user.id,
            overwrite=req.overwrite,
        )
    except AgentExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        # Covers InvalidIconUrl, which subclasses ValueError.
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return RegisterAgentResponse(
        id=result.agent_id,
        api_key=result.api_key,
        oauth_client_id=result.oauth_client_id,
    )


@router.put("/{agent_id}/addressing-policy")
async def update_addressing_policy(
    agent_id: str,
    req: UpdateAddressingPolicyRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> GatewayAgentDetail:
    """Set or clear an agent's scoped addressing policy (CHOO-1585).

    ``policy: null`` clears it (the agent becomes open to anyone). Its owner
    may set any policy. A workspace admin may only narrow it, to stop an
    agent misbehaving, never let in anyone it did not already admit
    (`lets_in_more`): the agent acts with the service access its owner
    granted it, often on its owner's machine, so whoever may address it acts
    for its owner. An agent that acts for no person (`_may_widen_addressing`)
    an admin may open too. A change by anyone but the owner is recorded in
    the audit log.
    """
    agent = await agent_store.get(session, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")

    principal = Principal(user.id, is_admin)
    try:
        require_manage(principal, agent.owner_id)
    except PermissionError:
        raise HTTPException(
            status_code=403,
            detail="Only the agent's owner or an admin can change its addressing policy.",
        )
    before = agent.addressing_policy
    owner = owns(principal, agent.owner_id)
    if not await _may_widen_addressing(
        session, principal, agent.owner_id
    ) and lets_in_more(
        req.policy if req.policy is not None else AddressingPolicy(),
        parse_policy(before),
    ):
        raise HTTPException(
            status_code=403,
            detail=(
                "Only the agent's owner can let more people or agents address "
                "it. You can remove its rules, or restrict it to its owner."
            ),
        )

    dead = [
        f"rule {number}: {why}"
        for number, rule in enumerate(req.policy.rules if req.policy else [], 1)
        if (why := never_allows(rule)) is not None
    ]
    if dead:
        raise HTTPException(
            status_code=422,
            detail="These rules can never let anyone in: " + "; ".join(dead) + ".",
        )
    stored = req.policy.model_dump() if req.policy is not None else None
    await agent_store.update(session, agent_id, addressing_policy=stored)
    if not owner:
        await record_audit_event(
            session,
            tenant_id=require_tenant_id(),
            actor_user_id=user.id,
            action=AuditAction.AGENT_ADDRESSING_CHANGED,
            target_type="agent",
            target_id=agent.id,
            details={
                "agent_name": agent.name,
                "owner_id": agent.owner_id,
                "before": before,
                "after": stored,
            },
        )
    await session.commit()

    logger.info(
        "Updated addressing policy for agent %s (%d rules) by user %s",
        agent.name,
        len(req.policy.rules) if req.policy is not None else 0,
        user.name,
    )

    detail = await assemble_agent_detail(
        session,
        agent=agent,
        visible=readable_by(user.id, is_admin=is_admin),
        agent_store=agent_store,
        room_store=room_store,
        user_store=user_store,
        agent_session_store=protocol.agent_session_store,
        room_role_store=protocol.room_role_store,
        connections=protocol.connections,
    )
    return await _detail_for_caller(session, detail, user, is_admin)


@router.put("/{agent_id}/can-manage-agents")
async def update_can_manage_agents(
    agent_id: str,
    req: UpdateAgentCanManageAgentsRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> GatewayAgentDetail:
    """Turn the agent's "can manage agents" capability on or off.

    With it on, the agent may list its owner's machines and managed agents
    and create managed agents on those machines, acting for its owner. Only
    the agent's owner may change it — not an admin, since the agent then acts
    on the owner's own machines. It has an effect only on a server running
    agent management, where those operations exist.
    """
    agent = await agent_store.get(session, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")
    if not owns(Principal(user.id, is_admin), agent.owner_id):
        raise HTTPException(
            status_code=403,
            detail="Only the agent's owner can change whether it can manage agents.",
        )

    was_enabled = agent.can_manage_agents
    await agent_store.update(session, agent_id, can_manage_agents=req.enabled)
    if req.enabled != was_enabled:
        await record_audit_event(
            session,
            tenant_id=agent.tenant_id,
            actor_user_id=user.id,
            action=(
                AuditAction.AGENT_MANAGEMENT_GRANTED
                if req.enabled
                else AuditAction.AGENT_MANAGEMENT_REVOKED
            ),
            target_type="agent",
            target_id=agent_id,
            details={
                "agent_name": agent.name,
                **escalation_details(
                    owner_id=agent.owner_id,
                    actor_user_id=user.id,
                    acting_agent_id=None,
                ),
            },
        )
    await session.commit()
    await session.refresh(agent)

    logger.info(
        "%s 'can manage agents' for agent %s by its owner %s",
        "Enabled" if req.enabled else "Disabled",
        agent.name,
        user.name,
    )

    detail = await assemble_agent_detail(
        session,
        agent=agent,
        visible=readable_by(user.id, is_admin=is_admin),
        agent_store=agent_store,
        room_store=room_store,
        user_store=user_store,
        agent_session_store=protocol.agent_session_store,
        room_role_store=protocol.room_role_store,
        connections=protocol.connections,
    )
    return await _detail_for_caller(session, detail, user, is_admin)


@router.put("/{agent_id}/manage-agents-templates")
async def update_manage_agents_templates(
    agent_id: str,
    req: UpdateAgentManageAgentsTemplatesRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> GatewayAgentDetail:
    """Limit the agent's "can manage agents" capability to running the saved
    templates listed, or lift the limit with null.

    Limited, the agent may create agents only by running one of these
    templates: not with `create_agent`, not from a document it writes, and it
    may not change a managed agent's definition or machine. Each template must
    be one the owner can read, and saved by a person or shipped with Switch:
    an agent may change the templates it saved, so one of those would not
    limit it. Only the agent's owner may change this.
    """
    agent = await agent_store.get(session, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")
    if agent.owner_id is None or agent.owner_id != user.id:
        raise HTTPException(
            status_code=403,
            detail="Only the agent's owner can change which templates it may run.",
        )
    templates = None if req.templates is None else list(dict.fromkeys(req.templates))
    for template_id in templates or []:
        if is_official(template_id):
            if official_template(template_id) is None:
                raise HTTPException(
                    status_code=422, detail=f"No template with id {template_id}."
                )
            continue
        template = await session.get(Template, template_id)
        if template is None or not can(Principal(user.id, False), "read", template):
            raise HTTPException(
                status_code=422,
                detail=f"No template with id {template_id} that you can see.",
            )
        if template.created_by_agent_id is not None:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Template '{template.name}' was saved by an agent, which "
                    "could change it; save a copy yourself and choose that."
                ),
            )

    await agent_store.update(session, agent_id, manage_agents_templates=templates)
    await session.commit()
    await session.refresh(agent)

    logger.info(
        "Limited 'can manage agents' for agent %s to %s by its owner %s",
        agent.name,
        "no templates (lifted)" if templates is None else f"{len(templates)} templates",
        user.name,
    )

    detail = await assemble_agent_detail(
        session,
        agent=agent,
        visible=readable_by(user.id, is_admin=is_admin),
        agent_store=agent_store,
        room_store=room_store,
        user_store=user_store,
        agent_session_store=protocol.agent_session_store,
        room_role_store=protocol.room_role_store,
        connections=protocol.connections,
    )
    return await _detail_for_caller(session, detail, user, is_admin)


# Declared after the literal GET routes (e.g. /known-types) so those are matched
# first; otherwise this path-parameter route would capture them.
@router.get("/{agent_id}")
async def get_agent_detail(
    agent_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> GatewayAgentDetail:
    agent = await agent_store.get(session, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent not found: {agent_id}")

    detail = await assemble_agent_detail(
        session,
        agent=agent,
        visible=readable_by(user.id, is_admin=is_admin),
        agent_store=agent_store,
        room_store=room_store,
        user_store=user_store,
        agent_session_store=protocol.agent_session_store,
        room_role_store=protocol.room_role_store,
        connections=protocol.connections,
    )
    return await _detail_for_caller(session, detail, user, is_admin)
