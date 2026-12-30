"""`room_just_created` on `room.member_added`, through the real path that makes
a chat: the people and agents a chat is made with are additions to a room
being made, and someone its maker adds later is an addition to a room that
already existed.

The harness signs a person in with a header and binds nothing to the log
context, so each request is made inside the binding `gateway/auth.py` makes
for a signed-in person.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func, select, update

from switch_core.db.audit import AuditAction
from switch_core.db.models import AuditEvent, Room
from switch_core.logging_context import log_context
from tests.switch_core.gateway.conftest import _Harness


async def _additions(chats: _Harness, room_id: str) -> list[AuditEvent]:
    async with chats.factory() as session:
        return list(
            (
                await session.execute(
                    select(AuditEvent)
                    .where(
                        AuditEvent.action == AuditAction.ROOM_MEMBER_ADDED.value,
                        AuditEvent.target_id == room_id,
                    )
                    .order_by(AuditEvent.occurred_at)
                )
            )
            .scalars()
            .all()
        )


async def test_a_chat_s_first_members_are_additions_to_a_room_being_made(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    with log_context(user_id=chats.alice.id):
        room_id = await chats.new_chat(chats.alice, agent, "c1")

    additions = await _additions(chats, room_id)

    assert {(event.details or {})["client_type"] for event in additions} == {
        "agent",
        "member",
    }
    for event in additions:
        assert event.actor_user_id == chats.alice.id
        assert (event.details or {})["room_just_created"] is True


async def test_someone_the_maker_adds_ten_minutes_later_joins_an_existing_room(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    with log_context(user_id=chats.alice.id):
        room_id = await chats.new_chat(chats.alice, agent, "c1")
    made_with = len(await _additions(chats, room_id))
    async with chats.factory() as session:
        await session.execute(
            update(Room)
            .where(Room.id == room_id)
            .values(created_at=func.now() - timedelta(minutes=10))
        )
        await session.commit()

    with log_context(user_id=chats.alice.id):
        response = await chats.invite(chats.alice, room_id, chats.bob)
    assert response.status_code == 200, response.text

    [later] = (await _additions(chats, room_id))[made_with:]
    assert later.actor_user_id == chats.alice.id
    assert later.details is not None
    assert later.details["user_id"] == chats.bob.id
    assert later.details["room_just_created"] is False
