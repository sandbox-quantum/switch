"""Shared agent-summary / agent-detail assembly, known-agent options updates,
and the agent-profile changes an agent may make to an agent its owner owns.

This lives in the protocol layer so both the gateway routes (`gateway/agents.py`)
and the MCP-facing protocol methods can build the exact same `AgentSummary` /
`AgentDetail` shapes and run the same validation, rather than each re-deriving
it. It imports `gateway.schemas` (pure pydantic leaf) and
`gateway.known_agents` (which only depends on `protocol.types`) — neither pulls
in `gateway.agents`, so there is no import cycle.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, cast

from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.addressing import (
    ANY,
    AddressingPolicy,
    Dimension,
    owner_and_owner_agents_policy,
    owner_only_policy,
    parse_policy,
    policy_kind,
)
from switch_core.agent_display_name import normalise_display_name
from switch_core.agent_icon import normalise_icon_url, refuse_third_party_avatar
from switch_core.authz import Principal, can_manage, can_oversee
from switch_core.bridges.agent.protocol.agent_connections import AgentConnectionRegistry
from switch_core.bridges.agent.protocol.statuses import agent_statuses_by_room
from switch_core.db.models import (
    Agent,
    AgentSession,
    AgentSessionActivityItem,
    Client,
    ExternalUser,
    Model,
    Room,
    RoomGroup,
    User,
)
from switch_core.db.stores.agent_session_store import AgentSessionStore
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.room_role_store import RoomRoleStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.session_activity_store import TURN_ITEM_ID
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.known_agents import known_agent
from switch_core.gateway.schemas import (
    AddressingRuleView,
    AgentAddressing,
    AgentDetail,
    AgentModelSummary,
    AgentRoomMembership,
    AgentSessionDetail,
    AgentSummary,
    AgentSuspension,
    AgentToolSummary,
    NamedEntry,
)
from switch_core.text_limits import DESCRIPTION_MAX_CHARS, check_length

# How an agent is set up on its owner's machine: its options, which hold the
# directory its sessions run in, and its OAuth client. Shown to its owner and
# the operator; anyone else, a workspace admin included, may still find the
# agent, invite it and talk to it, and has no use for them.
OWNER_ONLY_FIELDS = ("known_agent_options", "oauth_client_id")


def shown_to[S: (AgentSummary, AgentDetail)](viewer: Principal, agent: S) -> S:
    """`agent`, a summary or a detail, as `viewer` is shown it: whole if they
    may manage it (`can_manage`), else without `OWNER_ONLY_FIELDS`. A detail
    keeps the device each session runs on for whoever may oversee the agent
    (`can_oversee`), since a workspace admin sees every device in it. A
    detail's children are each shown by the same rule."""
    if isinstance(agent, AgentDetail):
        children = [shown_to(viewer, child) for child in agent.children]
        if can_manage(viewer, agent.owner_id):
            return agent.model_copy(update={"children": children})
        sessions = (
            agent.sessions
            if can_oversee(viewer, agent.owner_id)
            else [
                row.model_copy(update={"controller_id": None}) for row in agent.sessions
            ]
        )
        return agent.model_copy(
            update={
                **dict.fromkeys(OWNER_ONLY_FIELDS),
                "sessions": sessions,
                "children": children,
            }
        )
    if can_manage(viewer, agent.owner_id):
        return agent
    return agent.model_copy(update=dict.fromkeys(OWNER_ONLY_FIELDS))


class AgentOptionsNotEditable(Exception):
    """Raised when an agent has no known-agent type, so its options are not
    editable (the `register-other` case)."""


def agent_default_provider(agent: Agent) -> str | None:
    """Fallback provider declared on `agent.metadata_["provider"]`, if any."""
    if not isinstance(agent.metadata_, dict):
        return None
    raw = agent.metadata_.get("provider")
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


