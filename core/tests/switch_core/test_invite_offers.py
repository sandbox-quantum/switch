"""The agents a new room's welcome suggests, and the offers a notice carries.

The suggestions are the agents whoever added Switch could invite themselves:
their own first, then everyone's open agents, each most recently used first,
and none that nobody has used, or made, in the last month.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.addressing import owner_and_owner_agents_policy
from switch_core.clients.admin_messages import AUTO_REPLY_FLAG, SAID_FOR_AGENT_FLAG
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    AgentController,
    AgentDefinition,
    AgentSession,
    AgentSessionActivityItem,
    Client,
    Message,
    Room,
    Tenant,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.invite_offers import (
    MAX_SUGGESTED_INVITES,
    RECENTLY_USED,
    InviteOffer,
    invite_offers_content,
    invite_offers_in,
    suggested_invites,
)
from switch_core.tenant_context import no_tenant
from tests.routing import make_agent, make_room

SessionFactory = async_sessionmaker[AsyncSession]

RESTRICTED = owner_and_owner_agents_policy().model_dump(mode="json")


def _ago(days: float = 0, hours: float = 0) -> datetime:
    return datetime.now(UTC) - timedelta(days=days, hours=hours)


# Made long enough ago that whether it is suggested is down to its use alone.
LONG_AGO = RECENTLY_USED + timedelta(days=90)


async def _person(session_factory: SessionFactory) -> str:
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        user = User(name="adder", email="adder@test.local", role="user")
        session.add(user)
        await session.commit()
        return user.id


async def _agent(
    session_factory: SessionFactory,
    name: str,
    *,
    restricted: bool = False,
    owner_id: str | None = None,
    made: datetime | None = None,
    parent: Agent | None = None,
    suspended: bool = False,
) -> tuple[Agent, Client]:
    """An agent and its client, made `LONG_AGO` unless `made` says when."""
    agent, client = await make_agent(
        session_factory, name, addressing_policy=RESTRICTED if restricted else None
    )
    values: dict[str, object] = {
        "created_at": made if made is not None else datetime.now(UTC) - LONG_AGO
    }
    if owner_id is not None:
        values["owner_id"] = owner_id
    if parent is not None:
        values["parent_agent_id"] = parent.id
    if suspended:
        values["suspended_at"] = _ago(days=1)
        values["suspended_by_role"] = "admin"
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        await session.execute(
            update(Agent).where(Agent.id == agent.id).values(**values)
        )
        await session.commit()
    return agent, client


async def _posted(
    session_factory: SessionFactory,
    room: Room,
    client: Client,
    when: datetime,
    *,
    content: dict[str, object] | None = None,
) -> None:
    """A message from `client` in `room`, sent at `when`."""
    async with tenant_session(session_factory, room.tenant_id) as session:
        last_seq = await session.scalar(
            select(func.max(Message.seq)).where(Message.room_id == room.id)
        )
        session.add(
            Message(
                room_id=room.id,
                seq=(last_seq or 0) + 1,
                transport_event_id=f"$evt-{uuid.uuid4().hex}",
                sender_id=client.transport_user_id,
                sender_client_id=client.id,
                event_type="m.room.message",
                msgtype="m.text",
                body="done",
                content={"body": "done", **(content or {})},
                sent_at=when,
            )
        )
        await session.commit()


async def _worked(
    session_factory: SessionFactory, agent: Agent, when: datetime
) -> None:
    """A turn one of the agent's sessions ran at `when`, asked in no room, as
    one asked in Switch Console's session view is."""
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        session.add(
            AgentSessionActivityItem(
                agent_id=agent.id,
                session_id="s1",
                turn_id=f"t-{uuid.uuid4().hex[:8]}",
                item_id="turn",
                kind="turn",
                revision=1,
                status="completed",
                title="",
                text="",
                occurred_at=when,
                updated_at=when,
            )
        )
        await session.commit()


async def _managed(
    session_factory: SessionFactory,
    agent: Agent,
    *,
    state: str,
    machine: Literal["live", "revoked", "removed"],
) -> None:
    """Make `agent` a managed agent its owner wants `state`, placed on a
    machine of theirs whose controller is `live` or `revoked`, or on none
    (`removed`)."""
    assert agent.owner_id is not None
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        controller_id = None
        if machine != "removed":
            controller = AgentController(
                owner_id=agent.owner_id,
                name=f"m-{agent.name}",
                kind="console",
                revoked_at=_ago(hours=1) if machine == "revoked" else None,
            )
            session.add(controller)
            await session.flush()
            controller_id = controller.id
        session.add(
            AgentDefinition(
                agent_id=agent.id,
                owner_id=agent.owner_id,
                controller_id=controller_id,
                revision=1,
                desired_state=state,
                definition={"provider": "claude"},
            )
        )
        await session.commit()


async def _suggested(
    session_factory: SessionFactory,
    *,
    sender_id: str | None,
    claimant_ids: list[str],
) -> list[str]:
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        offers = await suggested_invites(
            session,
            tenant_id=TENANT_ZERO_ID,
            room_id="room-1",
            sender_id=sender_id,
            claimant_ids=claimant_ids,
        )
    return [offer.agent_label for offer in offers]


