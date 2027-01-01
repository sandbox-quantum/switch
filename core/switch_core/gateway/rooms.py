from __future__ import annotations

import asyncio
import json
import logging
from typing import Annotated, Any, Literal, TypedDict, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core import room_admins, room_policy
from switch_core.accounts.transfer import (
    TransferRefused,
    claim_room_ownership,
    kind_refusal,
)
from switch_core.agent_templates import plan_template
from switch_core.authz import Principal, owns
from switch_core.bridges.agent.operations.agent_management import management_port
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.bridges.agent.protocol.agent_detail import (
    agent_default_provider,
    model_summary,
)
from switch_core.bridges.agent.protocol.agent_management import AgentManagementRefused
from switch_core.bridges.collaboration.models import (
    BridgeOperationError,
    ChannelInUse,
    ChannelRetirement,
    ChannelType,
    PrivateChannelBindRefused,
    RetireOutcome,
)
from switch_core.channel_links import channel_deeplink
from switch_core.chats import is_console_chat, people_are_members
from switch_core.clients.client_lifecycle_service import ClientLifecycleService
from switch_core.config import SwitchConfig
from switch_core.content_disposition import UNTRUSTED_FILE_CSP, content_disposition
from switch_core.db.models import Agent, Room, RoomGroup, User, require_tenant_id
from switch_core.db.stores.agent_definition_store import AgentDefinitionStore
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.room_group_store import RoomGroupStore
from switch_core.db.stores.room_store import LINKED_CHANNEL_NAME_KEY, RoomStore
from switch_core.db.stores.template_store import TemplateStore
from switch_core.db.stores.user_store import UserStore
from switch_core.decision.room import (
    AutoRouteRefused,
    AutoRouteState,
    auto_route_from,
    auto_route_state,
    room_agent,
    room_routing_state,
    set_auto_route_fallback,
    set_auto_route_on,
)
from switch_core.decision.settings import DecisionAvailability
from switch_core.feature_flags import skills_enabled
from switch_core.gateway.auth import (
    authorize_room,
    caller_principal,
    decide_room_action,
    ensure_room_action,
    get_current_user,
    get_tenant_is_admin,
    guest_context,
    require_group_filing_or_403,
    require_tenant_admin,
)
from switch_core.gateway.dependencies import (
    current_telemetry,
    get_agent_store,
    get_bridge_store,
    get_client_lifecycle,
    get_collab_lifecycle,
    get_config,
    get_external_user_store,
    get_protocol,
    get_room_group_store,
    get_room_service,
    get_room_store,
    get_room_yaml_service,
    get_session,
    get_session_factory,
    get_template_store,
    get_user_store,
)
from switch_core.gateway.paging import (
    LIST_PAGE_MAX,
    Cursor,
    Limit,
    decode_cursor,
    next_cursor,
    say_next,
)
from switch_core.gateway.routing import get_decision_availability, routing_detail
from switch_core.gateway.schemas import (
    AgentModelSummary,
    BulkArchiveRequest,
    BulkArchiveResponse,
    BulkDeleteRequest,
    BulkDeleteResponse,
    BulkRoomRefusal,
    RoomAdminEntry,
    RoomAgentSettingsRequest,
    RoomAgentsRequest,
    RoomAgentUpdateRequest,
    RoomAutoRoute,
    RoomAutoRouteRequest,
    RoomCreateRequest,
    RoomDeleteResponse,
    RoomDetail,
    RoomFreezeRequest,
    RoomFreezeResult,
    RoomFreezeState,
    RoomObserveRequest,
    RoomPerson,
    RoomRoleCreateRequest,
    RoomRoleDetail,
    RoomRoleUpdateRequest,
    RoomSetGroupRequest,
    RoomSummary,
    RoomUpdateRequest,
    RoomUsersRemoved,
    RoomUsersRequest,
)
from switch_core.gateway.templates import readable_template
from switch_core.private_channel_rooms import notice_poster
from switch_core.providers.registry import (
    offered_provider_ids,
    with_new_agent_auto_mode,
)
from switch_core.quotas import QuotaExceeded
from switch_core.room_agent_settings import RoomAgentSettings
from switch_core.room_invites import (
    InviteRefused,
    invitable_agent_ids,
    require_user_may_add_to_new_room,
    require_user_may_invite,
    with_subagents,
)
from switch_core.room_moderation import (
    ModerationConflict,
    ModerationTargetNotFound,
    RoomFreeze,
)
from switch_core.room_policy import (
    FIXED_MEMBERSHIP,
    RoomAction,
    RoomCaller,
    is_room_owner,
)
from switch_core.room_read_only import read_only_state
from switch_core.room_service import (
    MembershipFixed,
    RoleSpec,
    RoomAgentsFull,
    RoomCreateConfig,
    RoomService,
    names_the_owner,
    require_membership_changeable_from_outside,
    require_room_agents_fit,
)
from switch_core.rooms_yaml import (
    GroupProvisionResult,
    GroupSpec,
    PluginRun,
    ProvisionResult,
    RoomReader,
    RoomYamlService,
    check_room_setup,
    room_specs_of,
    template_json_schema,
)
from switch_core.telemetry import emit_after_commit
from switch_core.telemetry.milestones import making_from_template
from switch_core.telemetry.templates import report_template_run
from switch_core.template_installs import record_install, vouched_source
from switch_core.template_runs import (
    LISTEN_TIMEOUT_SECONDS,
    AgentsNotCreated,
    ConnectionPlan,
    NewAgentPlan,
    RunUndone,
    TemplateAgents,
    one_buddy_per_person,
    opening_rooms_as_made,
    room_ids_of,
)
from switch_core.template_v2 import is_v2_text

logger = logging.getLogger(__name__)

router = APIRouter()
auto_route_router = APIRouter()


def _refuse_fixed_membership(room: Room) -> None:
    """409 for a direct or group conversation, whose agents and people these
    routes don't change (`require_membership_changeable_from_outside`)."""
    try:
        require_membership_changeable_from_outside(room)
    except MembershipFixed as e:
        raise HTTPException(status_code=409, detail=str(e)) from e


async def _require_room_released(
    session: AsyncSession,
    room_store: RoomStore,
    room_id: str,
    principal: Principal,
    action: RoomAction,
) -> Room:
    """`authorize_room`, then end the read's transaction.

    For a route that goes on to call `RoomService` or `RoomYamlService`, which
    open sessions of their own and may call Matrix or a messaging platform.
    Holding this read's connection while waiting for another from the same
    pool is how the pool runs dry under load: every connection held by a
    request that is waiting for one more. The room stays readable after the
    commit (`expire_on_commit=False`).
    """
    room = await authorize_room(session, room_store, room_id, principal, action)
    await session.commit()
    return room


async def _require_member_change(
    session: AsyncSession,
    room_store: RoomStore,
    room_id: str,
    principal: Principal,
    action: RoomAction,
    *,
    owns_target: bool,
) -> Room:
    """`_require_room_released` for adding or removing a room's agents and
    people: 409 for a direct or group conversation before the policy is
    asked, so its refusal says that rather than who may change members."""
    room = await authorize_room(session, room_store, room_id, principal, "read")
    _refuse_fixed_membership(room)
    await ensure_room_action(
        session, room_store, room, principal, action, owns_target=owns_target
    )
    await session.commit()
    return room


async def _external_channel_url(room: Room) -> str | None:
    """The room's channel deeplink (`channel_links.channel_deeplink`); None,
    without asking any bridge, for a room on none."""
    if not room.bridge_id or not room.external_channel_id:
        return None
    return await channel_deeplink(get_collab_lifecycle(), room)


def _channel_on_delete(room: Room, bridge_type: str | None) -> ChannelRetirement | None:
    """What deleting the room will do to its platform channel, as the
    platform's adapter declares it. None when the room has no channel, or its
    platform is not one this build ships."""
    if not room.external_channel_id or bridge_type is None:
        return None
    if room.channel_type == "direct":
        return "kept"
    adapter_cls = get_collab_lifecycle().adapter_class(bridge_type)
    if adapter_cls is None:
        return None
    return adapter_cls.channel_on_delete