def model_summary(
    model: Model, *, default_provider: str | None = None
) -> AgentModelSummary:
    """Serialize one `Model` row with optional `provider` and `display_name`."""
    md = model.metadata_ if isinstance(model.metadata_, dict) else {}
    raw_provider = md.get("provider")
    provider = (
        raw_provider.strip()
        if isinstance(raw_provider, str) and raw_provider.strip()
        else default_provider
    )
    raw_display = md.get("display_name")
    display_name = (
        raw_display.strip()
        if isinstance(raw_display, str) and raw_display.strip()
        else None
    )
    return AgentModelSummary(
        name=model.name,
        description=model.description,
        provider=provider,
        display_name=display_name,
    )


async def build_agent_summary(
    session: AsyncSession,
    agent_store: AgentStore,
    agent: Agent,
    owner_name: str | None,
) -> AgentSummary:
    """One agent's summary. For a list, `build_agent_summaries`."""
    tools = await agent_store.tool_counts(session, [agent.id])
    models_by_id = await agent_store.models_by_agent(session, [agent.id])
    return agent_summary(
        agent,
        owner_name,
        tools.get(agent.id, 0),
        models_by_id.get(agent.id, ()),
    )


async def build_agent_summaries(
    session: AsyncSession,
    agent_store: AgentStore,
    agents: list[Agent],
    owner_names: dict[str, str],
) -> list[AgentSummary]:
    """Summaries for `agents`, in their order, with every agent's tools and
    models loaded in one query each. `owner_names` is keyed by owner id."""
    agent_ids = [agent.id for agent in agents]
    tools = await agent_store.tool_counts(session, agent_ids)
    models_by_id = await agent_store.models_by_agent(session, agent_ids)
    return [
        agent_summary(
            agent,
            owner_names.get(agent.owner_id) if agent.owner_id else None,
            tools.get(agent.id, 0),
            models_by_id.get(agent.id, ()),
        )
        for agent in agents
    ]


def agent_summary(
    agent: Agent,
    owner_name: str | None,
    tool_count: int,
    models: list[Model] | tuple[Model, ...] = (),
) -> AgentSummary:
    # `metadata_` is typed as dict | None but the JSONB column can hold any
    # JSON value, and some pre-existing rows stored a list. Treat anything
    # that isn't a dict as "no known-agent metadata."
    md = agent.metadata_ if isinstance(agent.metadata_, dict) else {}
    known_agent_type = md.get("known_agent_type")
    known_agent_options = md.get("known_agent_options")
    profile = (
        agent.integration_profile if isinstance(agent.integration_profile, dict) else {}
    )
    default_provider = agent_default_provider(agent)
    model_summaries = [
        model_summary(m, default_provider=default_provider) for m in models
    ]
    return AgentSummary(
        suspension=agent_suspension(agent),
        id=agent.id,
        name=agent.name,
        description=agent.description,
        icon_url=agent.icon_url,
        display_name=agent.display_name,
        connector_type=agent.connector_type,
        connection_model=profile.get("connection_model"),
        tool_count=tool_count,
        model_count=len(model_summaries),
        models=model_summaries,
        owner_id=agent.owner_id,
        owner_name=owner_name,
        oauth_client_id=agent.oauth_client_id,
        created_at=str(agent.created_at),
        parent_agent_id=agent.parent_agent_id,
        known_agent_type=known_agent_type
        if isinstance(known_agent_type, str)
        else None,
        known_agent_options=known_agent_options
        if isinstance(known_agent_options, dict)
        else None,
        mid_turn_delivery="queue" if agent.mid_turn_delivery == "queue" else "steer",
        steers_mid_turn=_steers_mid_turn(known_agent_type),
        addressing_policy=(
            AddressingPolicy.model_validate(agent.addressing_policy)
            if isinstance(agent.addressing_policy, dict)
            else None
        ),
    )


def _steers_mid_turn(known_agent_type: object) -> bool | None:
    """Whether the provider an agent registered through can take a message
    into a running turn; None for an agent of no provider Switch knows."""
    spec = known_agent(known_agent_type) if isinstance(known_agent_type, str) else None
    return None if spec is None else spec.provider.steers_mid_turn


