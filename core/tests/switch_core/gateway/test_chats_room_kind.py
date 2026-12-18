"""Rooms of a client app's own kind — against real Postgres, through the
shared harness.

A client app that makes its rooms with a `roomKind` lists only rooms of that
kind; every listing that names no kind (Switch Console's) leaves them out, on
the list routes, page by page, and on both event streams alike.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest

from switch_core.chats import ROOM_KIND_KEY
from switch_core.db.models import Agent, Room, User
from switch_core.db.stores.room_store import RoomStore
from switch_core.decision.routing import RoomRouting, RoutingMode
from switch_core.gateway.chats import (
    _activity_frames,
    chat_activity_events,
    chat_events,
)
from tests.switch_core.gateway.conftest import _Harness
from tests.switch_core.gateway.test_chats_agent_created import _create
from tests.switch_core.gateway.test_chats_routes import _step, _turn_change

TENANT = "00000000-0000-0000-0000-000000000000"
MENTIONS_ONLY = RoomRouting(RoutingMode.MENTIONS_ONLY, None)


async def _kinded_chat(
    chats: _Harness, user: User, agent: Agent, request_id: str, room_kind: str
) -> str:
    response = await chats.client.post(
        "/chats",
        json={"agentIds": [agent.id], "requestId": request_id, "roomKind": room_kind},
        headers=chats.as_user(user),
    )
    assert response.status_code == 200, response.text
    assert response.json()["chat"]["roomKind"] == room_kind
    return str(response.json()["chat"]["roomId"])


async def _listed(chats: _Harness, user: User, query: str = "") -> list[str]:
    response = await chats.client.get(f"/chats{query}", headers=chats.as_user(user))
    assert response.status_code == 200, response.text
    return [chat["roomId"] for chat in response.json()["chats"]]


async def _paged(chats: _Harness, user: User, params: dict[str, Any]) -> list[str]:
    """Every chat `GET /chats` lists with `params`, one room a page."""
    seen: list[str] = []
    cursor: str | None = None
    while True:
        response = await chats.client.get(
            "/chats",
            params={**params, "limit": 1, **({"cursor": cursor} if cursor else {})},
            headers=chats.as_user(user),
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert len(body["chats"]) <= 1
        seen.extend(chat["roomId"] for chat in body["chats"])
        cursor = body["nextCursor"]
        if cursor is None:
            return seen


async def _routing(chats: _Harness, room_id: str) -> RoomRouting | None:
    async with chats.factory() as session:
        return await RoomStore().routing_choice(session, room_id)


async def _kind_of(chats: _Harness, room_id: str) -> str | None:
    async with chats.factory() as session:
        room = await session.get(Room, room_id)
        assert room is not None
        return (room.metadata_ or {}).get(ROOM_KIND_KEY)


class _Events:
    def __init__(self, stream: AsyncIterator[bytes]) -> None:
        self.stream = stream

    async def next(self, timeout: float = 3.0) -> tuple[str, Any]:
        while True:
            frame = (await asyncio.wait_for(anext(self.stream), timeout)).decode()
            if frame.startswith(":"):
                continue
            event_line, data_line = frame.strip().split("\n")
            return event_line.removeprefix("event: "), json.loads(
                data_line.removeprefix("data: ")
            )

    async def until_ready(self) -> list[tuple[str, Any]]:
        frames = []
        while (frame := await self.next())[0] != "ready":
            frames.append(frame)
        return frames

    async def close(self) -> None:
        await self.stream.aclose()  # type: ignore[attr-defined]


async def _always_current() -> bool:
    return True


def _chat_stream(
    chats: _Harness, user: User, after: dict[str, int], room_kind: str | None
) -> _Events:
    return _Events(
        chat_events(
            chats.service,
            TENANT,
            user,
            after,
            room_kind=room_kind,
            ping_seconds=60.0,
            recheck_seconds=60.0,
            reread_seconds=60.0,
            session_current=_always_current,
        )
    )


def _activity_stream(chats: _Harness, user: User, room_kind: str | None) -> _Events:
    return _Events(
        chat_activity_events(
            chats.service,
            TENANT,
            user,
            room_kind=room_kind,
            ping_seconds=60.0,
            recheck_seconds=60.0,
            reread_seconds=60.0,
            queue_max=64,
            session_current=_always_current,
        )
    )


async def test_a_room_kind_lists_only_where_that_kind_is_asked_for(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    plain = await chats.new_chat(chats.alice, agent, "c1")
    lab = await _kinded_chat(chats, chats.alice, agent, "c2", "lab-app")
    other = await _kinded_chat(chats, chats.alice, agent, "c3", "other")

    assert await _listed(chats, chats.alice) == [plain]
    assert await _listed(chats, chats.alice, "?roomKind=lab-app") == [lab]
    assert await _listed(chats, chats.alice, "?roomKind=other") == [other]
    assert await _listed(chats, chats.alice, "?roomKind=nothing") == []

    [summary] = (
        await chats.client.get("/chats", headers=chats.as_user(chats.alice))
    ).json()["chats"]
    assert summary["roomKind"] is None

    page = await chats.client.get(
        f"/chats/{lab}/messages", headers=chats.as_user(chats.alice)
    )
    assert page.status_code == 200


async def test_every_page_of_the_chat_list_keeps_to_its_kind(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    plain: list[str] = []
    lab: list[str] = []
    for index in range(3):
        plain.append(await chats.new_chat(chats.alice, agent, f"p{index}"))
        lab.append(
            await _kinded_chat(chats, chats.alice, agent, f"k{index}", "lab-app")
        )

    assert await _paged(chats, chats.alice, {}) == plain
    assert await _paged(chats, chats.alice, {"roomKind": "lab-app"}) == lab


async def test_archived_chats_are_filtered_by_kind_too(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    plain = await chats.new_chat(chats.alice, agent, "c1")
    lab = await _kinded_chat(chats, chats.alice, agent, "c2", "lab-app")
    for room_id in (plain, lab):
        archived = await chats.client.post(
            f"/chats/{room_id}/archive", headers=chats.as_user(chats.alice)
        )
        assert archived.status_code == 204, archived.text

    async def archived(query: str) -> list[str]:
        response = await chats.client.get(
            f"/chats/archived{query}", headers=chats.as_user(chats.alice)
        )
        assert response.status_code == 200, response.text
        return [chat["roomId"] for chat in response.json()["chats"]]

    assert await archived("") == [plain]
    assert await archived("?roomKind=lab-app") == [lab]


@pytest.mark.parametrize("room_kind", ["Lab", "lab app", "-lab", "x" * 41, ""])
async def test_a_room_kind_must_be_a_short_lowercase_slug(
    chats: _Harness, room_kind: str
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    created = await chats.client.post(
        "/chats",
        json={"agentIds": [agent.id], "requestId": "c1", "roomKind": room_kind},
        headers=chats.as_user(chats.alice),
    )
    assert created.status_code == 422
    assert created.json()["detail"]["code"] == "BAD_ROOM_KIND"

    for path in ("/chats", "/chats/archived"):
        listed = await chats.client.get(
            path, params={"roomKind": room_kind}, headers=chats.as_user(chats.alice)
        )
        assert listed.status_code == 422
        assert listed.json()["detail"]["code"] == "BAD_ROOM_KIND"


async def test_a_retried_create_must_repeat_its_room_kind(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    room_id = await _kinded_chat(chats, chats.alice, agent, "c1", "lab-app")
    assert await _kinded_chat(chats, chats.alice, agent, "c1", "lab-app") == room_id

    changed = await chats.client.post(
        "/chats",
        json={"agentIds": [agent.id], "requestId": "c1"},
        headers=chats.as_user(chats.alice),
    )
    assert changed.status_code == 409, changed.text


async def test_each_chat_stream_follows_only_the_rooms_of_its_kind(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    plain = await chats.new_chat(chats.alice, agent, "c1")
    lab = await _kinded_chat(chats, chats.alice, agent, "c2", "lab-app")

    console = _chat_stream(chats, chats.alice, {}, None)
    app = _chat_stream(chats, chats.alice, {}, "lab-app")
    try:
        assert [(n, d["roomId"]) for n, d in await console.until_ready()] == [
            ("chat", plain)
        ]
        [(name, summary)] = await app.until_ready()
        assert (name, summary["roomId"], summary["roomKind"]) == (
            "chat",
            lab,
            "lab-app",
        )

        for room_id, txn in ((lab, "s1"), (plain, "s2")):
            sent = await chats.send(chats.alice, room_id, txn, f"hello {txn}")
            assert sent.status_code == 200, sent.text
            await chats.listener.ring(room_id)

        name, message = await app.next()
        assert (name, message["roomId"], message["body"]) == (
            "message",
            lab,
            "hello s1",
        )
        name, message = await console.next()
        assert (name, message["roomId"], message["body"]) == (
            "message",
            plain,
            "hello s2",
        )
        with pytest.raises(TimeoutError):
            await app.next(timeout=0.3)
        with pytest.raises(TimeoutError):
            await console.next(timeout=0.3)
    finally:
        await console.close()
        await app.close()


async def test_a_room_of_another_kind_named_in_after_is_removed(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    lab = await _kinded_chat(chats, chats.alice, agent, "c1", "lab-app")

    console = _chat_stream(chats, chats.alice, {lab: 0}, None)
    try:
        assert await console.until_ready() == [
            ("chat.removed", {"roomId": lab, "reason": "access"})
        ]
    finally:
        await console.close()


async def test_each_activity_stream_follows_only_the_rooms_of_its_kind(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    plain = await chats.new_chat(chats.alice, agent, "c1")
    lab = await _kinded_chat(chats, chats.alice, agent, "c2", "lab-app")
    console = _activity_stream(chats, chats.alice, None)
    app = _activity_stream(chats, chats.alice, "lab-app")
    try:
        assert (await console.next())[0] == "ready"
        assert (await app.next())[0] == "ready"

        await _step(chats, agent, lab, "t1", "turn", 1)
        await _step(chats, agent, plain, "t2", "turn", 1)
        for room_id, turn_id in ((lab, "t1"), (plain, "t2")):
            await chats.activity.change(_turn_change(agent, room_id, turn_id))

        name, item = await app.next()
        assert (name, item["roomId"], item["turnId"]) == ("activity", lab, "t1")
        name, item = await console.next()
        assert (name, item["roomId"], item["turnId"]) == ("activity", plain, "t2")
        with pytest.raises(TimeoutError):
            await app.next(timeout=0.3)
        with pytest.raises(TimeoutError):
            await console.next(timeout=0.3)
    finally:
        await console.close()
        await app.close()


async def test_a_step_in_a_room_of_another_kind_is_not_read(
    chats: _Harness,
) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    lab = await _kinded_chat(chats, chats.alice, agent, "c1", "lab-app")
    await _step(chats, agent, lab, "t1", "turn", 1)

    async def frames(room_kind: str | None) -> list[bytes] | None:
        return await _activity_frames(
            chats.service,
            TENANT,
            chats.alice,
            room_kind,
            _turn_change(agent, lab, "t1"),
            {},
        )

    assert await frames(None) == []
    assert await frames("other") == []
    read = await frames("lab-app")
    assert read is not None and len(read) == 1


async def test_a_chat_can_start_with_follow_ups_off(chats: _Harness) -> None:
    agent = await chats.agent("helper", owner=chats.alice)
    plain = await chats.new_chat(chats.alice, agent, "c1")
    created = await chats.client.post(
        "/chats",
        json={
            "agentIds": [agent.id],
            "requestId": "c2",
            "roomKind": "lab-app",
            "followUps": False,
        },
        headers=chats.as_user(chats.alice),
    )
    assert created.status_code == 200, created.text
    quiet = created.json()["chat"]["roomId"]

    assert await _routing(chats, plain) is None
    assert await _routing(chats, quiet) == MENTIONS_ONLY


async def test_an_agent_makes_a_room_of_a_kind_its_owner_lists_there(
    chats: _Harness,
) -> None:
    agent = await chats.agent("buddy", owner=chats.alice)

    room = (await _create(chats, agent, room_kind="lab-app")).room

    assert await _kind_of(chats, room.id) == "lab-app"
    assert await _routing(chats, room.id) == MENTIONS_ONLY
    assert await _listed(chats, chats.alice, "?roomKind=lab-app") == [room.id]
    assert room.id not in await _listed(chats, chats.alice)


async def test_a_room_with_no_channel_made_from_a_room_of_a_kind_takes_it(
    chats: _Harness,
) -> None:
    agent = await chats.agent("buddy", owner=chats.alice)
    lab = await _kinded_chat(chats, chats.alice, agent, "c1", "lab-app")
    plain = await chats.new_chat(chats.alice, agent, "c2")

    from_lab = (await _create(chats, agent, name="From the app", from_room_id=lab)).room
    from_plain = (
        await _create(chats, agent, name="From a chat", from_room_id=plain)
    ).room

    assert await _kind_of(chats, from_lab.id) == "lab-app"
    assert await _routing(chats, from_lab.id) == MENTIONS_ONLY
    assert await _kind_of(chats, from_plain.id) is None
    assert await _routing(chats, from_plain.id) is None