async def _build_room_detail(
    session: AsyncSession,
    room: Room,
    room_store: RoomStore,
    bridge_store: CollaborationBridgeStore,
    external_user_store: ExternalUserStore,
    protocol: AgentCore,
    principal: Principal,
    decisions: DecisionAvailability,
) -> RoomDetail:
    agent_ids = await room_store.get_agent_ids(session, room.id)
    client_ids = await room_store.get_client_ids(session, room.id)
    statuses = await protocol.get_agent_statuses_by_ids_in_session(
        session, room.id, agent_ids
    )

    bridge_display_name: str | None = None
    bridge_type: str | None = None
    connected_names: list[str] = []
    if room.bridge_id:
        bridge = await bridge_store.get(session, room.bridge_id)
        if bridge:
            bridge_display_name = bridge.display_name
            bridge_type = bridge.type
        ext_users = await external_user_store.get_by_bridge(session, room.bridge_id)
        ext_client_to_name = {eu.client_id: eu.external_username for eu in ext_users}
        connected_names = sorted(
            ext_client_to_name[cid] for cid in client_ids if cid in ext_client_to_name
        )
    if people_are_members(room):
        # A Console chat's people are its members, not accounts on an app.
        members = await room_store.member_users_by_room(session, [room.id])
        connected_names = [name for _, name in members.get(room.id, [])]

    name = room.name
    if bridge_display_name and name.startswith(f"{bridge_display_name}: "):
        name = name[len(bridge_display_name) + 2 :]

    group_name: str | None = None
    if room.group_id:
        group = await session.get(RoomGroup, room.group_id)
        if group:
            group_name = group.name

    roles = await _list_room_role_details(session, room.id, protocol)
    agent_room_settings = await room_store.agent_settings_in_room(session, room.id)
    join_event_listeners = await room_store.get_join_event_listeners(session, room.id)
    owner = await session.get(User, room.owner_id) if room.owner_id else None
    where = await room_admins.standing(session, room_store, room.id, principal.id)
    takes_part = where.in_room
    in_person = (
        takes_part
        and principal.id is not None
        and bool(await room_store.person_room_ids(session, principal.id, [room.id]))
    )
    admins = await room_admins.list_admins(session, room_store, room.id)
    admin_names = await UserStore().names_by_id(session, {a.user_id for a in admins})
    flags = _room_flags(
        principal, room, in_room=takes_part, room_admin=where.room_admin
    )
    candidates: list[RoomPerson] = []
    if flags["can_manage_admins"]:
        taken = {a.user_id for a in admins} | {room.owner_id}
        candidates = [
            RoomPerson(user_id=uid, name=name)
            for uid, name in await room_store.people_in_room(session, room.id)
            if uid not in taken
        ]
    agent_settings_fields, agent_settings_models = await _agent_settings_metadata(
        session,
        room,
        agent_ids,
        RoomCaller(principal, in_room=takes_part, room_admin=where.room_admin),
    )
    routing = await room_routing_state(session, decisions, room)
    auto_route = _auto_route_detail(auto_route_from(routing))
    # Not held across the deeplink, which can ask the platform on a cache miss.
    await session.commit()
    external_channel_url = await _external_channel_url(room)

    return RoomDetail(
        id=room.id,
        name=name,
        description=room.description,
        channel_type=room.channel_type,
        admin_mode=room.admin_mode,
        agent_count=len(agent_ids),
        connected_user_count=len(connected_names),
        connected_user_names=connected_names,
        bridge_id=room.bridge_id,
        bridge_display_name=bridge_display_name,
        bridge_type=bridge_type,
        external_channel_url=external_channel_url,
        group_id=room.group_id,
        group_name=group_name,
        owner_id=room.owner_id,
        owner_name=owner.name if owner else None,
        read_visibility=room.read_visibility,
        write_visibility=room.write_visibility,
        created_at=str(room.created_at),
        archived=room.archived_at is not None,
        frozen=room.frozen_at is not None,
        viewer_is_member=in_person,
        viewer_is_room_admin=where.room_admin,
        room_admins=[
            RoomAdminEntry(
                user_id=a.user_id,
                name=admin_names.get(a.user_id),
                granted_by=a.granted_by,
                granted_at=str(a.granted_at),
            )
            for a in admins
        ],
        is_console_chat=is_console_chat(room),
        people_are_members=people_are_members(room),
        transport_room_id=room.transport_room_id,
        matrix_room_id=room.transport_room_id,
        external_channel_id=room.external_channel_id,
        instructions=room.instructions,
        observe_config=room.observe_config,
        agent_ids=agent_ids,
        agent_statuses={
            aid: statuses[aid].value for aid in agent_ids if aid in statuses
        },
        agent_room_settings=agent_room_settings,
        can_attach_skills=(
            # A frozen or archived room's skills don't change (the attach
            # refuses), whoever asks.
            read_only_state(room) is None
            and room_policy.allows(
                RoomCaller(principal, in_room=takes_part, room_admin=where.room_admin),
                room,
                "skills",
            )
            if skills_enabled(protocol.config.feature_flags)
            else None
        ),
        agent_settings_editable=list(agent_settings_fields),
        agent_settings_fields=agent_settings_fields,
        agent_settings_models=agent_settings_models,
        roles=roles,
        join_event_listeners=join_event_listeners,
        archived_at=str(room.archived_at) if room.archived_at else None,
        freeze=(
            RoomFreezeState(
                frozen_at=str(room.frozen_at),
                frozen_by=room.frozen_by if principal.is_admin else None,
                reason=room.frozen_reason if principal.is_admin else None,
            )
            if room.frozen_at is not None
            else None
        ),
        channel_on_delete=_channel_on_delete(room, bridge_type),
        linked_channel_name=(
            (room.metadata_ or {}).get(LINKED_CHANNEL_NAME_KEY)
            if room.external_channel_id
            else None
        ),
        room_admin_candidates=candidates,
        **flags,
        auto_route=auto_route,
        routing=routing_detail(routing),
    )


async def _agent_settings_metadata(
    session: AsyncSession, room: Room, agent_ids: list[str], caller: RoomCaller
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[AgentModelSummary]]]:
    """The room's agents whose settings for the room `caller` may change
    (managed agents Switch runs on a machine, plus direct agents that advertise
    selectable models, where the room policy lets the caller), along with
    advanced-setting fields and advertised model catalogs."""
    if not agent_ids:
        return {}, {}
    port = management_port()
    managed_providers = (
        await AgentDefinitionStore().providers_of(
            session, require_tenant_id(), agent_ids
        )
        if port is not None
        else {}
    )
    agents = await AgentStore().get_many(session, agent_ids)
    agents_by_id = {agent.id: agent for agent in agents}
    direct_ids = [aid for aid in agent_ids if aid not in managed_providers]
    raw_models = await AgentStore().models_by_agent(session, direct_ids)
    agent_settings_models: dict[str, list[AgentModelSummary]] = {}
    for aid in direct_ids:
        models = raw_models.get(aid)
        agent = agents_by_id.get(aid)
        if models and agent is not None:
            default_provider = agent_default_provider(agent)
            agent_settings_models[aid] = [
                model_summary(m, default_provider=default_provider) for m in models
            ]

    agent_settings_fields: dict[str, list[dict[str, Any]]] = {}
    for aid in agent_ids:
        agent = agents_by_id.get(aid)
        if agent is None:
            continue
        can_edit = room_policy.allows(
            caller,
            room,
            "agent_settings",
            owns_target=owns(caller.principal, agent.owner_id),
        )
        if not can_edit:
            continue
        if aid in managed_providers and port is not None:
            agent_settings_fields[aid] = port.room_settings_fields(
                managed_providers[aid]
            )
        elif aid in agent_settings_models:
            agent_settings_fields[aid] = []

    return agent_settings_fields, agent_settings_models


class _RoomFlags(TypedDict):
    can_write: bool
    can_manage: bool
    can_archive: bool
    can_manage_admins: bool
    can_attach: bool
    can_invite_agents: bool
    can_add_people: bool
    can_remove_members: bool
    can_change_members: bool
    can_unlink: bool
    can_transfer: bool
    can_claim_ownership: bool


def _room_flags(
    principal: Principal, room: Room, *, in_room: bool, room_admin: bool
) -> _RoomFlags:
    """The `RoomSummary` permission flags: the room policy's answers for
    `principal`, who is or is not in the room, and is or is not one of its
    room admins."""
    caller = RoomCaller(principal, in_room=in_room, room_admin=room_admin)

    def may(action: RoomAction) -> bool:
        return room_policy.allows(caller, room, action)

    return {
        "can_write": may("configure"),
        "can_manage": may("delete"),
        "can_archive": may("archive"),
        "can_manage_admins": may("manage_admins"),
        "can_attach": may("attach"),
        "can_invite_agents": may("add_agent"),
        "can_add_people": may("add_person"),
        "can_remove_members": may("remove_member"),
        "can_change_members": may("remove_member"),
        "can_unlink": may("unlink"),
        "can_transfer": _can_transfer(principal, room),
        "can_claim_ownership": _can_claim_ownership(principal, room),
    }


def _can_transfer(principal: Principal, room: Room) -> bool:
    """Whether `principal` may hand `room` to another member, as
    `POST /ownership/transfer` decides it."""
    return is_room_owner(principal, room) and kind_refusal(room) is None


def _can_claim_ownership(principal: Principal, room: Room) -> bool:
    """Whether `principal` may claim `room` while it has no owner, as
    `POST /rooms/{id}/claim-ownership` decides it."""
    return (
        principal.is_admin
        and principal.id is not None
        and room.owner_id is None
        and kind_refusal(room) is None
    )


def _auto_route_detail(state: AutoRouteState) -> RoomAutoRoute:
    return RoomAutoRoute(
        on=state.on,
        available=state.available,
        reason=state.reason,
        fallback_agent=state.fallback_agent,
        fallback_agent_name=state.fallback_agent_name,
        assigned_agent=state.assigned_agent,
        assigned_agent_name=state.assigned_agent_name,
    )


async def _list_room_role_details(
    session: AsyncSession, room_id: str, protocol: AgentCore
) -> list[RoomRoleDetail]:
    """List a room's roles with their live holder agent names (empty if free).

    A shared (non-exclusive) role may have several concurrent holders.
    """
    store = protocol.room_role_store
    roles = await store.list_roles(session, room_id)
    holders = await store.live_holders_for_room(
        session, room_id, protocol.connections.live_connection_ids()
    )
    holder_names: dict[str, str] = {}
    for holder_id in {h for ids in holders.values() for h in ids}:
        holder = await protocol.agent_store.get(session, holder_id)
        if holder is not None:
            holder_names[holder_id] = holder.name
    details: list[RoomRoleDetail] = []
    for r in roles:
        details.append(
            RoomRoleDetail(
                name=r.name,
                instructions=r.instructions,
                exclusive=r.exclusive,
                held_by=[
                    holder_names[h] for h in holders.get(r.id, []) if h in holder_names
                ],
            )
        )
    return details