def agent_suspension(agent: Agent) -> AgentSuspension | None:
    if agent.suspended_at is None or agent.suspended_by_role is None:
        return None
    return AgentSuspension(
        suspended_at=agent.suspended_at,
        reason=agent.suspended_reason,
        by_role=agent.suspended_by_role,
        with_owner=agent.suspended_with_owner,
    )


async def list_agent_summaries(
    session: AsyncSession,
    agent_store: AgentStore,
    user_store: UserStore,
    *,
    name_contains: str | None = None,
    owner_name: str | None = None,
    known_agent_type: str | None = None,
) -> list[AgentSummary]:
    """Build summaries for every agent, optionally filtered.

    Filters are ANDed together; a `None` filter is ignored. `name_contains` is
    a case-insensitive substring match on the agent name; `owner_name` and
    `known_agent_type` are exact matches. Results are sorted by agent name.
    """
    agents = await agent_store.get_all(session)
    owner_names = await user_store.names_by_id(
        session, {a.owner_id for a in agents if a.owner_id}
    )

    needle = name_contains.lower() if name_contains else None
    selected: list[Agent] = []
    for agent in agents:
        if needle is not None and needle not in agent.name.lower():
            continue
        agent_owner_name = owner_names.get(agent.owner_id) if agent.owner_id else None
        if owner_name is not None and agent_owner_name != owner_name:
            continue
        md = agent.metadata_ if isinstance(agent.metadata_, dict) else {}
        agent_known_type = md.get("known_agent_type")
        if known_agent_type is not None and agent_known_type != known_agent_type:
            continue
        selected.append(agent)

    summaries = await build_agent_summaries(session, agent_store, selected, owner_names)
    summaries.sort(key=lambda s: s.name)
    return summaries


def session_state(row: AgentSession, now: datetime) -> str:
    """Derive a session row's state, mirroring the liveness rules in
    AgentSessionStore. `explicit` rows (session_passive) are not heartbeat-driven
    so they report `open`; heartbeat rows are `live` while fresh within the
    connection model's TTL, else `stale`."""
    if row.lifecycle != "heartbeat":
        return "open"
    ttl = (
        AgentSessionStore.ALWAYS_ON_TTL
        if row.room_id is None
        else AgentSessionStore.SESSION_TTL
    )
    # `last_seen_at` is a tz-aware DateTime column; the model annotates it as str.
    return "live" if cast(datetime, row.last_seen_at) > now - ttl else "stale"


async def agent_room_memberships(
    session: AsyncSession,
    *,
    agents: list[Agent],
    visible: ColumnElement[bool],
    room_store: RoomStore,
    agent_session_store: AgentSessionStore,
    room_role_store: RoomRoleStore,
    connections: AgentConnectionRegistry,
) -> dict[str, list[AgentRoomMembership]]:
    """The rooms each agent is a member of that `visible` holds for, archived
    rooms included, with the agent's status and role in each and whether it
    has had a turn there, keyed by agent id.

    The same number of statements for one agent and for many, and none of them
    reads a room these agents are not in: whether the reader may see a room is
    asked in the query that finds the agents' rooms."""
    rooms_by_agent = await room_store.rooms_of_agents(
        session, [agent.id for agent in agents], visible
    )
    room_ids = sorted(
        {room.room_id for rooms in rooms_by_agent.values() for room in rooms}
    )
    statuses = await agent_statuses_by_room(
        session, agents, room_ids, agent_session_store, connections
    )
    roles = await room_role_store.room_roles_of_agents(
        session, list(rooms_by_agent), room_ids, connections.live_connection_ids()
    )
    # A turn in a room means someone addressed the agent there.
    answered = set(
        (
            await session.execute(
                select(
                    AgentSessionActivityItem.agent_id, AgentSessionActivityItem.room_id
                )
                .where(
                    AgentSessionActivityItem.agent_id.in_(list(rooms_by_agent)),
                    AgentSessionActivityItem.item_id == TURN_ITEM_ID,
                    AgentSessionActivityItem.room_id.in_(room_ids),
                )
                .distinct()
            )
        ).tuples()
    )
    return {
        agent_id: [
            AgentRoomMembership(
                room_id=room.room_id,
                room_name=room.name,
                archived=room.archived,
                status=statuses[room.room_id][agent_id].value,
                room_role=roles.get((agent_id, room.room_id)),
                answered_here=(agent_id, room.room_id) in answered,
            )
            for room in rooms
        ]
        for agent_id, rooms in rooms_by_agent.items()
    }


