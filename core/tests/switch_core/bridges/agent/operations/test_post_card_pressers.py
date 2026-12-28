"""A card that names who may answer it (`pressers`), posted through
post_message against real Postgres: the names are resolved to Switch user ids
when the card is posted and stored with it, and the names that matched nobody
in the room are reported in the result while the card is still posted."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.callctx import CallContext, CallerSession, call_context
from switch_core.bridges.agent.operations import definitions
from switch_core.bridges.agent.operations.context import init_operations_protocol
from switch_core.chats import MEMBER_CLIENT_TYPE
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Client,
    ClientRoom,
    ExternalUser,
    ExternalUserClaim,
    Message,
    Room,
)
from switch_core.tenant_context import tenant_scope
from switch_core.ui_spec import UI_CONTENT_KEY, UI_PRESSERS_KEY
from tests.routing import process_on
from tests.switch_core.bridges.agent.operations.test_post_without_connecting import (
    _build_agent_core,
    _join_agent,
    _seed_agent,
    _seed_human_client,
    _seed_room,
    _seed_user,
)

pytestmark = [pytest.mark.asyncio]


def _card(actions: dict[str, Any], reject: dict[str, Any]) -> dict[str, Any]:
    return {
        "root": "c",
        "elements": {
            "c": {"type": "Card", "props": {"title": "Ship?"}, "children": ["a"]},
            "a": {"type": "Actions", "props": actions, "children": ["ok", "no"]},
            "ok": {
                "type": "Button",
                "props": {"id": "approve", "label": "Approve"},
                "children": [],
            },
            "no": {
                "type": "Button",
                "props": {"id": "reject", "label": "Reject", **reject},
                "children": [],
            },
        },
    }


async def _member(session: AsyncSession, room: Room, name: str) -> str:
    """A Switch user in the room through their member client."""
    user = await _seed_user(session, TENANT_ZERO_ID, name)
    client = Client(
        tenant_id=TENANT_ZERO_ID,
        transport_user_id=f"@member-{uuid.uuid4().hex[:8]}:switch.local",
        display_name=name,
        type=MEMBER_CLIENT_TYPE,
        user_id=user.id,
    )
    session.add(client)
    await session.flush()
    session.add(
        ClientRoom(tenant_id=TENANT_ZERO_ID, client_id=client.id, room_id=room.id)
    )
    await session.flush()
    return user.id


async def _linked_account(
    session: AsyncSession, room: Room, username: str, switch_name: str | None
) -> str | None:
    """A messaging-app account in the room, linked by a Switch user called
    `switch_name`, or by nobody."""
    client = await _seed_human_client(session, TENANT_ZERO_ID, username, room)
    if switch_name is None:
        return None
    account = (
        await session.execute(
            select(ExternalUser).where(ExternalUser.client_id == client.id)
        )
    ).scalar_one()
    user = await _seed_user(session, TENANT_ZERO_ID, switch_name)
    session.add(ExternalUserClaim(external_user_id=account.id, user_id=user.id))
    await session.flush()
    return user.id


async def test_pressers_are_resolved_stored_and_unmatched_names_reported(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        owner = await _seed_user(session, TENANT_ZERO_ID, "owner")
        agent, client_row = await _seed_agent(
            session, TENANT_ZERO_ID, owner.id, "deploybot"
        )
        room = await _seed_room(session, TENANT_ZERO_ID, owner.id, "Deploys")
        await _join_agent(session, TENANT_ZERO_ID, room, agent, client_row)
        elena = await _member(session, room, "Elena")
        marcus = await _linked_account(session, room, "marcus_dc", "Marcus")
        await _linked_account(session, room, "ghost", None)
        await session.commit()
    assert marcus is not None

    process = process_on(session_factory)
    core = _build_agent_core(
        session_factory,
        agent=agent,
        client_row=client_row,
        transport=process.transport(client_row),
    )
    init_operations_protocol(core)
    caller = CallContext(
        agent_id=agent.id,
        session_key="conn-1",
        session=CallerSession(
            id="sess-a",
            host_id="h",
            epoch="e",
            room_id=room.id,
            placed_by_controller=False,
        ),
    )
    try:
        with tenant_scope(TENANT_ZERO_ID), call_context(caller):
            named = await definitions.post_message(
                "Ship 1.4.2? Elena or Marcus decides.",
                ui=_card(
                    {"pressers": ["elena", "@Marcus", "ghost", "Nobody"]},
                    {"pressers": ["marcus_dc"]},
                ),
            )
            open_card = await definitions.post_message("Ship 1.4.3?", ui=_card({}, {}))
    finally:
        init_operations_protocol(None)  # type: ignore[arg-type]

    assert named["pressers_unmatched"] == ["ghost", "Nobody"]
    assert "pressers_unmatched" not in open_card
    async with session_factory() as session:
        rows = {
            m.transport_event_id: m.content
            for m in (
                await session.execute(select(Message).where(Message.room_id == room.id))
            ).scalars()
        }
    stored = rows[named["event_id"]]
    assert stored[UI_PRESSERS_KEY] == {
        "approve": sorted([elena, marcus]),
        "reject": [marcus],
    }
    assert stored[UI_CONTENT_KEY]["elements"]["a"]["props"]["pressers"] == [
        "elena",
        "@Marcus",
        "ghost",
        "Nobody",
    ]
    assert UI_PRESSERS_KEY not in rows[open_card["event_id"]]


async def test_a_card_whose_names_all_match_nobody_is_posted_and_said(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        owner = await _seed_user(session, TENANT_ZERO_ID, "owner")
        agent, client_row = await _seed_agent(
            session, TENANT_ZERO_ID, owner.id, "deploybot"
        )
        room = await _seed_room(session, TENANT_ZERO_ID, owner.id, "Deploys")
        await _join_agent(session, TENANT_ZERO_ID, room, agent, client_row)
        await session.commit()

    process = process_on(session_factory)
    core = _build_agent_core(
        session_factory,
        agent=agent,
        client_row=client_row,
        transport=process.transport(client_row),
    )
    init_operations_protocol(core)
    caller = CallContext(
        agent_id=agent.id,
        session_key="conn-1",
        session=CallerSession(
            id="sess-a",
            host_id="h",
            epoch="e",
            room_id=room.id,
            placed_by_controller=False,
        ),
    )
    try:
        with tenant_scope(TENANT_ZERO_ID), call_context(caller):
            posted = await definitions.post_message(
                "Ship?", ui=_card({"pressers": ["Elena"]}, {})
            )
    finally:
        init_operations_protocol(None)  # type: ignore[arg-type]

    assert posted["pressers_unmatched"] == ["Elena"]
    async with session_factory() as session:
        row = (
            await session.execute(
                select(Message).where(Message.transport_event_id == posted["event_id"])
            )
        ).scalar_one()
    assert row.content[UI_PRESSERS_KEY] == {"approve": [], "reject": []}
