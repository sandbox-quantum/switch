"""A room's items through `/chats/{room_id}/items`, against real Postgres,
through the shared chats harness.

The people in a room place items there, list them, take them out and get
passes to them; nobody else does. Every change reaches the room's chat
streams as an `item` frame (`item.removed` once it is gone), and as nothing
else: it is not a message on the messages page or the stream, it is not
unread and it is not the last message, no agent is handed it, and an agent's
read of the room does not show it.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from sqlalchemy import func, select

from switch_core.chats.service import ChatError
from switch_core.clients.consumer import Consumer
from switch_core.clients.workspace_consumer import WorkspaceConsumer
from switch_core.db.models import AgentEventRow, Client, Message, User
from switch_core.db.stores.message_store import MessageStore
from switch_core.gateway.auth import get_current_user
from switch_core.gateway.chats import chat_error_response
from switch_core.gateway.chats import router as chats_router
from switch_core.gateway.dependencies import get_config
from switch_core.gateway.plugins import plugin_error_response
from switch_core.gateway.room_items import router as room_items_router
from switch_core.messages.recorded_types import ITEM_EVENT_TYPE
from switch_core.plugins.bundle import PluginManifest
from switch_core.plugins.item_files import FileLimits, ItemFiles
from switch_core.plugins.items import KnownPlugin, RoomItems
from switch_core.plugins.manifest import PluginError
from switch_core.plugins.passes import verify_pass
from switch_core.plugins.service import Plugins
from switch_core.plugins.urls import installed_app_urls
from switch_core.transport import InboundCustomEvent, RoomRef
from tests.conftest import TEST_KEYRING
from tests.routing import router_on
from tests.switch_core.gateway.conftest import _Harness, _user
from tests.switch_core.gateway.test_chats_room_kind import _chat_stream

TENANT = "00000000-0000-0000-0000-000000000000"
TYPES = [
    {
        "name": "design",
        "instructions": "Open the design with the pass.",
        "accesses": ["read", "write"],
    }
]


class _World(SimpleNamespace):
    chats: _Harness
    client: httpx.AsyncClient
    items: RoomItems
    plugin: KnownPlugin

    def as_user(self, user: User) -> dict[str, str]:
        return {"x-user": user.id}

    async def create(self, user: User, room_id: str, **body: Any) -> httpx.Response:
        return await self.client.post(
            f"/chats/{room_id}/items",
            json={"plugin": "store", "type": "design", "title": "Home", **body},
            headers=self.as_user(user),
        )

    async def listed(self, user: User, room_id: str) -> httpx.Response:
        return await self.client.get(
            f"/chats/{room_id}/items", headers=self.as_user(user)
        )

    async def pass_for(
        self, user: User, room_id: str, item_id: str, access: str
    ) -> httpx.Response:
        return await self.client.post(
            f"/chats/{room_id}/items/{item_id}/pass",
            json={"access": access},
            headers=self.as_user(user),
        )

    async def change(self, item_id: str, revision: int, **fields: Any) -> bool:
        return await self.items.apply_change(
            self.plugin,
            item_id=item_id,
            revision=revision,
            summary=fields.get("summary"),
            title=fields.get("title"),
        )

    async def rows(self, room_id: str) -> list[Message]:
        async with self.chats.factory() as session:
            result = await session.execute(
                select(Message)
                .where(
                    Message.room_id == room_id, Message.event_type == ITEM_EVENT_TYPE
                )
                .order_by(Message.seq)
            )
            return list(result.scalars().all())


@pytest.fixture
async def world(chats: _Harness) -> AsyncIterator[_World]:
    items = RoomItems(
        session_factory=chats.factory,
        router=router_on(chats.factory),
        keyring=TEST_KEYRING,
        apps_url=None,
    )
    plugins = Plugins(
        session_factory=chats.factory,
        keyring=TEST_KEYRING,
        urls=installed_app_urls(chats.factory, enabled=True, apps_url=None),
        apps_url=None,
    )
    async with chats.factory() as session:
        session.add(
            Client(
                type="admin",
                transport_user_id="@switch-admin:switch.test",
                display_name="admin",
            )
        )
        installed = await plugins.install(
            session,
            PluginManifest.model_validate(
                {
                    "slug": "store",
                    "name": "Store",
                    "items": {"baseUrl": "http://127.0.0.1:8100", "types": TYPES},
                }
            ),
            created_by=chats.admin.id,
        )
        await session.commit()
        known = items.known(installed.plugin)
        assert known is not None

    app = FastAPI()
    app.state.chat_service = chats.service
    app.state.room_items = items
    app.state.item_files = ItemFiles(
        room_items=items,
        session_factory=chats.factory,
        object_store=None,
        limits=FileLimits(
            through_switch_max_bytes=1024,
            object_max_bytes=1024,
            item_max_files=10,
        ),
    )
    app.add_exception_handler(ChatError, chat_error_response)
    app.add_exception_handler(PluginError, plugin_error_response)
    app.include_router(chats_router, prefix="/chats")
    app.include_router(room_items_router, prefix="/chats")

    async def user_from_header(request: Request) -> User:
        async with chats.factory() as session:
            user = await session.get(User, request.headers["x-user"])
            assert user is not None
            return user

    app.dependency_overrides[get_current_user] = user_from_header
    app.dependency_overrides[get_config] = lambda: SimpleNamespace(feature_flags={})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://switch.test"
    ) as client:
        yield _World(chats=chats, client=client, items=items, plugin=known)


async def _room(world: _World) -> str:
    chats = world.chats
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await chats.new_chat(chats.alice, agent, "c1")
    assert (await chats.invite(chats.alice, room_id, chats.bob)).status_code == 200
    return room_id


def _code(response: httpx.Response) -> str:
    return str(response.json()["detail"]["code"])


async def test_the_people_in_a_room_place_list_and_remove_its_items(
    world: _World,
) -> None:
    chats = world.chats
    room_id = await _room(world)

    created = await world.create(
        chats.alice, room_id, ref="design-1", summary={"pages": 2}
    )
    assert created.status_code == 200, created.text
    item = created.json()["item"]
    assert {k: v for k, v in item.items() if k not in ("itemId", "updatedAt")} == {
        "roomId": room_id,
        "plugin": {
            "slug": "store",
            "name": "Store",
            "baseUrl": "http://127.0.0.1:8100",
            "kept": False,
        },
        "type": "design",
        "ref": "design-1",
        "title": "Home",
        "summary": {"pages": 2},
        "revision": 0,
    }

    listed = await world.listed(chats.bob, room_id)
    assert listed.status_code == 200
    assert listed.json()["items"] == [item]

    removed = await world.client.delete(
        f"/chats/{room_id}/items/{item['itemId']}", headers=world.as_user(chats.bob)
    )
    assert removed.status_code == 204
    assert (await world.listed(chats.alice, room_id)).json()["items"] == []
    again = await world.client.delete(
        f"/chats/{room_id}/items/{item['itemId']}", headers=world.as_user(chats.bob)
    )
    assert again.status_code == 404
    assert _code(again) == "NO_SUCH_ITEM"


async def test_an_item_without_a_ref_is_given_one(world: _World) -> None:
    room_id = await _room(world)
    created = await world.create(world.chats.alice, room_id)
    assert created.status_code == 200, created.text
    assert len(created.json()["item"]["ref"]) == 32


async def test_someone_outside_the_room_can_do_nothing_with_its_items(
    world: _World,
) -> None:
    chats = world.chats
    room_id = await _room(world)
    item_id = (await world.create(chats.alice, room_id)).json()["item"]["itemId"]
    async with chats.factory() as session:
        dave = await _user(session, "dave", "member")
        await session.commit()

    members = await world.client.get(
        f"/chats/{room_id}/members", headers=world.as_user(dave)
    )
    assert members.status_code in (403, 404)
    for response in (
        await world.listed(dave, room_id),
        await world.create(dave, room_id),
        await world.pass_for(dave, room_id, item_id, "read"),
        await world.client.delete(
            f"/chats/{room_id}/items/{item_id}", headers=world.as_user(dave)
        ),
    ):
        assert response.status_code == members.status_code, response.text
        assert _code(response) == _code(members)
    assert len((await world.listed(chats.alice, room_id)).json()["items"]) == 1


async def test_an_unknown_plugin_type_or_taken_ref_is_refused(world: _World) -> None:
    chats = world.chats
    room_id = await _room(world)

    no_plugin = await world.create(chats.alice, room_id, plugin="nothing")
    assert (no_plugin.status_code, _code(no_plugin)) == (404, "NO_SUCH_PLUGIN")
    no_type = await world.create(chats.alice, room_id, type="molecule")
    assert (no_type.status_code, _code(no_type)) == (422, "NO_SUCH_ITEM_TYPE")
    assert (await world.create(chats.alice, room_id, ref="r1")).status_code == 200
    taken = await world.create(chats.alice, room_id, ref="r1")
    assert (taken.status_code, _code(taken)) == (409, "ITEM_EXISTS")
    too_big = await world.create(chats.alice, room_id, summary={"x": "y" * 5000})
    assert (too_big.status_code, _code(too_big)) == (413, "SUMMARY_TOO_LARGE")


async def test_a_member_gets_a_pass_the_plugin_can_check(world: _World) -> None:
    chats = world.chats
    room_id = await _room(world)
    item = (await world.create(chats.alice, room_id, ref="d1")).json()["item"]

    for access in ("read", "write"):
        response = await world.pass_for(chats.bob, room_id, item["itemId"], access)
        assert response.status_code == 200, response.text
        body = response.json()
        assert set(body) == {"pass", "url", "expiresAt"}
        assert body["url"] == "http://127.0.0.1:8100"
        claims = verify_pass(world.plugin.secret, body["pass"], int(time.time()))
        assert (
            claims.plugin,
            claims.tenant,
            claims.room,
            claims.item,
            claims.ref,
            claims.type,
            claims.access,
            claims.sub,
            claims.sub_kind,
        ) == (
            world.plugin.id,
            TENANT,
            room_id,
            item["itemId"],
            "d1",
            "design",
            access,
            chats.bob.id,
            "user",
        )
        assert claims.exp - claims.iat == 300

    other = await world.pass_for(chats.bob, room_id, item["itemId"], "admin")
    assert (other.status_code, _code(other)) == (422, "NO_SUCH_ACCESS")


async def test_no_pass_is_given_for_an_item_of_another_room(world: _World) -> None:
    chats = world.chats
    room_id = await _room(world)
    agent = await chats.agent("other", owner=chats.bob)
    elsewhere = await chats.new_chat(chats.bob, agent, "c2")
    item_id = (await world.create(chats.bob, elsewhere)).json()["item"]["itemId"]

    refused = await world.pass_for(chats.alice, room_id, item_id, "read")
    assert (refused.status_code, _code(refused)) == (404, "NO_SUCH_ITEM")


async def test_an_archived_room_takes_no_new_item(world: _World) -> None:
    chats = world.chats
    room_id = await _room(world)
    archived = await chats.client.post(
        f"/chats/{room_id}/archive", headers=chats.as_user(chats.alice)
    )
    assert archived.status_code == 204
    refused = await world.create(chats.alice, room_id)
    assert (refused.status_code, _code(refused)) == (409, "ROOM_READ_ONLY")
    assert (await world.listed(chats.alice, room_id)).json()["items"] == []


async def test_the_chat_stream_sends_each_change_as_an_item_frame(
    world: _World,
) -> None:
    chats = world.chats
    room_id = await _room(world)
    async with chats.factory() as session:
        head = int(
            await session.scalar(
                select(func.max(Message.seq)).where(Message.room_id == room_id)
            )
            or 0
        )
    stream = _chat_stream(chats, chats.bob, {room_id: head}, None)
    try:
        await stream.until_ready()
        item = (await world.create(chats.alice, room_id, ref="d1")).json()["item"]
        await chats.listener.ring(room_id)
        name, frame = await stream.next()
        assert name == "item"
        assert frame["roomId"] == room_id
        assert frame["item"]["itemId"] == item["itemId"]
        assert frame["item"]["revision"] == 0
        placed_seq = frame["seq"]

        assert await world.change(item["itemId"], 1, summary={"pages": 4})
        await chats.listener.ring(room_id)
        name, frame = await stream.next()
        assert name == "item"
        assert frame["seq"] > placed_seq
        assert (frame["item"]["revision"], frame["item"]["summary"]) == (
            1,
            {"pages": 4},
        )

        removed = await world.client.delete(
            f"/chats/{room_id}/items/{item['itemId']}",
            headers=world.as_user(chats.alice),
        )
        assert removed.status_code == 204
        await chats.listener.ring(room_id)
        name, frame = await stream.next()
        assert name == "item.removed"
        assert set(frame) == {"roomId", "seq", "itemId"}
        assert (frame["roomId"], frame["itemId"]) == (room_id, item["itemId"])

        with pytest.raises(TimeoutError):
            await stream.next(timeout=0.3)
    finally:
        await stream.close()


async def test_a_stream_catching_up_sends_item_frames_and_no_message_for_them(
    world: _World,
) -> None:
    chats = world.chats
    room_id = await _room(world)
    assert (await chats.send(chats.alice, room_id, "s1", "hello")).status_code == 200
    item_id = (await world.create(chats.alice, room_id)).json()["item"]["itemId"]
    assert await world.change(item_id, 3, title="Renamed")

    stream = _chat_stream(chats, chats.bob, {room_id: 0}, None)
    try:
        frames = await stream.until_ready()
    finally:
        await stream.close()
    messages = [frame for name, frame in frames if name == "message"]
    items = [frame for name, frame in frames if name == "item"]
    assert "hello" in [message["body"] for message in messages]
    item_seqs = {row.seq for row in await world.rows(room_id)}
    assert len(item_seqs) == 2
    assert not item_seqs & {message["seq"] for message in messages}
    assert [frame["seq"] for frame in items] == sorted(item_seqs)
    assert {frame["item"]["title"] for frame in items} == {"Renamed"}


async def test_an_item_change_is_no_message_unread_or_preview(world: _World) -> None:
    chats = world.chats
    room_id = await _room(world)
    assert (await chats.send(chats.alice, room_id, "s1", "hello")).status_code == 200

    async def bobs_view() -> tuple[int, str | None]:
        listed = await chats.client.get("/chats", headers=chats.as_user(chats.bob))
        [chat] = listed.json()["chats"]
        last = chat["lastMessage"]
        return chat["unreadCount"], last["preview"] if last else None

    before = await bobs_view()
    page_before = await chats.client.get(
        f"/chats/{room_id}/messages", headers=chats.as_user(chats.bob)
    )
    item_id = (await world.create(chats.alice, room_id)).json()["item"]["itemId"]
    assert await world.change(item_id, 1, summary={"pages": 1})
    assert len(await world.rows(room_id)) == 2

    assert await bobs_view() == before == (1, "hello")
    page = await chats.client.get(
        f"/chats/{room_id}/messages", headers=chats.as_user(chats.bob)
    )
    assert page.json()["messages"] == page_before.json()["messages"]


async def test_a_hidden_chat_stays_hidden_through_item_changes(world: _World) -> None:
    chats = world.chats
    room_id = await _room(world)
    hidden = await chats.client.put(
        f"/chats/{room_id}/hidden", headers=chats.as_user(chats.bob)
    )
    assert hidden.status_code == 204
    item_id = (await world.create(chats.alice, room_id)).json()["item"]["itemId"]
    assert await world.change(item_id, 1)
    listed = await chats.client.get("/chats", headers=chats.as_user(chats.bob))
    assert listed.json()["chats"] == []


async def test_no_agent_is_handed_an_item_change_nor_reads_it(world: _World) -> None:
    chats = world.chats
    room_id = await _room(world)

    async def agent_events() -> int:
        async with chats.factory() as session:
            return int(
                await session.scalar(
                    select(func.count())
                    .select_from(AgentEventRow)
                    .where(AgentEventRow.room_id == room_id)
                )
                or 0
            )

    before = await agent_events()
    item_id = (await world.create(chats.alice, room_id)).json()["item"]["itemId"]
    assert await world.change(item_id, 1)
    assert await agent_events() == before

    store = MessageStore()
    async with chats.factory() as session:
        timeline = await store.list_timeline(
            session, room_id, limit=100, since=None, before=None
        )
        top_level = await store.list_top_level_newest_first(session, room_id, limit=100)
    assert ITEM_EVENT_TYPE not in {row.event_type for row in timeline}
    assert ITEM_EVENT_TYPE not in {row.event_type for row in top_level}


async def test_a_messaging_platform_is_never_told_of_an_item_change(
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert WorkspaceConsumer.on_item_change is Consumer.on_item_change
    consumer: Consumer[Any] = Consumer(
        actor=SimpleNamespace(transport_user_id="@bridge:switch.test")  # type: ignore[arg-type]
    )
    event = InboundCustomEvent(
        room_id="!room:switch.test",
        event_id="$item",
        sender="@switch-admin:switch.test",
        timestamp=0,
        content={"item_id": "i1", "revision": 2, "removed": False},
        seq=7,
        event_type=ITEM_EVENT_TYPE,
        thread_root_id=None,
    )
    with caplog.at_level("WARNING"):
        await consumer._handle_custom_event(RoomRef(room_id="!room:switch.test"), event)
    assert caplog.records == []