async def assemble_agent_detail(
    session: AsyncSession,
    *,
    agent: Agent,
    visible: ColumnElement[bool],
    agent_store: AgentStore,
    room_store: RoomStore,
    user_store: UserStore,
    agent_session_store: AgentSessionStore,
    room_role_store: RoomRoleStore,
    connections: AgentConnectionRegistry,
) -> AgentDetail:
    """`agent` in full, for a reader who may see the rooms `visible` holds for.
    Any other room is never named to them: it is left out of the agent's
    rooms, and so is a session in one. `room_name_by_id` ends up holding
    exactly the readable rooms, so it is what the sessions are filtered by."""
    tools = await agent_store.get_tools(session, agent.id)
    models = await agent_store.get_models(session, agent.id)
    child_agents = await agent_store.get_children(session, [agent.id])
    owner_names = await user_store.names_by_id(
        session, {a.owner_id for a in [agent, *child_agents] if a.owner_id}
    )
    summary = agent_summary(
        agent,
        owner_names.get(agent.owner_id) if agent.owner_id else None,
        len(tools),
        models,
    )

    memberships = (
        await agent_room_memberships(
            session,
            agents=[agent],
            visible=visible,
            room_store=room_store,
            agent_session_store=agent_session_store,
            room_role_store=room_role_store,
            connections=connections,
        )
    )[agent.id]
    room_name_by_id = {room.room_id: room.room_name for room in memberships}

    session_rows = await agent_session_store.get_sessions_for_agent(session, agent.id)
    agent_connections = connections.for_agent(agent.id)
    # Sessions and connections can name rooms the agent is no longer a member
    # of; those names are read together, once.
    other_room_ids = {
        room_id
        for room_id in [
            *(row.room_id for row in session_rows),
            *(room for conn in agent_connections for room in conn.rooms),
        ]
        if room_id is not None and room_id not in room_name_by_id
    }
    room_name_by_id.update(
        await room_store.visible_names(session, other_room_ids, visible)
    )

    now = datetime.now(UTC)
    sessions: list[AgentSessionDetail] = []
    for row in session_rows:
        if row.room_id is not None and row.room_id not in room_name_by_id:
            continue
        sessions.append(
            AgentSessionDetail(
                room_id=row.room_id,
                room_name=room_name_by_id.get(row.room_id)
                if row.room_id is not None
                else None,
                lifecycle=row.lifecycle,
                state=session_state(row, now),
                created_at=cast(datetime, row.created_at).isoformat(),
                last_seen_at=str(row.last_seen_at),
                controller_id=None,
            )
        )

    # Connections are sessions too. A client on the push transport writes no
    # agent_sessions row, so listing only the rows would show a live agent with
    # no sessions at all — presence and the session list disagreeing is worse
    # than either being wrong alone. Rooms already covered by a row are skipped
    # so a client running both (a migration in progress) is not listed twice.
    listed_rooms = {row.room_id for row in session_rows}
    for conn in agent_connections:
        # An `all`-scope connection claiming nothing is one room-agnostic
        # session, not none.
        conn_rooms: list[str | None] = list(sorted(conn.rooms)) or [None]
        for conn_room in conn_rooms:
            if conn_room in listed_rooms or (
                conn_room is not None and conn_room not in room_name_by_id
            ):
                continue
            listed_rooms.add(conn_room)
            sessions.append(
                AgentSessionDetail(
                    room_id=conn_room,
                    room_name=room_name_by_id.get(conn_room)
                    if conn_room is not None
                    else None,
                    lifecycle="connection",
                    state="live",
                    created_at=None,
                    last_seen_at=str(now),
                    controller_id=None,
                )
            )

    # A controller-backed agent has no connection of its own, and Switch does
    # not know where its sessions are: while it is connected it is one
    # room-agnostic session.
    binding = connections.controllers.binding(agent.id)
    if binding is not None and connections.controllers.is_live(agent.id):
        sessions.append(
            AgentSessionDetail(
                room_id=None,
                room_name=None,
                lifecycle="controller",
                state="live",
                created_at=None,
                last_seen_at=str(now),
                controller_id=binding.controller_id,
            )
        )

    children = await build_agent_summaries(
        session, agent_store, child_agents, owner_names
    )

    return AgentDetail(
        **summary.model_dump(),
        agent_type=agent.agent_type,
        can_manage_agents=agent.can_manage_agents,
        integration_profile=agent.integration_profile
        if isinstance(agent.integration_profile, dict)
        else {},
        tools=[AgentToolSummary(name=t.name, description=t.description) for t in tools],
        rooms=memberships,
        sessions=sessions,
        children=children,
    )