async def test_the_adders_own_agents_come_first_then_open_ones_by_last_use(
    session_factory: SessionFactory,
) -> None:
    room = await make_room(session_factory)
    adder = await _person(session_factory)
    _, mine = await _agent(session_factory, "mine", restricted=True, owner_id=adder)
    _, stale = await _agent(session_factory, "open-stale")
    _, fresh = await _agent(session_factory, "open-fresh")
    _, elses = await _agent(session_factory, "someone-elses", restricted=True)
    await _posted(session_factory, room, mine, _ago(days=2))
    await _posted(session_factory, room, stale, _ago(days=1))
    await _posted(session_factory, room, fresh, _ago(hours=1))
    await _posted(session_factory, room, elses, _ago())

    assert await _suggested(
        session_factory, sender_id="ext-1", claimant_ids=[adder]
    ) == [
        "mine",
        "open-fresh",
        "open-stale",
    ]


async def test_an_agent_is_ranked_by_its_last_message_not_its_session_rows(
    session_factory: SessionFactory,
) -> None:
    """`agent_sessions` is refreshed only by old connection paths, so an
    agent a person last used months ago can have a fresher row there than
    one they use every day through Switch Console, which writes none."""
    room = await make_room(session_factory)
    left, _ = await _agent(session_factory, "left-behind")
    _, daily = await _agent(session_factory, "used-daily")
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        session.add(
            AgentSession(agent_id=left.id, lifecycle="active", last_seen_at=_ago())
        )
        await session.commit()
    await _posted(session_factory, room, daily, _ago(hours=3))

    assert await _suggested(session_factory, sender_id=None, claimant_ids=[]) == [
        "used-daily"
    ]


async def test_an_agent_nobody_used_for_a_month_is_not_suggested_even_their_own(
    session_factory: SessionFactory,
) -> None:
    room = await make_room(session_factory)
    adder = await _person(session_factory)
    _, dormant = await _agent(
        session_factory, "mine-dormant", restricted=True, owner_id=adder
    )
    _, used = await _agent(session_factory, "open-used")
    await _posted(session_factory, room, dormant, _ago(days=RECENTLY_USED.days + 90))
    await _posted(session_factory, room, used, _ago(days=RECENTLY_USED.days - 1))

    assert await _suggested(
        session_factory, sender_id="ext-1", claimant_ids=[adder]
    ) == ["open-used"]


async def test_what_switch_says_in_an_agents_name_is_not_use(
    session_factory: SessionFactory,
) -> None:
    """The greeting it posts on arrival, a command's answer and the notice
    that it is offline are all Switch's words, not the agent being used."""
    room = await make_room(session_factory)
    _, greeted = await _agent(session_factory, "only-greeted")
    _, offline = await _agent(session_factory, "only-offline")
    await _posted(
        session_factory, room, greeted, _ago(), content={SAID_FOR_AGENT_FLAG: True}
    )
    await _posted(
        session_factory, room, offline, _ago(), content={AUTO_REPLY_FLAG: True}
    )

    assert await _suggested(session_factory, sender_id=None, claimant_ids=[]) == []


async def test_a_turn_asked_outside_any_room_is_use(
    session_factory: SessionFactory,
) -> None:
    room = await make_room(session_factory)
    console, _ = await _agent(session_factory, "console-only")
    _, room_used = await _agent(session_factory, "room-used")
    await _worked(session_factory, console, _ago(hours=1))
    await _posted(session_factory, room, room_used, _ago(days=2))

    assert await _suggested(session_factory, sender_id=None, claimant_ids=[]) == [
        "console-only",
        "room-used",
    ]


async def test_an_agent_is_ranked_by_the_later_of_its_last_message_and_turn(
    session_factory: SessionFactory,
) -> None:
    room = await make_room(session_factory)
    turned, turned_client = await _agent(session_factory, "turn-latest")
    posted, posted_client = await _agent(session_factory, "message-latest")
    _, only_posted = await _agent(session_factory, "message-only")
    await _posted(session_factory, room, turned_client, _ago(days=10))
    await _worked(session_factory, turned, _ago(hours=1))
    await _posted(session_factory, room, posted_client, _ago(hours=2))
    await _worked(session_factory, posted, _ago(days=5))
    await _posted(session_factory, room, only_posted, _ago(hours=3))

    assert await _suggested(session_factory, sender_id=None, claimant_ids=[]) == [
        "turn-latest",
        "message-latest",
        "message-only",
    ]


