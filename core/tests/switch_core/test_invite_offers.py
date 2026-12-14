"""The agents a new room's welcome suggests, and the offers a notice carries.

The suggestions are the agents whoever added Switch could invite themselves:
their own first, then everyone's open agents, each most recently active first.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.addressing import owner_and_owner_agents_policy
from switch_core.db.models import TENANT_ZERO_ID, Agent, AgentSession, User
from switch_core.db.session_scope import tenant_session
from switch_core.invite_offers import (
    MAX_SUGGESTED_INVITES,
    InviteOffer,
    invite_offers_content,
    invite_offers_in,
    suggested_invites,
)
from tests.routing import make_agent

SessionFactory = async_sessionmaker[AsyncSession]

RESTRICTED = owner_and_owner_agents_policy().model_dump(mode="json")
NOW = datetime(2026, 12, 1, tzinfo=UTC)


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
    seen_hours_ago: int | None = None,
    parent: Agent | None = None,
    suspended: bool = False,
) -> Agent:
    agent, _ = await make_agent(
        session_factory, name, addressing_policy=RESTRICTED if restricted else None
    )
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        values: dict[str, object] = {}
        if owner_id is not None:
            values["owner_id"] = owner_id
        if parent is not None:
            values["parent_agent_id"] = parent.id
        if suspended:
            values["suspended_at"] = NOW
            values["suspended_by_role"] = "admin"
        if values:
            await session.execute(
                update(Agent).where(Agent.id == agent.id).values(**values)
            )
        if seen_hours_ago is not None:
            session.add(
                AgentSession(
                    agent_id=agent.id,
                    lifecycle="active",
                    last_seen_at=NOW - timedelta(hours=seen_hours_ago),
                )
            )
        await session.commit()
    return agent


async def _suggested(
    session_factory: SessionFactory,
    *,
    sender_id: str | None,
    claimant_ids: list[str],
) -> list[str]:
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        offers = await suggested_invites(
            session,
            room_id="room-1",
            sender_id=sender_id,
            claimant_ids=claimant_ids,
        )
    return [offer.agent_label for offer in offers]


async def test_the_adders_own_agents_come_first_then_open_ones_by_recency(
    session_factory: SessionFactory,
) -> None:
    adder = await _person(session_factory)
    await _agent(
        session_factory, "mine", restricted=True, owner_id=adder, seen_hours_ago=48
    )
    await _agent(session_factory, "open-stale", seen_hours_ago=24)
    await _agent(session_factory, "open-fresh", seen_hours_ago=1)
    await _agent(session_factory, "open-never")
    await _agent(session_factory, "someone-elses", restricted=True, seen_hours_ago=0)

    assert await _suggested(
        session_factory, sender_id="ext-1", claimant_ids=[adder]
    ) == [
        "mine",
        "open-fresh",
        "open-stale",
    ]


async def test_an_unlinked_adder_is_offered_only_open_agents(
    session_factory: SessionFactory,
) -> None:
    adder = await _person(session_factory)
    await _agent(session_factory, "mine", restricted=True, owner_id=adder)
    await _agent(session_factory, "open")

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
    parent = await _agent(session_factory, "parent")
    await _agent(session_factory, "child", parent=parent)
    await _agent(session_factory, "benched", suspended=True)

    assert await _suggested(session_factory, sender_id=None, claimant_ids=[]) == [
        "parent"
    ]


async def test_at_most_a_row_of_agents_is_suggested(
    session_factory: SessionFactory,
) -> None:
    for i in range(MAX_SUGGESTED_INVITES + 2):
        await _agent(session_factory, f"open-{i}")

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
