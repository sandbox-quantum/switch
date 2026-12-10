"""What a room no messaging app carries is told when it is made for people
and when someone is added to it: the line that makes the room unread for the
people in it. Against real Postgres, through the shared harness, with an
admin client that records what it is asked to post."""

from __future__ import annotations

import pytest

from switch_core.clients.actor import SystemActor
from switch_core.clients.admin_messages import AdminMessageType
from switch_core.db.models import Room
from tests.switch_core.gateway.conftest import _Harness
from tests.switch_core.gateway.test_chats_agent_created import _create


class _Admin(SystemActor):
    """The workspace's admin client, keeping each notice instead of sending it."""

    def __init__(self) -> None:  # noqa: D107 - test double, no super().__init__
        self.told: list[tuple[str, str, AdminMessageType]] = []
        self.fails = False

    async def send_admin(  # type: ignore[override]
        self,
        room_id: str,
        body: str,
        *,
        message_type: AdminMessageType,
        thread_root_id: str | None,
        mentions: list[str] | None = None,
        extra_content: dict[str, object] | None = None,
    ) -> str | None:
        if self.fails:
            raise RuntimeError("the transport is down")
        self.told.append((room_id, body, message_type))
        return "$told"


@pytest.fixture
def admin(chats: _Harness, monkeypatch: pytest.MonkeyPatch) -> _Admin:
    running = _Admin()
    monkeypatch.setattr(chats.room_service, "_admin", lambda tenant_id: running)
    return running


async def _lines(chats: _Harness, admin: _Admin, room_id: str) -> list[str]:
    async with chats.factory() as session:
        room = await session.get(Room, room_id)
    assert room is not None
    assert {kind for _, _, kind in admin.told} <= {AdminMessageType.ROOM_MEMBERSHIP}
    return [body for where, body, _ in admin.told if where == room.transport_room_id]


async def test_a_room_an_agent_makes_says_who_made_it_and_with_whom(
    chats: _Harness, admin: _Admin
) -> None:
    buddy = await chats.agent("buddy", owner=chats.alice)

    room = (await _create(chats, buddy, user_names=[chats.bob.name])).room

    assert await _lines(chats, admin, room.id) == [
        "buddy created this room with alice and bob."
    ]


async def test_a_direct_chat_someone_starts_themselves_says_nothing(
    chats: _Harness, admin: _Admin
) -> None:
    helper = await chats.agent("helper", owner=chats.alice)

    room_id = await chats.new_chat(chats.alice, helper, "c1")

    assert await _lines(chats, admin, room_id) == []


async def test_a_person_added_from_console_is_named_once(
    chats: _Harness, admin: _Admin
) -> None:
    helper = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, helper, "c1")

    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200

    assert await _lines(chats, admin, room_id) == ["bob was added to this room."]


async def test_people_an_agent_adds_later_are_named(
    chats: _Harness, admin: _Admin
) -> None:
    buddy = await chats.agent("buddy", owner=chats.alice)
    room = (await _create(chats, buddy)).room
    admin.told.clear()

    missed = await chats.room_service.add_users_to_room(
        room.id, [chats.bob.name, "nobody"]
    )

    assert missed == ["nobody"]
    assert await _lines(chats, admin, room.id) == ["bob was added to this room."]


async def test_an_agent_added_is_named_by_what_people_see(
    chats: _Harness, admin: _Admin
) -> None:
    helper = await chats.agent("helper", owner=chats.alice)
    second = await chats.agent("second", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, helper, "c1")

    added = await chats.client.post(
        f"/chats/{room_id}/agents",
        json={"agentId": second.id},
        headers=chats.as_user(chats.alice),
    )

    assert added.status_code == 200, added.text
    assert await _lines(chats, admin, room_id) == ["second was added to this room."]


async def test_a_line_that_cannot_be_posted_leaves_the_add_standing(
    chats: _Harness, admin: _Admin
) -> None:
    helper = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, helper, "c1")
    admin.fails = True

    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200

    listed = await chats.client.get("/chats", headers=chats.as_user(chats.bob))
    assert room_id in {chat["roomId"] for chat in listed.json()["chats"]}