def agent_facing_summary(summary: AgentSummary) -> dict[str, Any]:
    """`summary` as an agent may read it: without the raw addressing policy,
    whose rules name the users, agents and rooms the owner let in. An agent
    learns who may address it from `describe_addressing` instead."""
    return summary.model_dump(exclude={"addressing_policy"})


def agent_facing_detail(detail: AgentDetail) -> dict[str, Any]:
    """`detail` as an agent may read it, its children included; see
    `agent_facing_summary`."""
    return detail.model_dump(
        exclude={
            "addressing_policy": True,
            "children": {"__all__": {"addressing_policy"}},
        }
    )


async def describe_addressing(
    session: AsyncSession, *, agent: Agent, with_rules: bool
) -> AgentAddressing:
    """Who may address `agent`, for an agent to read and repeat to a person.

    `with_rules` is for the agent reading its own policy: the rules come with
    every id they name resolved to the name people know it by, so the agent
    can say who may answer it rather than quote ids. Any other reader gets
    the policy's kind alone.
    """
    kind = policy_kind(agent.addressing_policy)
    if not with_rules:
        return AgentAddressing(policy=kind, rules=None)
    policy = parse_policy(agent.addressing_policy)
    names = await _addressing_names(session, policy)
    return AgentAddressing(
        policy=kind,
        rules=[
            AddressingRuleView(
                rooms=_named(rule.rooms, names.rooms),
                room_groups=_named(rule.room_groups, names.room_groups),
                users=_named(rule.users, names.users),
                agents=_named(rule.agents, names.agents),
                owner=rule.owner,
                owner_agents=rule.owner_agents,
                platform=rule.platform,
            )
            for rule in policy.rules
        ],
    )


@dataclass(frozen=True)
class _AddressingNames:
    rooms: dict[str, str]
    room_groups: dict[str, str]
    users: dict[str, str]
    agents: dict[str, str]


async def _addressing_names(
    session: AsyncSession, policy: AddressingPolicy
) -> _AddressingNames:
    """The names of everything `policy` lists by id, one query per kind.

    A `users` entry is a chat account (named by its username on the platform)
    or a person's own Switch member client (named by that person's name).
    """

    def ids(dimension: str) -> set[str]:
        return {
            value
            for rule in policy.rules
            for value in _listed(getattr(rule, dimension))
        }

    async def names_of(model: Any, column: Any, wanted: set[str]) -> dict[str, str]:
        if not wanted:
            return {}
        rows = await session.execute(
            select(model.id, column).where(model.id.in_(wanted))
        )
        return {row_id: name for row_id, name in rows.tuples()}

    user_ids = ids("users")
    users = await names_of(ExternalUser, ExternalUser.external_username, user_ids)
    member_ids = user_ids - users.keys()
    if member_ids:
        rows = await session.execute(
            select(Client.id, User.name)
            .join(User, User.id == Client.user_id)
            .where(Client.id.in_(member_ids))
        )
        users.update({row_id: name for row_id, name in rows.tuples()})
    return _AddressingNames(
        rooms=await names_of(Room, Room.name, ids("rooms")),
        room_groups=await names_of(RoomGroup, RoomGroup.name, ids("room_groups")),
        users=users,
        agents=await names_of(Agent, Agent.name, ids("agents")),
    )