def _validate_create(req: RoomCreateRequest) -> None:
    valid_internal = ("channel_public", "channel_private")
    valid_bridge_create = ("channel_public", "channel_private", "direct")

    if not req.bridge_id:
        if req.channel_type and req.channel_type not in valid_internal:
            raise HTTPException(
                status_code=400,
                detail=f"Internal rooms must be one of {valid_internal}",
            )
        n = len(req.agent_ids or req.agent_names or [])
        if n < 1:
            raise HTTPException(
                status_code=400,
                detail="Internal rooms require at least one agent",
            )
    else:
        if not req.external_channel_id:
            if not req.channel_type or req.channel_type not in valid_bridge_create:
                raise HTTPException(
                    status_code=400,
                    detail=f"Creating a new bridge channel requires channel_type {valid_bridge_create}",
                )


@router.get("")
async def list_rooms(
    session: Annotated[AsyncSession, Depends(get_session)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    room_group_store: Annotated[RoomGroupStore, Depends(get_room_group_store)],
    bridge_store: Annotated[CollaborationBridgeStore, Depends(get_bridge_store)],
    user_store: Annotated[UserStore, Depends(get_user_store)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    response: Response,
    search: Annotated[str | None, Query()] = None,
    include_archived: Annotated[bool, Query()] = False,
    limit: Limit = LIST_PAGE_MAX,
    cursor: Cursor = None,
) -> list[RoomSummary]:
    """The rooms the caller may read, oldest first, a page at a time
    (`gateway/paging.py`)."""
    rooms, next_page = next_cursor(
        await room_store.page_readable(
            session,
            caller_principal(user, is_admin),
            include_archived=include_archived,
            search=search,
            after=decode_cursor(cursor, by_time=True) if cursor else None,
            limit=limit,
        ),
        limit,
        lambda room: (room.created_at, room.id),
        what="rooms",
        cursor=cursor,
    )
    say_next(response, next_page)

    group_names = {g.id: g.name for g in await room_group_store.get_all(session)}

    bridge_ids = {r.bridge_id for r in rooms if r.bridge_id}
    bridges = {b.id: b for b in await bridge_store.get_many(session, bridge_ids)}

    owner_names = await user_store.names_by_id(
        session, {r.owner_id for r in rooms if r.owner_id}
    )
    room_ids = [room.id for room in rooms]
    agent_ids_by_room = await room_store.agent_ids_by_room(session, room_ids)
    external_names_by_room = await room_store.external_user_names_by_room(
        session, room_ids, bridge_ids
    )
    involved = await room_store.involved_room_ids(session, user.id, room_ids)
    present = await room_store.person_room_ids(session, user.id, list(involved))
    administered = await room_store.admin_room_ids(session, user.id, list(involved))
    chat_members = await room_store.member_users_by_room(
        session, [room.id for room in rooms if people_are_members(room)]
    )
    last_message_at = await room_store.last_message_at(session, room_ids)
    # Not held across the deeplinks, which can ask the platform on a cache miss.
    await session.commit()

    principal = caller_principal(user, is_admin)
    summaries = []
    for room in rooms:
        if people_are_members(room):
            # A Console chat's people are its members, not accounts on an app.
            connected_names = [name for _, name in chat_members.get(room.id, [])]
        else:
            connected_names = external_names_by_room.get(room.id, [])
        bridge = bridges.get(room.bridge_id) if room.bridge_id else None
        bridge_display_name = bridge.display_name if bridge else None
        name = room.name
        if bridge_display_name and name.startswith(f"{bridge_display_name}: "):
            name = name[len(bridge_display_name) + 2 :]
        summaries.append(
            RoomSummary(
                id=room.id,
                name=name,
                description=room.description,
                channel_type=room.channel_type,
                admin_mode=room.admin_mode,
                agent_count=len(agent_ids_by_room.get(room.id, [])),
                connected_user_count=len(connected_names),
                connected_user_names=connected_names,
                bridge_id=room.bridge_id,
                bridge_display_name=bridge_display_name,
                bridge_type=bridge.type if bridge else None,
                external_channel_url=await _external_channel_url(room),
                group_id=room.group_id,
                group_name=group_names.get(room.group_id) if room.group_id else None,
                owner_id=room.owner_id,
                owner_name=owner_names.get(room.owner_id) if room.owner_id else None,
                read_visibility=room.read_visibility,
                write_visibility=room.write_visibility,
                created_at=str(room.created_at),
                last_message_at=(
                    last_message_at[room.id].isoformat()
                    if room.id in last_message_at
                    else None
                ),
                archived=room.archived_at is not None,
                frozen=room.frozen_at is not None,
                viewer_is_member=room.id in present,
                viewer_is_room_admin=room.id in administered,
                is_console_chat=is_console_chat(room),
                people_are_members=people_are_members(room),
                **_room_flags(
                    principal,
                    room,
                    in_room=room.id in involved,
                    room_admin=room.id in administered,
                ),
            )
        )

    return summaries


@router.post("", status_code=201)
async def create_room(
    req: RoomCreateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_service: Annotated[RoomService, Depends(get_room_service)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    bridge_store: Annotated[CollaborationBridgeStore, Depends(get_bridge_store)],
    external_user_store: Annotated[ExternalUserStore, Depends(get_external_user_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
) -> RoomDetail:
    _validate_create(req)
    if req.group_id is not None:
        require_group_filing_or_403(is_admin)
    # The creator owns the new room, so is in it; the invite rule still asks
    # whether they may address each agent they put in (`room_invites`).
    named = await agent_store.get_many(session, req.agent_ids or [])
    if req.agent_names:
        named += await agent_store.get_by_names(session, req.agent_names)
    targets = await with_subagents(
        session, agent_store, named, req.include_subagents_for
    )
    try:
        await require_user_may_add_to_new_room(
            session,
            external_user_store,
            targets=targets,
            user_id=user.id,
            group_id=req.group_id,
        )
    except InviteRefused as refused:
        raise HTTPException(status_code=403, detail=str(refused)) from refused
    await session.commit()
    config = RoomCreateConfig(
        name=req.name,
        description=req.description,
        instructions=req.instructions,
        channel_type=cast(ChannelType, req.channel_type) if req.channel_type else None,
        agent_ids=req.agent_ids,
        agent_names=req.agent_names,
        include_subagents_for=req.include_subagents_for,
        join_event_listeners=req.join_event_listeners,
        user_names=req.user_names,
        bridge_id=req.bridge_id,
        internal_only=req.internal_only,
        external_channel_id=req.external_channel_id,
        group_id=req.group_id,
        created_by=user.id,
        owner_id=user.id,
        acting_user_id=user.id,
        acting_is_admin=is_admin,
        acting_is_operator=user.role == "admin",
        read_visibility=req.read_visibility,
        roles=([RoleSpec(**r.model_dump()) for r in req.roles] if req.roles else None),
    )
    try:
        result = await room_service.create_room(config)
    except ChannelInUse as e:
        # The channel is someone else's room's: not a malformed request, a
        # conflict with what exists.
        raise HTTPException(status_code=409, detail=str(e)) from e
    except PrivateChannelBindRefused as e:
        raise HTTPException(status_code=403, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except BridgeOperationError as e:
        # The platform refused to provision the channel and said why. Its
        # wording names the permission to grant or the value to change, and
        # the operator who clicked the button is the only one who can act on
        # it — so it goes back to them rather than into the log alone.
        raise HTTPException(status_code=502, detail=str(e)) from e
    fresh = await room_store.get(session, result.room.id)
    if fresh is None:
        raise HTTPException(status_code=500, detail="Room missing after create")
    return await _build_room_detail(
        session,
        fresh,
        room_store,
        bridge_store,
        external_user_store,
        protocol,
        caller_principal(user, is_admin),
        decisions,
    )


@router.post("/from-yaml", status_code=201)
async def create_room_from_yaml(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    rooms_yaml: Annotated[RoomYamlService, Depends(get_room_yaml_service)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> ProvisionResult | GroupProvisionResult:
    """Provision a room, or a group of rooms, from a YAML spec.

    The document shape picks the result: a ``room:`` document makes one room
    (``ProvisionResult``); a ``group:`` + ``rooms:`` document makes a room
    group with its rooms and links (``GroupProvisionResult``).

    Two content types are accepted:

    * **Raw YAML** (``text/yaml``, ``text/plain``, or any non-JSON type): the
      body is the template text.  Only defaults-only templates work here
      (no way to pass inputs).
    * **JSON** (``application/json``): ``{"yaml": "<template text>",
      "inputs": {...}, "template_name": "..."}`` where ``inputs`` supplies
      values for declared ``params:`` and ``template_name`` is what the run is
      listed under in Recently used (the document's own name when absent).
    """
    content_type = request.headers.get("content-type", "")
    try:
        if "application/json" in content_type:
            payload = json.loads(await request.body())
            if not isinstance(payload, dict) or "yaml" not in payload:
                raise ValueError("JSON body must have a 'yaml' key")
            text = payload["yaml"]
            if not isinstance(text, str):
                raise ValueError("'yaml' must be a string")
            inputs = payload.get("inputs")
            template_name = payload.get("template_name")
            if template_name is not None and not isinstance(template_name, str):
                raise ValueError("'template_name' must be a string")
        else:
            text = (await request.body()).decode("utf-8")
            inputs = None
            template_name = None
        reader = RoomReader(caller_principal(user, is_admin))
        inputs = await rooms_yaml.resolve_defaults(text, inputs, reader=reader)
        builtins = await rooms_yaml.builtins_for(
            user_id=user.id, name=user.name, email=user.email, text=text, inputs=inputs
        )
        parsed = await rooms_yaml.read_template(text, inputs=inputs, builtins=builtins)
        await rooms_yaml.check_entity_params(parsed, reader=reader)
        await rooms_yaml.check_bridges(parsed, creator=builtins["$creator"])
        check_room_setup(room_specs_of(parsed), kickoff=parsed.kickoff, plugin_run=None)
        await rooms_yaml.check_invites(parsed, user_id=user.id, agent_id=None)
        if isinstance(parsed.spec, GroupSpec):
            return await rooms_yaml.provision_group(
                parsed.spec,
                user_id=user.id,
                is_admin=is_admin,
                is_operator=user.role == "admin",
                creator_name=builtins["$creator"],
                template_name=template_name or parsed.spec.group.name,
            )
        return await rooms_yaml.provision(
            parsed.spec,
            kickoff=parsed.kickoff,
            user_id=user.id,
            is_admin=is_admin,
            is_operator=user.role == "admin",
            creator_name=builtins["$creator"],
            template_name=template_name or parsed.spec.name,
        )
    except ChannelInUse as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e
    except BridgeOperationError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e


class TemplateConnectionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service: str
    access: Literal["read", "write"] | None = None
    repos: list[str] = Field(default_factory=list)


class TemplateAgentBody(BaseModel):
    """One agent a template run creates, resolved by the client."""

    model_config = ConfigDict(extra="forbid")
    slot: str
    name: str
    description: str
    display_name: str | None
    instructions: str
    provider: str
    machine: str
    model: str | None
    advanced_config: dict[str, Any]
    isolation: Literal["shared", "isolated"]
    # Older Consoles do not send it; the agent then gets its provider's
    # default for a new agent (`_auto_mode_from_provider`). The False here
    # only stands in for an unknown provider, which the run refuses.
    auto_mode: bool = False
    auto_approve: bool
    directory: str | None
    addressing: Literal["owner", "owner-agents", "anyone"]
    # Older Consoles do not send it.
    can_manage_agents: bool = False
    connections: list[TemplateConnectionBody]

    @model_validator(mode="before")
    @classmethod
    def _auto_mode_from_provider(cls, data: Any) -> Any:
        return with_new_agent_auto_mode(data)

    def plan(self) -> NewAgentPlan:
        return NewAgentPlan(
            slot=self.slot,
            name=self.name,
            description=self.description,
            display_name=self.display_name,
            icon_url=None,
            instructions=self.instructions,
            provider=self.provider,
            machine=self.machine,
            model=self.model,
            advanced_config=self.advanced_config,
            isolation=self.isolation,
            auto_mode=self.auto_mode,
            auto_approve=self.auto_approve,
            directory=self.directory,
            addressing=self.addressing,
            can_manage_agents=self.can_manage_agents,
            connections=[
                ConnectionPlan(c.service, c.access, list(c.repos))
                for c in self.connections
            ],
        )


class TemplateRunBody(BaseModel):
    """A template run: the agents it creates, then the room half (``yaml``,
    naming them by name; null for a template with no room)."""

    model_config = ConfigDict(extra="forbid")
    agents: list[TemplateAgentBody]
    yaml: str | None
    inputs: dict[str, Any] | None = None
    template_name: str


def refused_run(error: AgentsNotCreated | RunUndone) -> JSONResponse:
    content: dict[str, Any] = {"detail": str(error), "code": error.reason}
    if isinstance(error, AgentsNotCreated):
        content["problems"] = [p.as_dict() for p in error.problems]
    else:
        content["left_behind"] = error.left_behind
    return JSONResponse(status_code=409, content=content)


@router.post("/from-template", status_code=201, response_model=None)
async def run_template_with_agents(
    body: TemplateRunBody,
    rooms_yaml: Annotated[RoomYamlService, Depends(get_room_yaml_service)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> dict[str, Any] | JSONResponse:
    """Run a template that creates agents: the agents first, as managed
    agents of the caller on their own machines, then its rooms.

    Everything is checked before anything is created: each machine can take
    its agent now, each name is free, each connection is the caller's to
    grant, and the room half parses. A refusal is 409 with ``code``
    ``agents_not_created`` and ``problems``, each ``{slot, code, message}``.
    When the rooms fail after the agents were created, the agents are deleted
    again: 409 with ``code`` ``run_undone`` and ``left_behind`` naming any
    that could not be. A room half that is wrong is 400, as from-yaml.

    Returns ``{created_agents: [{slot, agent_id, name, machine, listening}],
    room}``, ``room`` being what from-yaml returns, or null with no room
    half. ``listening`` is false for an agent that was not taking events
    before the rooms were made: the kickoff may not have reached it.
    """
    return await run_as_person(
        rooms_yaml,
        protocol,
        user,
        is_admin,
        plans=[agent.plan() for agent in body.agents],
        document=body.yaml,
        inputs=body.inputs,
        template_name=body.template_name,
        room_addressing={},
        plugin_run=None,
    )


class TemplateDocumentRunBody(BaseModel):
    """A whole template run from its document: the server works out the
    agents and rooms from the document and the inputs."""

    model_config = ConfigDict(extra="forbid")
    template: str
    inputs: dict[str, Any] | None = None
    # Existing agents standing in for slots that allow it: {slot: agent name}.
    filled: dict[str, str] = Field(default_factory=dict)
    template_name: str
    # The template the document is, by id, when it is one. The run is
    # recorded as that template's install only when the document is exactly
    # the template's; a Switch Console that does not send it still has a run
    # of an official template recognised by its document.
    template_id: str | None = None


@router.post("/from-template-document", status_code=201, response_model=None)
async def run_template_document(
    body: TemplateDocumentRunBody,
    rooms_yaml: Annotated[RoomYamlService, Depends(get_room_yaml_service)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    session: Annotated[AsyncSession, Depends(get_session)],
    template_store: Annotated[TemplateStore, Depends(get_template_store)],
    config: Annotated[SwitchConfig, Depends(get_config)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> dict[str, Any] | JSONResponse:
    """Run a template from its document, the way ``run_template`` does for an
    agent: the server resolves the agents (their machine and provider among
    the caller's machines), checks everything, creates the agents, then the
    rooms. For a ``version: 2`` document, whose conditions and references
    only the server resolves. Answers as ``from-template``.

    The agents a run of a known template creates are recorded as its
    install (``template_installs``), so a later revision can update them.
    A run of switch-buddy's template by someone who already has a
    switch-buddy in the workspace is refused: 409 ``agents_not_created`` with
    the problem ``buddy_exists``, naming it (``one_buddy_per_person``).
    A successful run of a template named by ``template_id``, with that
    template's own document, is counted for the catalogue here, for the
    caller, so the run Switch Console reports after it is not counted again
    (``record_template_run``). A document that is not the named template's
    counts only through that report, which is believed once in a while.
    """
    loaded = (
        await readable_template(
            body.template_id, session, template_store, user, is_admin
        )
        if body.template_id is not None
        else None
    )
    source = vouched_source(body.template, loaded)
    inputs = body.inputs or {}
    try:
        if is_v2_text(body.template):
            inputs = (
                await rooms_yaml.resolve_defaults(
                    body.template,
                    inputs,
                    reader=RoomReader(caller_principal(user, is_admin)),
                )
                or {}
            )
        builtins = await rooms_yaml.builtins_for(
            user_id=user.id,
            name=user.name,
            email=user.email,
            text=body.template,
            inputs=inputs,
        )
        port = management_port()
        machines = (
            await port.list_machines(require_tenant_id(), user.id)
            if port is not None
            else None
        )
        plan = await asyncio.to_thread(
            plan_template,
            body.template,
            body.filled,
            inputs,
            builtins=builtins,
            machines=machines,
            providers=offered_provider_ids(config.feature_flags),
        )
    except AgentsNotCreated as error:
        return refused_run(error)
    except ChannelInUse as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    template_id = None if source is None else source.template_id
    try:
        async with one_buddy_per_person(
            protocol.session_factory,
            require_tenant_id(),
            user.id,
            template_id,
            plan.new_agents,
        ):
            with making_from_template(template_id):
                result = await run_as_person(
                    rooms_yaml,
                    protocol,
                    user,
                    is_admin,
                    plans=plan.new_agents,
                    document=plan.document,
                    inputs=plan.inputs or None,
                    template_name=body.template_name,
                    room_addressing=plan.room_addressing,
                    plugin_run=None,
                )
            if source is not None and isinstance(result, dict):
                await record_install(
                    protocol.session_factory,
                    require_tenant_id(),
                    owner_id=user.id,
                    source=source,
                    document=body.template,
                    inputs=inputs,
                    builtins=builtins,
                    plans=plan.new_agents,
                    created=result["created_agents"],
                    telemetry=protocol.telemetry,
                    created_by_kind="user",
                )
    except AgentsNotCreated as error:
        return refused_run(error)
    if isinstance(result, dict):
        report_template_run(
            protocol.telemetry,
            template_id=None if source is None else source.template_id,
            run_by_kind="user",
            result=result,
        )
    if source is not None and loaded is not None and isinstance(result, dict):
        await _count_run(session, template_store, loaded.id, user.id)
    return result


async def _count_run(
    session: AsyncSession, store: TemplateStore, template_id: str, user_id: str
) -> None:
    """Count a run that has already made its agents and rooms. A failure here
    is not the run's, so it is logged rather than answered as one: the run's
    agents and rooms exist, and the report Switch Console sends next counts
    the run instead, since nothing was counted for the caller."""
    try:
        await store.record_run(session, template_id, run_by=user_id)
        await session.commit()
    except Exception:
        await session.rollback()
        logger.exception("Could not count a run of template %s", template_id)


async def run_as_person(
    rooms_yaml: RoomYamlService,
    protocol: AgentCore,
    user: User,
    is_admin: bool,
    *,
    plans: list[NewAgentPlan],
    document: str | None,
    inputs: dict[str, Any] | None,
    template_name: str,
    room_addressing: dict[str, list[str]],
    plugin_run: PluginRun | None,
) -> dict[str, Any] | JSONResponse:
    """Check everything, create the agents, then the rooms, as `user`; undo
    the agents when the rooms fail. `plugin_run` is the plug-in whose action
    this is, None for any other template."""
    tenant_id = require_tenant_id()
    creator = TemplateAgents(
        protocol=protocol,
        management=management_port(),
        broker=protocol.service_broker,
        listen_timeout=LISTEN_TIMEOUT_SECONDS,
    )
    try:
        parsed = None
        builtins: dict[str, str] = {}
        if document is not None:
            reader = RoomReader(caller_principal(user, is_admin))
            inputs = await rooms_yaml.resolve_defaults(document, inputs, reader=reader)
            builtins = await rooms_yaml.builtins_for(
                user_id=user.id,
                name=user.name,
                email=user.email,
                text=document,
                inputs=inputs,
            )
            parsed = await rooms_yaml.read_template(
                document, inputs=inputs, builtins=builtins
            )
            await rooms_yaml.check_entity_params(parsed, reader=reader)
            await rooms_yaml.check_bridges(parsed, creator=builtins["$creator"])
            check_room_setup(
                room_specs_of(parsed), kickoff=parsed.kickoff, plugin_run=plugin_run
            )
        checked = await creator.check(tenant_id, user.id, plans)
        if parsed is not None:
            await rooms_yaml.check_invites(parsed, user_id=user.id, agent_id=None)
        created = await creator.create(tenant_id, user.id, checked)
        room: ProvisionResult | GroupProvisionResult | None = None
        room_made = opening_rooms_as_made(creator, tenant_id, created, room_addressing)
        if parsed is not None:
            try:
                if isinstance(parsed.spec, GroupSpec):
                    room = await rooms_yaml.provision_group(
                        parsed.spec,
                        user_id=user.id,
                        is_admin=is_admin,
                        is_operator=user.role == "admin",
                        creator_name=builtins["$creator"],
                        template_name=template_name,
                        on_room_made=room_made,
                        plugin_run=plugin_run,
                    )
                else:
                    room = await rooms_yaml.provision(
                        parsed.spec,
                        kickoff=parsed.kickoff,
                        user_id=user.id,
                        is_admin=is_admin,
                        is_operator=user.role == "admin",
                        creator_name=builtins["$creator"],
                        template_name=template_name,
                        on_room_made=room_made,
                        plugin_run=plugin_run,
                    )
                if room_addressing:
                    await creator.open_to_rooms(
                        tenant_id,
                        created,
                        room_addressing,
                        room_ids_of(room.model_dump()),
                    )
            except Exception as error:
                if not created:
                    raise
                raise await creator.undone(
                    created, f"the rooms could not be created: {error}"
                ) from error
    except (AgentsNotCreated, RunUndone) as error:
        return refused_run(error)
    except ChannelInUse as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e
    except BridgeOperationError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    return {
        "created_agents": [
            {
                "slot": agent.slot,
                "agent_id": agent.agent_id,
                "name": agent.name,
                "machine": agent.machine,
                "listening": agent.listening,
            }
            for agent in created
        ],
        "room": None if room is None else room.model_dump(),
    }


class RoomAgentCandidates(BaseModel):
    agent_ids: list[str]


@router.get("/agent-candidates")
async def room_agent_candidates(
    session: Annotated[AsyncSession, Depends(get_session)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    external_user_store: Annotated[ExternalUserStore, Depends(get_external_user_store)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    room_id: str | None = None,
) -> RoomAgentCandidates:
    """The agents the caller may bring in: into `room_id`, less those already
    in it, or into a new room when it is absent. The invite rule decides
    (`room_invites`), so a picker built from this never offers an agent the
    invite would refuse. A room the caller cannot see is 404; one they are not
    in, or a direct or group conversation, offers none."""
    room = None
    if room_id is not None:
        room = await authorize_room(
            session, room_store, room_id, caller_principal(user, is_admin), "read"
        )
        if room.channel_type in FIXED_MEMBERSHIP:
            return RoomAgentCandidates(agent_ids=[])
    agents = await agent_store.get_in_tenant(session, require_tenant_id())
    return RoomAgentCandidates(
        agent_ids=await invitable_agent_ids(
            session,
            room_store,
            external_user_store,
            agents=agents,
            user_id=user.id,
            is_operator=user.role == "admin",
            room=room,
        )
    )


@router.get("/template-schema")
async def get_template_schema(
    _user: Annotated[User, Depends(get_current_user)],
) -> dict:
    """Return the JSON Schema describing a valid template document, either
    the single-room or the group shape."""
    return template_json_schema()


@router.get("/{room_id}/yaml")
async def export_room_yaml(
    room_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    rooms_yaml: Annotated[RoomYamlService, Depends(get_room_yaml_service)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    agents: Annotated[bool, Query()] = True,
    users: Annotated[bool, Query()] = True,
    references: Annotated[bool, Query()] = True,
    packages: Annotated[bool, Query()] = True,
    docs: Annotated[bool, Query()] = True,
    roles: Annotated[bool, Query()] = True,
    skills: Annotated[bool, Query()] = True,
) -> Response:
    """Export a room to YAML in the same surface ``/rooms/from-yaml`` accepts.
    Each section can be dropped via its boolean toggle (default included)."""
    principal = caller_principal(user, is_admin)
    room = await _require_room_released(session, room_store, room_id, principal, "read")
    yaml_text = await rooms_yaml.export(
        room_id,
        agents=agents,
        users=users,
        references=references,
        packages=packages,
        docs=docs,
        roles=roles,
        skills=skills,
        viewer_id=user.id,
    )
    return Response(
        content=yaml_text,
        media_type="application/x-yaml",
        headers={
            "Content-Disposition": content_disposition(
                "attachment", f"{room.name}.yaml", "room"
            ),
            # The YAML carries names and instructions people typed, so a
            # browser must not be talked into rendering it as something else.
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": UNTRUSTED_FILE_CSP,
        },
    )


@router.get("/{room_id}")
async def get_room(
    room_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    bridge_store: Annotated[CollaborationBridgeStore, Depends(get_bridge_store)],
    external_user_store: Annotated[ExternalUserStore, Depends(get_external_user_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> RoomDetail:
    principal = caller_principal(user, is_admin)
    room = await authorize_room(session, room_store, room_id, principal, "read")
    if user.sandbox_id is not None and room.sandbox_id != user.sandbox_id:
        raise HTTPException(
            status_code=403,
            detail="Guest sessions cannot access rooms outside their sandbox.",
        )
    return await _build_room_detail(
        session,
        room,
        room_store,
        bridge_store,
        external_user_store,
        protocol,
        principal,
        decisions,
    )


@router.patch("/{room_id}")
async def patch_room(
    room_id: str,
    req: RoomUpdateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_service: Annotated[RoomService, Depends(get_room_service)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    bridge_store: Annotated[CollaborationBridgeStore, Depends(get_bridge_store)],
    external_user_store: Annotated[ExternalUserStore, Depends(get_external_user_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> RoomDetail:
    principal = caller_principal(user, is_admin)
    # A write visibility from an older client is ignored: it grants nothing.
    changes_access = req.read_visibility is not None
    await _require_room_released(
        session,
        room_store,
        room_id,
        principal,
        "change_access" if changes_access else "configure",
    )
    try:
        await room_service.update_room(
            room_id,
            name=req.name,
            description=req.description,
            instructions=req.instructions,
            admin_mode=req.admin_mode,
            read_visibility=req.read_visibility,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await session.commit()
    room = await room_store.get(session, room_id)
    if room is None:
        raise HTTPException(status_code=404, detail="Room not found")
    # The update was written on another session; this one still holds the row
    # as it was read for the access check.
    await session.refresh(room)
    return await _build_room_detail(
        session,
        room,
        room_store,
        bridge_store,
        external_user_store,
        protocol,
        principal,
        decisions,
    )


@router.get("/{room_id}/roles")
async def list_room_roles(
    room_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> list[RoomRoleDetail]:
    principal = caller_principal(user, is_admin)
    await authorize_room(session, room_store, room_id, principal, "read")
    return await _list_room_role_details(session, room_id, protocol)


@router.post("/{room_id}/roles", status_code=201)
async def create_room_role(
    room_id: str,
    req: RoomRoleCreateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> list[RoomRoleDetail]:
    principal = caller_principal(user, is_admin)
    await authorize_room(session, room_store, room_id, principal, "configure")
    try:
        await protocol.room_role_store.define_role(
            session, room_id, req.name, req.instructions, req.exclusive
        )
        emit_after_commit(
            session,
            current_telemetry(),
            "room_role_defined",
            {"exclusive": req.exclusive},
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await session.commit()
    return await _list_room_role_details(session, room_id, protocol)


@router.patch("/{room_id}/roles/{name}")
async def patch_room_role(
    room_id: str,
    name: str,
    req: RoomRoleUpdateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> list[RoomRoleDetail]:
    principal = caller_principal(user, is_admin)
    await authorize_room(session, room_store, room_id, principal, "configure")
    try:
        await protocol.room_role_store.edit_role(
            session, room_id, name, req.instructions, req.exclusive
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    await session.commit()
    return await _list_room_role_details(session, room_id, protocol)


@router.delete("/{room_id}/roles/{name}")
async def delete_room_role(
    room_id: str,
    name: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> list[RoomRoleDetail]:
    principal = caller_principal(user, is_admin)
    await authorize_room(session, room_store, room_id, principal, "configure")
    try:
        await protocol.room_role_store.delete_role(session, room_id, name)
        emit_after_commit(session, current_telemetry(), "room_role_deleted", {})
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    await session.commit()
    return await _list_room_role_details(session, room_id, protocol)


@router.put("/{room_id}/group")
async def put_room_group(
    room_id: str,
    req: RoomSetGroupRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    bridge_store: Annotated[CollaborationBridgeStore, Depends(get_bridge_store)],
    external_user_store: Annotated[ExternalUserStore, Depends(get_external_user_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> RoomDetail:
    """Assign the room to a group, or make it standalone (`group_id=null`).

    Taking a room out of its group, or leaving it where it is, needs the
    right to change it, or a workspace admin who may read it; putting it in
    another group needs a workspace admin who may read it. Groups are the
    admins' to keep, and filing someone's room takes access to it, so an
    admin files any room they can see and no private room they are not in."""
    principal = caller_principal(user, is_admin)
    readable = await authorize_room(session, room_store, room_id, principal, "read")
    if not is_admin:
        await ensure_room_action(session, room_store, readable, principal, "configure")
    try:
        await room_store.set_group(
            session, room_id, req.group_id, acting_is_admin=is_admin
        )
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e
    except ValueError as e:
        # Missing room → 404; missing group → 400.
        detail = str(e)
        status = 404 if "Room not found" in detail else 400
        raise HTTPException(status_code=status, detail=detail) from e
    await session.commit()
    room = await room_store.get(session, room_id)
    if room is None:
        raise HTTPException(status_code=404, detail="Room not found")
    return await _build_room_detail(
        session,
        room,
        room_store,
        bridge_store,
        external_user_store,
        protocol,
        principal,
        decisions,
    )


@router.put("/{room_id}/observe")
async def put_observe(
    room_id: str,
    req: RoomObserveRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_service: Annotated[RoomService, Depends(get_room_service)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    bridge_store: Annotated[CollaborationBridgeStore, Depends(get_bridge_store)],
    external_user_store: Annotated[ExternalUserStore, Depends(get_external_user_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> RoomDetail:
    principal = caller_principal(user, is_admin)
    await _require_room_released(session, room_store, room_id, principal, "configure")
    try:
        await room_service.update_observe_config(room_id, req.observe_config)
    except ValueError:
        raise HTTPException(status_code=404, detail="Room not found")
    await session.commit()
    room = await room_store.get(session, room_id)
    if room is None:
        raise HTTPException(status_code=404, detail="Room not found")
    return await _build_room_detail(
        session,
        room,
        room_store,
        bridge_store,
        external_user_store,
        protocol,
        principal,
        decisions,
    )


@auto_route_router.put("/{room_id}/auto-route")
async def put_auto_route(
    room_id: str,
    req: RoomAutoRouteRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> RoomAutoRoute:
    """Turn the room's auto-route on or off, and name or clear its triage
    agent: the same settings as `!auto-route` and `!auto-route fallback`.
    Both are room settings, for the room's owner or a room admin. On
    sets the room's routing mode to Auto-route, off to Follow-ups
    (`PUT /rooms/{id}/routing` sets every mode; this route is kept for a
    release). Turning it on where it cannot act (`available` false) is
    refused with 409 and the reason."""
    principal = caller_principal(user, is_admin)
    room = await authorize_room(session, room_store, room_id, principal, "configure")
    try:
        if "fallback_agent" in req.model_fields_set:
            agent = None
            if req.fallback_agent is not None:
                agent = await room_agent(session, room.id, req.fallback_agent)
                if agent is None:
                    raise HTTPException(
                        status_code=422,
                        detail=f"No agent {req.fallback_agent!r} in this room.",
                    )
            await set_auto_route_fallback(session, room_store, room, agent)
        if req.on is not None:
            await set_auto_route_on(session, decisions, room_store, room, req.on)
    except AutoRouteRefused as refused:
        raise HTTPException(
            status_code=409 if req.on else 422, detail=str(refused)
        ) from refused
    await session.commit()
    await session.refresh(room)
    return _auto_route_detail(await auto_route_state(session, decisions, room))


@router.post("/{room_id}/agents")
async def post_room_agents(
    room_id: str,
    req: RoomAgentsRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_service: Annotated[RoomService, Depends(get_room_service)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    bridge_store: Annotated[CollaborationBridgeStore, Depends(get_bridge_store)],
    external_user_store: Annotated[ExternalUserStore, Depends(get_external_user_store)],
    agent_store: Annotated[AgentStore, Depends(get_agent_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> RoomDetail:
    principal = caller_principal(user, is_admin)
    # Seeing the room is enough to ask; who may actually bring an agent in is
    # the one invite rule every path shares (`room_invites`).
    target_room = await authorize_room(session, room_store, room_id, principal, "read")
    _refuse_fixed_membership(target_room)
    try:
        require_room_agents_fit(0, len(set(req.agent_ids)))
    except RoomAgentsFull as full:
        raise HTTPException(status_code=400, detail=str(full)) from full
    try:
        await require_user_may_invite(
            session,
            room_store,
            external_user_store,
            room=target_room,
            targets=await with_subagents(
                session,
                agent_store,
                await agent_store.get_many(session, req.agent_ids),
                req.include_subagents_for,
            ),
            user_id=user.id,
            is_operator=user.role == "admin",
        )
    except InviteRefused as refused:
        raise HTTPException(status_code=403, detail=str(refused)) from refused
    await session.commit()
    try:
        await room_service.add_agents_to_room(
            room_id,
            agent_ids=req.agent_ids,
            include_subagents_for=req.include_subagents_for,
            join_event_listeners=req.join_event_listeners,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await session.commit()
    room = await room_store.get(session, room_id)
    if room is None:
        raise HTTPException(status_code=404, detail="Room not found")
    return await _build_room_detail(
        session,
        room,
        room_store,
        bridge_store,
        external_user_store,
        protocol,
        principal,
        decisions,
    )


@router.patch("/{room_id}/agents/{agent_id}")
async def patch_room_agent(
    room_id: str,
    agent_id: str,
    req: RoomAgentUpdateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_service: Annotated[RoomService, Depends(get_room_service)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    bridge_store: Annotated[CollaborationBridgeStore, Depends(get_bridge_store)],
    external_user_store: Annotated[ExternalUserStore, Depends(get_external_user_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> RoomDetail:
    principal = caller_principal(user, is_admin)
    # An agent's own owner may change its settings here, as they may remove
    # it; otherwise it takes the room's owner or a room admin.
    agent = await session.get(Agent, agent_id)
    readable = await authorize_room(session, room_store, room_id, principal, "read")
    await ensure_room_action(
        session,
        room_store,
        readable,
        principal,
        "agent_settings",
        owns_target=agent is not None and owns(principal, agent.owner_id),
    )
    await session.commit()
    try:
        await room_service.set_join_event_listeners(
            room_id, {agent_id: req.receives_join_events}
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    room = await room_store.get(session, room_id)
    if room is None:
        raise HTTPException(status_code=404, detail="Room not found")
    return await _build_room_detail(
        session,
        room,
        room_store,
        bridge_store,
        external_user_store,
        protocol,
        principal,
        decisions,
    )


@router.put("/{room_id}/agents/{agent_id}/settings")
async def put_room_agent_settings(
    room_id: str,
    agent_id: str,
    req: RoomAgentSettingsRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    bridge_store: Annotated[CollaborationBridgeStore, Depends(get_bridge_store)],
    external_user_store: Annotated[ExternalUserStore, Depends(get_external_user_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> RoomDetail:
    """Replace what an agent runs with in this room in place of its own
    settings, as `!agent-settings` does from the room. Works for managed
    agents and for direct agents that advertise selectable models. The room's
    owner or a room admin, or the agent's own owner."""
    principal = caller_principal(user, is_admin)
    agent = await session.get(Agent, agent_id)
    readable = await authorize_room(session, room_store, room_id, principal, "read")
    if user.sandbox_id is not None:
        if readable.sandbox_id != user.sandbox_id:
            raise HTTPException(
                status_code=403,
                detail="Guest sessions cannot change settings outside their sandbox.",
            )
        guest = guest_context(request)
        if guest is None or agent is None or agent.name not in guest[2].allowed_agents:
            raise HTTPException(
                status_code=403,
                detail="This agent is not available in guest mode.",
            )
    await ensure_room_action(
        session,
        room_store,
        readable,
        principal,
        "agent_settings",
        owns_target=agent is not None and owns(principal, agent.owner_id),
    )
    tenant_id = require_tenant_id()
    port = management_port()
    is_managed = (
        port is not None
        and await AgentDefinitionStore().get_for_agent(session, tenant_id, agent_id)
        is not None
    )
    if is_managed and port is not None:
        await session.commit()
        try:
            await port.set_room_settings(tenant_id, agent_id, room_id, req.model_dump())
        except AgentManagementRefused as refused:
            raise HTTPException(status_code=409, detail=str(refused)) from refused
    else:
        if agent is None or agent_id not in await room_store.get_agent_ids(
            session, room_id
        ):
            raise HTTPException(
                status_code=409,
                detail="Nothing was changed: the agent is not in that room.",
            )
        raw_models = await AgentStore().get_models(session, agent_id)
        if not raw_models:
            raise HTTPException(
                status_code=409,
                detail="Nothing was changed: this agent is not managed by Switch "
                "and advertises no selectable models, so it has no settings Switch "
                "can change for one room.",
            )
        default_provider = agent_default_provider(agent)
        catalog = [
            model_summary(m, default_provider=default_provider) for m in raw_models
        ]
        try:
            parsed = RoomAgentSettings.model_validate(req.model_dump())
            parsed.check_for_direct_models(catalog)
        except ValidationError as exc:
            first = exc.errors()[0]
            msg = str(first.get("msg", exc)).removeprefix("Value error, ")
            raise HTTPException(
                status_code=409,
                detail=f"Nothing was changed: {msg}.",
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=409,
                detail=f"Nothing was changed: {exc}.",
            ) from exc
        await room_store.set_agent_settings(session, room_id, agent_id, parsed.stored())
        await session.commit()
    room = await room_store.get(session, room_id)
    if room is None:
        raise HTTPException(status_code=404, detail="Room not found")
    return await _build_room_detail(
        session,
        room,
        room_store,
        bridge_store,
        external_user_store,
        protocol,
        principal,
        decisions,
    )


@router.delete("/{room_id}/agents/{agent_id}")
async def delete_room_agent(
    room_id: str,
    agent_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_service: Annotated[RoomService, Depends(get_room_service)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    bridge_store: Annotated[CollaborationBridgeStore, Depends(get_bridge_store)],
    external_user_store: Annotated[ExternalUserStore, Depends(get_external_user_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> RoomDetail:
    principal = caller_principal(user, is_admin)
    agent = await session.get(Agent, agent_id)
    await _require_member_change(
        session,
        room_store,
        room_id,
        principal,
        "remove_member",
        owns_target=agent is not None and owns(principal, agent.owner_id),
    )
    try:
        await room_service.remove_agents_from_room(
            room_id, [agent_id], removed_by=user.name
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await session.commit()
    room = await room_store.get(session, room_id)
    if room is None:
        raise HTTPException(status_code=404, detail="Room not found")
    return await _build_room_detail(
        session,
        room,
        room_store,
        bridge_store,
        external_user_store,
        protocol,
        principal,
        decisions,
    )


@router.post("/{room_id}/users")
async def post_room_users(
    room_id: str,
    req: RoomUsersRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_service: Annotated[RoomService, Depends(get_room_service)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    bridge_store: Annotated[CollaborationBridgeStore, Depends(get_bridge_store)],
    external_user_store: Annotated[ExternalUserStore, Depends(get_external_user_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> RoomDetail:
    principal = caller_principal(user, is_admin)
    await _require_member_change(
        session, room_store, room_id, principal, "add_person", owns_target=False
    )
    try:
        await room_service.add_users_to_room(room_id, req.user_names)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await session.commit()
    room = await room_store.get(session, room_id)
    if room is None:
        raise HTTPException(status_code=404, detail="Room not found")
    return await _build_room_detail(
        session,
        room,
        room_store,
        bridge_store,
        external_user_store,
        protocol,
        principal,
        decisions,
    )


@router.post("/{room_id}/users/remove")
async def post_room_users_remove(
    room_id: str,
    req: RoomUsersRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_service: Annotated[RoomService, Depends(get_room_service)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    bridge_store: Annotated[CollaborationBridgeStore, Depends(get_bridge_store)],
    external_user_store: Annotated[ExternalUserStore, Depends(get_external_user_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> RoomUsersRemoved:
    """Take people out of a bridged room and its channel, by their names on
    its platform: the room's owner or a room admin (`remove_member`). Only the owner tier may take out the owner
    (`remove_owner`)."""
    principal = caller_principal(user, is_admin)
    to_check = await authorize_room(session, room_store, room_id, principal, "read")
    names_owner = await names_the_owner(session, to_check, req.user_names)
    await _require_member_change(
        session,
        room_store,
        room_id,
        principal,
        "remove_owner" if names_owner else "remove_member",
        owns_target=False,
    )
    try:
        misses = await room_service.remove_users_from_room(
            room_id, req.user_names, removed_by=user.name
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await session.commit()
    room = await room_store.get(session, room_id)
    if room is None:
        raise HTTPException(status_code=404, detail="Room not found")
    detail = await _build_room_detail(
        session,
        room,
        room_store,
        bridge_store,
        external_user_store,
        protocol,
        principal,
        decisions,
    )
    return RoomUsersRemoved(
        room=detail,
        not_in_room=[m.name for m in misses if m.reason == "not_in_room"],
        platform_refused=[m.name for m in misses if m.reason == "platform_refused"],
    )


async def _set_archived(
    room_id: str,
    archived: bool,
    session: AsyncSession,
    room_service: RoomService,
    room_store: RoomStore,
    bridge_store: CollaborationBridgeStore,
    external_user_store: ExternalUserStore,
    protocol: AgentCore,
    decisions: DecisionAvailability,
    user: User,
    is_admin: bool,
) -> RoomDetail:
    principal = caller_principal(user, is_admin)
    await _require_room_released(session, room_store, room_id, principal, "archive")
    try:
        await room_service.set_room_archived(room_id, archived, acting_user_id=user.id)
    except QuotaExceeded as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError:
        raise HTTPException(status_code=404, detail="Room not found")
    room = await room_store.get(session, room_id)
    if room is None:
        raise HTTPException(status_code=404, detail="Room not found")
    return await _build_room_detail(
        session,
        room,
        room_store,
        bridge_store,
        external_user_store,
        protocol,
        principal,
        decisions,
    )


@router.get("/{room_id}/admins")
async def list_room_admins(
    room_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> list[RoomAdminEntry]:
    """The room's room admins, longest-standing first: anyone who can see
    the room."""
    principal = caller_principal(user, is_admin)
    await authorize_room(session, room_store, room_id, principal, "read")
    admins = await room_admins.list_admins(session, room_store, room_id)
    names = await UserStore().names_by_id(session, {a.user_id for a in admins})
    return [
        RoomAdminEntry(
            user_id=a.user_id,
            name=names.get(a.user_id),
            granted_by=a.granted_by,
            granted_at=str(a.granted_at),
        )
        for a in admins
    ]


async def _change_room_admin(
    room_id: str,
    target_user_id: str,
    *,
    add: bool,
    session: AsyncSession,
    room_store: RoomStore,
    bridge_store: CollaborationBridgeStore,
    external_user_store: ExternalUserStore,
    protocol: AgentCore,
    decisions: DecisionAvailability,
    user: User,
    is_admin: bool,
) -> RoomDetail:
    principal = caller_principal(user, is_admin)
    room = await authorize_room(session, room_store, room_id, principal, "read")
    where = await room_admins.standing(session, room_store, room.id, principal.id)
    caller = RoomCaller(principal, in_room=where.in_room, room_admin=where.room_admin)
    change = room_admins.grant if add else room_admins.revoke
    try:
        await change(session, room_store, room, caller=caller, user_id=target_user_id)
    except room_admins.RoomAdminRefused as refused:
        await session.rollback()
        raise HTTPException(status_code=refused.status, detail=str(refused)) from None
    await session.commit()
    await session.refresh(room)
    return await _build_room_detail(
        session,
        room,
        room_store,
        bridge_store,
        external_user_store,
        protocol,
        principal,
        decisions,
    )


@router.put("/{room_id}/admins/{target_user_id}")
async def add_room_admin(
    room_id: str,
    target_user_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    bridge_store: Annotated[CollaborationBridgeStore, Depends(get_bridge_store)],
    external_user_store: Annotated[ExternalUserStore, Depends(get_external_user_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> RoomDetail:
    """Make a person in the room one of its room admins: the room's owner
    (`manage_admins`). Making someone who already is one changes nothing."""
    return await _change_room_admin(
        room_id,
        target_user_id,
        add=True,
        session=session,
        room_store=room_store,
        bridge_store=bridge_store,
        external_user_store=external_user_store,
        protocol=protocol,
        decisions=decisions,
        user=user,
        is_admin=is_admin,
    )


@router.delete("/{room_id}/admins/{target_user_id}")
async def remove_room_admin(
    room_id: str,
    target_user_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    bridge_store: Annotated[CollaborationBridgeStore, Depends(get_bridge_store)],
    external_user_store: Annotated[ExternalUserStore, Depends(get_external_user_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> RoomDetail:
    """Take someone off the room's room admins: the room's owner, or the room
    admin themselves stepping down. Taking off someone who isn't one changes
    nothing."""
    return await _change_room_admin(
        room_id,
        target_user_id,
        add=False,
        session=session,
        room_store=room_store,
        bridge_store=bridge_store,
        external_user_store=external_user_store,
        protocol=protocol,
        decisions=decisions,
        user=user,
        is_admin=is_admin,
    )


@router.post("/{room_id}/sync-name")
async def sync_room_name(
    room_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_service: Annotated[RoomService, Depends(get_room_service)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    bridge_store: Annotated[CollaborationBridgeStore, Depends(get_bridge_store)],
    external_user_store: Annotated[ExternalUserStore, Depends(get_external_user_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> RoomDetail:
    """Name the room after its linked channel (`linked_channel_name`), as the
    bridge names its own rooms, so it follows the channel's renames from now
    on. The room's owner or a room admin only."""
    principal = caller_principal(user, is_admin)
    room = await authorize_room(session, room_store, room_id, principal, "configure")
    channel_name = (room.metadata_ or {}).get(LINKED_CHANNEL_NAME_KEY)
    bridge = await bridge_store.get(session, room.bridge_id) if room.bridge_id else None
    if not room.external_channel_id or bridge is None or not channel_name:
        raise HTTPException(
            status_code=409,
            detail="Switch has not seen the name of a channel linked to this room.",
        )
    # `take_platform_name` opens a session of its own (`_require_room_released`).
    await session.commit()
    await room_service.take_platform_name(
        room.id, f"{bridge.display_name}: {channel_name}", channel_name
    )
    await session.refresh(room)
    return await _build_room_detail(
        session,
        room,
        room_store,
        bridge_store,
        external_user_store,
        protocol,
        principal,
        decisions,
    )


@router.post("/{room_id}/claim-ownership")
async def claim_room_ownership_route(
    room_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_service: Annotated[RoomService, Depends(get_room_service)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    bridge_store: Annotated[CollaborationBridgeStore, Depends(get_bridge_store)],
    external_user_store: Annotated[ExternalUserStore, Depends(get_external_user_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> RoomDetail:
    """Claim ownership of an ownerless room that the caller can see.

    Workspace admins (including organization admins and the operator) only;
    never transfers a room that already has an owner.
    """
    tenant_id = require_tenant_id()
    principal = caller_principal(user, is_admin)
    try:
        await claim_room_ownership(
            session,
            tenant_id=tenant_id,
            room_id=room_id,
            caller=principal,
        )
    except TransferRefused as refused:
        await session.rollback()
        raise HTTPException(status_code=refused.status, detail=str(refused)) from None
    await session.commit()
    room_service.room_changed(tenant_id, room_id)
    room = await room_store.get(session, room_id)
    if room is None:
        raise HTTPException(status_code=404, detail="No such room in this workspace.")
    return await _build_room_detail(
        session,
        room,
        room_store,
        bridge_store,
        external_user_store,
        protocol,
        principal,
        decisions,
    )


def get_room_freeze(
    session_factory: Annotated[Any, Depends(get_session_factory)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    client_lifecycle: Annotated[ClientLifecycleService, Depends(get_client_lifecycle)],
) -> RoomFreeze:
    return RoomFreeze(
        session_factory=session_factory,
        room_store=room_store,
        post_notice=notice_poster(client_lifecycle),
    )


@router.post("/{room_id}/freeze")
async def freeze_room(
    room_id: str,
    req: RoomFreezeRequest,
    user: Annotated[User, Depends(require_tenant_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    freeze: Annotated[RoomFreeze, Depends(get_room_freeze)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    bridge_store: Annotated[CollaborationBridgeStore, Depends(get_bridge_store)],
    external_user_store: Annotated[ExternalUserStore, Depends(get_external_user_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
) -> RoomFreezeResult:
    """Make a room read-only during an incident: nothing new is posted in it,
    by agents or people, until it is unfrozen (`room_read_only.py`). A
    workspace admin or the server's operator only, never a room's own admins.
    The room is told it was frozen; the reason is kept for admins and in the
    audit log (`room.frozen`)."""
    try:
        notice_error = await freeze.freeze(
            require_tenant_id(), room_id, actor_user_id=user.id, reason=req.reason
        )
    except ModerationTargetNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ModerationConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return await _freeze_result(
        session,
        room_id,
        notice_error,
        room_store,
        bridge_store,
        external_user_store,
        protocol,
        decisions,
        user,
    )


@router.post("/{room_id}/unfreeze")
async def unfreeze_room(
    room_id: str,
    user: Annotated[User, Depends(require_tenant_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    freeze: Annotated[RoomFreeze, Depends(get_room_freeze)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    bridge_store: Annotated[CollaborationBridgeStore, Depends(get_bridge_store)],
    external_user_store: Annotated[ExternalUserStore, Depends(get_external_user_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
) -> RoomFreezeResult:
    """Let a frozen room take posts again, telling it so. A workspace admin
    or the server's operator only (`room.unfrozen`)."""
    try:
        notice_error = await freeze.unfreeze(
            require_tenant_id(), room_id, actor_user_id=user.id
        )
    except ModerationTargetNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ModerationConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return await _freeze_result(
        session,
        room_id,
        notice_error,
        room_store,
        bridge_store,
        external_user_store,
        protocol,
        decisions,
        user,
    )


async def _freeze_result(
    session: AsyncSession,
    room_id: str,
    notice_error: str | None,
    room_store: RoomStore,
    bridge_store: CollaborationBridgeStore,
    external_user_store: ExternalUserStore,
    protocol: AgentCore,
    decisions: DecisionAvailability,
    user: User,
) -> RoomFreezeResult:
    room = await room_store.get(session, room_id)
    if room is None:
        raise HTTPException(status_code=404, detail="Room not found")
    # `require_tenant_admin` let them freeze it.
    principal = caller_principal(user, True)
    if not (
        await decide_room_action(session, room_store, room, principal, "read")
    ).allowed:
        return RoomFreezeResult(room=None, notice_error=notice_error)
    detail = await _build_room_detail(
        session,
        room,
        room_store,
        bridge_store,
        external_user_store,
        protocol,
        principal,
        decisions,
    )
    return RoomFreezeResult(room=detail, notice_error=notice_error)


@router.post("/{room_id}/archive")
async def archive_room(
    room_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_service: Annotated[RoomService, Depends(get_room_service)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    bridge_store: Annotated[CollaborationBridgeStore, Depends(get_bridge_store)],
    external_user_store: Annotated[ExternalUserStore, Depends(get_external_user_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> RoomDetail:
    """: hide it from the default active list and make it read-only
    (`room_read_only.py`). Reversible: the room, members, history and bridge
    channel are intact, and unarchiving lets it take posts again."""
    return await _set_archived(
        room_id,
        True,
        session,
        room_service,
        room_store,
        bridge_store,
        external_user_store,
        protocol,
        decisions,
        user,
        is_admin,
    )


@router.post("/{room_id}/unarchive")
async def unarchive_room(
    room_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_service: Annotated[RoomService, Depends(get_room_service)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    bridge_store: Annotated[CollaborationBridgeStore, Depends(get_bridge_store)],
    external_user_store: Annotated[ExternalUserStore, Depends(get_external_user_store)],
    protocol: Annotated[AgentCore, Depends(get_protocol)],
    decisions: Annotated[DecisionAvailability, Depends(get_decision_availability)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> RoomDetail:
    """: restore it to the active list."""
    return await _set_archived(
        room_id,
        False,
        session,
        room_service,
        room_store,
        bridge_store,
        external_user_store,
        protocol,
        decisions,
        user,
        is_admin,
    )


@router.delete("/{room_id}")
async def delete_room(
    room_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_service: Annotated[RoomService, Depends(get_room_service)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
    # Also archive, delete or leave the room's platform channel. Off unless
    # asked: people often delete a room to take the agents out of a channel
    # they keep using.
    retire_channel: Annotated[bool, Query()] = False,
) -> RoomDeleteResponse:
    principal = caller_principal(user, is_admin)
    await _require_room_released(session, room_store, room_id, principal, "delete")
    try:
        channel = await room_service.delete_room(room_id, retire_channel=retire_channel)
    except ValueError:
        raise HTTPException(status_code=404, detail="Room not found")
    return RoomDeleteResponse(ok=True, channel=channel)


@router.post("/bulk-delete")
async def bulk_delete_rooms(
    req: BulkDeleteRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_service: Annotated[RoomService, Depends(get_room_service)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> BulkDeleteResponse:
    """Delete many rooms at once. Each room is authorized as the single
    delete route does it; a room the caller may not delete, or that is gone,
    is left alone and named in ``refused`` with the reason."""
    principal = caller_principal(user, is_admin)
    deleted = 0
    channels: dict[str, RetireOutcome] = {}
    refused: list[BulkRoomRefusal] = []
    for room_id in req.room_ids:
        refusal = await _bulk_refusal(session, room_store, room_id, principal, "delete")
        if refusal is not None:
            refused.append(refusal)
            continue
        # See `_require_room_released`.
        await session.commit()
        channel = await room_service.delete_room(
            room_id, retire_channel=req.retire_channel
        )
        if channel is not None:
            channels[room_id] = channel
        deleted += 1
    return BulkDeleteResponse(deleted=deleted, channels=channels, refused=refused)


@router.post("/bulk-archive")
async def bulk_archive_rooms(
    req: BulkArchiveRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    room_service: Annotated[RoomService, Depends(get_room_service)],
    room_store: Annotated[RoomStore, Depends(get_room_store)],
    user: Annotated[User, Depends(get_current_user)],
    is_admin: Annotated[bool, Depends(get_tenant_is_admin)],
) -> BulkArchiveResponse:
    """Archive or unarchive many rooms at once. Each room is authorized
    individually with the same check as the single archive endpoint; a room
    the caller may not archive, or that is gone, is left alone and named in
    ``refused`` with the reason."""
    principal = caller_principal(user, is_admin)
    allowed: list[str] = []
    refused: list[BulkRoomRefusal] = []
    for room_id in dict.fromkeys(req.room_ids):
        refusal = await _bulk_refusal(
            session, room_store, room_id, principal, "archive"
        )
        if refusal is not None:
            refused.append(refusal)
            continue
        allowed.append(room_id)
    # See `_require_room_released`.
    await session.commit()
    try:
        updated = set(
            await room_service.set_rooms_archived(
                require_tenant_id(), allowed, req.archived, acting_user_id=user.id
            )
        )
    except QuotaExceeded as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    refused.extend(
        BulkRoomRefusal(room_id=room_id, reason="Room not found")
        for room_id in allowed
        if room_id not in updated
    )
    return BulkArchiveResponse(updated=len(updated), refused=refused)


async def _bulk_refusal(
    session: AsyncSession,
    room_store: RoomStore,
    room_id: str,
    principal: Principal,
    action: RoomAction,
) -> BulkRoomRefusal | None:
    """Why a bulk action leaves this room alone, as the route for the one
    room would answer; None when it may go ahead."""
    room = await room_store.get(session, room_id)
    if room is None:
        return BulkRoomRefusal(room_id=room_id, reason="Room not found")
    decision = await decide_room_action(session, room_store, room, principal, action)
    if decision.allowed:
        return None
    if not (
        await decide_room_action(session, room_store, room, principal, "read")
    ).allowed:
        return BulkRoomRefusal(room_id=room_id, reason="Room not found")
    assert decision.reason is not None, "room_policy gives every refusal a reason"
    return BulkRoomRefusal(room_id=room_id, reason=decision.reason)
