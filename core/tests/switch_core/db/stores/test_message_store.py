"""`MessageStore.rooms_past` against real Postgres: event-type filtering and
queries over more rooms than Postgres allows bind parameters (32,767).
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Message, Room
from switch_core.db.stores.message_store import MessageStore


async def _make_room(session: AsyncSession, name: str) -> Room:
    room = Room(
        transport_room_id=f"!{name}-{uuid.uuid4().hex[:8]}:test",
        name=name,
        description=f"{name} desc",
    )
    session.add(room)
    await session.flush()
    return room


def _message(room_id: str, event_id: str, **overrides: object) -> Message:
    fields: dict[str, object] = {
        "room_id": room_id,
        "transport_event_id": event_id,
        "sender_id": "@sender:test",
        "event_type": "m.room.message",
        "msgtype": "m.text",
        "body": f"body of {event_id}",
        "content": {"msgtype": "m.text", "body": f"body of {event_id}"},
    }
    fields.update(overrides)
    return Message(**fields)


class TestRoomsPast:
    async def test_names_only_the_rooms_with_a_row_after_their_cursor(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        store = MessageStore()
        async with session_factory() as session:
            moved = await _make_room(session, "moved")
            still = await _make_room(session, "still")
            for room in (moved, still):
                await store.create(session, _message(room.id, f"$a-{room.id}"), [])
            await store.create(session, _message(moved.id, "$b"), [])
            await session.commit()

            past = await store.rooms_past(session, {moved.id: 1, still.id: 1})

        assert past == {moved.id}

    async def test_with_types_only_a_row_of_those_types_counts(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        store = MessageStore()
        command = "com.switch.command"
        async with session_factory() as session:
            room = await _make_room(session, "chatty")
            await store.create(session, _message(room.id, "$chat"), [])
            await session.commit()

            chat_only = await store.rooms_past(session, {room.id: 0}, types=[command])
            await store.create(
                session, _message(room.id, "$cmd", event_type=command), []
            )
            await session.commit()
            with_command = await store.rooms_past(
                session, {room.id: 0}, types=[command]
            )

        assert chat_only == set()
        assert with_command == {room.id}

    async def test_asks_about_more_rooms_than_a_statement_has_parameters(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A reader in every room of a workspace can watch tens of thousands."""
        store = MessageStore()
        async with session_factory() as session:
            room = await _make_room(session, "one-of-many")
            await store.create(session, _message(room.id, "$x"), [])
            await session.commit()
            cursors = {str(uuid.uuid4()): 0 for _ in range(40_000)}
            cursors[room.id] = 0

            past = await store.rooms_past(session, cursors)

        assert past == {room.id}