def _listed(dimension: Dimension) -> list[str]:
    return [] if dimension == ANY else list(dimension)


def _named(
    dimension: Dimension, names: dict[str, str]
) -> Literal["*"] | list[NamedEntry]:
    if dimension == ANY:
        return "*"
    return [NamedEntry(id=value, name=names.get(value)) for value in dimension]


async def apply_agent_options(
    session: AsyncSession,
    agent_store: AgentStore,
    agent: Agent,
    options_payload: dict[str, Any],
) -> None:
    """Validate and persist a known-agent's options, replacing the stored ones.

    The options are validated against the spec's `options_schema`, and the
    agent's `integration_profile` is rebuilt from them and persisted alongside
    — keeping the two in sync the same way registration does.

    Raises `AgentOptionsNotEditable` if the agent has no known-agent type, and
    `pydantic.ValidationError` if the options fail schema validation.
    """
    md = dict(agent.metadata_) if isinstance(agent.metadata_, dict) else {}
    raw_agent_type = md.get("known_agent_type")
    agent_type = raw_agent_type if isinstance(raw_agent_type, str) else None
    spec = known_agent(agent_type) if agent_type else None
    if spec is None:
        raise AgentOptionsNotEditable(
            "This agent has no known-agent type; options are not editable."
        )

    options = spec.parse_options(options_payload)
    integration_profile = spec.build_profile(options)
    md["known_agent_options"] = options.model_dump()

    await agent_store.update(
        session,
        agent.id,
        metadata_=md,
        integration_profile=integration_profile.model_dump(),
    )


ADDRESSING_CHOICES = ("owner_only", "owner_and_owner_agents", "anyone")


def addressing_policy_for(choice: str) -> dict[str, Any] | None:
    """The stored addressing policy for one of `ADDRESSING_CHOICES`, the
    choices Switch Console offers: the owner alone, the owner and the agents
    the owner runs, or anyone (no policy, which is open)."""
    if choice == "owner_only":
        return owner_only_policy([]).model_dump()
    if choice == "owner_and_owner_agents":
        return owner_and_owner_agents_policy().model_dump()
    if choice == "anyone":
        return None
    raise ValueError(
        f"addressing must be one of {', '.join(ADDRESSING_CHOICES)}, not {choice!r}"
    )


@dataclass(frozen=True)
class AgentProfileUpdate:
    """Validated changes to an agent's own row: the columns to write.

    Built with `parse`, before anything is written, so a bad value refuses the
    whole update."""

    columns: dict[str, Any]

    @classmethod
    def parse(
        cls,
        *,
        description: str | None,
        display_name: str | None,
        icon_url: str | None,
        addressing: str | None,
        mid_turn_delivery: str | None,
        third_party_avatars: bool,
    ) -> AgentProfileUpdate:
        """None leaves a field as it is; an empty `display_name` or `icon_url`
        clears it. Raises ValueError (InvalidIconUrl, InvalidDisplayName) for
        a value that cannot be stored, which includes an icon on an avatar
        service when `third_party_avatars` (the server's setting) is off."""
        columns: dict[str, Any] = {}
        if description is not None:
            if not description.strip():
                raise ValueError("description must not be blank")
            check_length("description", description.strip(), DESCRIPTION_MAX_CHARS)
            columns["description"] = description.strip()
        if display_name is not None:
            columns["display_name"] = normalise_display_name(display_name)
        if icon_url is not None:
            columns["icon_url"] = refuse_third_party_avatar(
                normalise_icon_url(icon_url), third_party_avatars=third_party_avatars
            )
        if addressing is not None:
            columns["addressing_policy"] = addressing_policy_for(addressing)
        if mid_turn_delivery is not None:
            if mid_turn_delivery not in ("steer", "queue"):
                raise ValueError(
                    f'mid_turn_delivery must be "steer" or "queue", not {mid_turn_delivery!r}'
                )
            columns["mid_turn_delivery"] = mid_turn_delivery
        return cls(columns=columns)