async def test_another_workspaces_messages_never_count_as_use(
    session_factory: SessionFactory,
) -> None:
    """Even from a client there with the same transport id as an agent here:
    transport ids are unique only within a workspace."""
    other = "tenant-other"
    with no_tenant():
        async with session_factory() as session:
            session.add(Tenant(id=other, slug=other, name=other))
            await session.commit()
    _, here = await _agent(session_factory, "unused-here")
    other_room = await make_room(session_factory, tenant_id=other)
    _, theirs = await make_agent(session_factory, "used-there", tenant_id=other)
    async with tenant_session(session_factory, other) as session:
        lookalike = Client(
            transport_user_id=here.transport_user_id,
            display_name="lookalike",
            type="agent",
        )
        session.add(lookalike)
        await session.commit()
        await session.refresh(lookalike)
    await _posted(session_factory, other_room, lookalike, _ago(hours=1))
    await _posted(session_factory, other_room, theirs, _ago(hours=1))

    assert await _suggested(session_factory, sender_id=None, claimant_ids=[]) == []


async def test_a_new_agent_is_suggested_before_anyone_has_used_it(
    session_factory: SessionFactory,
) -> None:
    room = await make_room(session_factory)
    await _agent(session_factory, "brand-new", made=_ago(hours=1))
    _, older = await _agent(session_factory, "used-yesterday")
    await _posted(session_factory, room, older, _ago(days=1))

    assert await _suggested(session_factory, sender_id=None, claimant_ids=[]) == [
        "brand-new",
        "used-yesterday",
    ]


async def test_a_managed_agent_that_cannot_answer_is_not_suggested(
    session_factory: SessionFactory,
) -> None:
    room = await make_room(session_factory)
    names = ("running", "stopped", "unplaced", "revoked")
    agents = [await _agent(session_factory, name) for name in names]
    for _, client in agents:
        await _posted(session_factory, room, client, _ago(hours=1))
    running, stopped, unplaced, revoked = (agent for agent, _ in agents)
    await _managed(session_factory, running, state="running", machine="live")
    await _managed(session_factory, stopped, state="stopped", machine="live")
    await _managed(session_factory, unplaced, state="running", machine="removed")
    await _managed(session_factory, revoked, state="running", machine="revoked")

    assert await _suggested(session_factory, sender_id=None, claimant_ids=[]) == [
        "running"
    ]


async def test_an_unlinked_adder_is_offered_only_open_agents(
    session_factory: SessionFactory,
) -> None:
    adder = await _person(session_factory)
    await _agent(
        session_factory, "mine", restricted=True, owner_id=adder, made=_ago(hours=1)
    )
    await _agent(session_factory, "open", made=_ago(hours=1))

    assert await _suggested(session_factory, sender_id="ext-1", claimant_ids=[]) == [
        "open"
    ]
    assert await _suggested(session_factory, sender_id=None, claimant_ids=[]) == [
        "open"
    ]


async def test_an_agent_that_names_the_adders_chat_account_is_suggested(
    session_factory: SessionFactory,
) -> None:
    """Judged as the invite rule judges the press: a rule naming the chat
    account by its record admits it whether or not anyone linked it."""
    named, _ = await make_agent(
        session_factory,
        "named",
        addressing_policy={
            "rules": [
                {"rooms": "*", "room_groups": "*", "users": ["ext-1"], "agents": []}
            ]
        },
    )

    assert await _suggested(session_factory, sender_id="ext-1", claimant_ids=[]) == [
        named.name
    ]
    assert await _suggested(session_factory, sender_id="ext-2", claimant_ids=[]) == []


async def test_subagents_and_suspended_agents_are_never_suggested(
    session_factory: SessionFactory,
) -> None:
    parent, _ = await _agent(session_factory, "parent", made=_ago(hours=1))
    await _agent(session_factory, "child", parent=parent, made=_ago(hours=1))
    await _agent(session_factory, "benched", suspended=True, made=_ago(hours=1))

    assert await _suggested(session_factory, sender_id=None, claimant_ids=[]) == [
        "parent"
    ]


async def test_at_most_a_row_of_agents_is_suggested(
    session_factory: SessionFactory,
) -> None:
    for i in range(MAX_SUGGESTED_INVITES + 2):
        await _agent(session_factory, f"open-{i}", made=_ago(hours=1))

    suggested = await _suggested(session_factory, sender_id=None, claimant_ids=[])

    assert len(suggested) == MAX_SUGGESTED_INVITES


def test_offers_read_back_as_written_and_ignore_what_is_not_one() -> None:
    offers = [
        InviteOffer(agent_id="agent-1", agent_label="Helper", message_id="$ask"),
        InviteOffer(agent_id="agent-2", agent_label="Reviewer", message_id=None),
    ]
    content = invite_offers_content(offers)

    assert invite_offers_in(content) == offers
    assert invite_offers_in({}) == []
    assert (
        invite_offers_in(
            {
                "com.switch.invite_offers": [
                    {"agent_id": "a"},
                    "junk",
                    {"agent_label": "x"},
                ]
            }
        )
        == []
    )


def test_a_long_name_is_cut_to_fit_its_button() -> None:
    offer = InviteOffer(agent_id="a", agent_label="x" * 80, message_id=None)

    assert offer.button_label.startswith("Invite x")
    assert offer.button_label.endswith("…")
    assert len(offer.button_label) == len("Invite ") + 40
