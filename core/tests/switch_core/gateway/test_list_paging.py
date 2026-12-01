"""The gateway's lists of rooms, agents, chats and API keys come a page at a
time, filtered and ordered in the query (`gateway/paging.py`)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import ApiKey, Room, User
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.room_group_store import RoomGroupStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway import paging
from switch_core.gateway.agents import router as agents_router
from switch_core.gateway.api_keys import router as api_keys_router
from switch_core.gateway.chats import router as chats_router
from switch_core.gateway.paging import (
    LIST_PAGE_MAX,
    NEXT_CURSOR_HEADER,
    decode_cursor,
    encode_cursor,
    next_cursor,
)
from switch_core.gateway.rooms import list_rooms
from switch_core.gateway.rooms import router as rooms_router
from tests.switch_core.gateway.agent_route_harness import add_agent, add_user
from tests.switch_core.gateway.conftest import _Harness
from tests.switch_core.gateway.test_api_keys_belong_to_their_owner import (
    _client as api_keys_client,
)
from tests.switch_core.gateway.test_api_keys_belong_to_their_owner import _key
from tests.switch_core.management.harness import add_member
from tests.switch_core.statement_counts import StatementCounts

SessionFactory = async_sessionmaker[AsyncSession]


# ── Every list ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("router", "path"),
    [
        (rooms_router, "/rooms"),
        (agents_router, "/agents"),
        (chats_router, "/chats"),
        (api_keys_router, "/api-keys"),
        (api_keys_router, "/api-keys/workspace"),
    ],
)
def test_every_list_takes_a_limit_up_to_the_maximum_and_a_cursor(
    router: Any, path: str
) -> None:
    app = FastAPI()
    prefix = "/" + path.strip("/").split("/")[0]
    app.include_router(router, prefix=prefix)
    parameters = {
        parameter["name"]: parameter["schema"]
        for parameter in app.openapi()["paths"][path]["get"]["parameters"]
    }
    assert parameters["limit"]["maximum"] == LIST_PAGE_MAX
    assert parameters["limit"]["default"] == LIST_PAGE_MAX
    assert "cursor" in parameters


def test_a_cursor_names_where_the_last_page_ended() -> None:
    created = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    assert decode_cursor(encode_cursor(created, "r1"), by_time=True) == (created, "r1")
    assert decode_cursor(encode_cursor("ada", "a1"), by_time=False) == ("ada", "a1")


@pytest.mark.parametrize("cursor", ["not a cursor", encode_cursor("ada", "a1")])
def test_a_cursor_this_list_did_not_hand_out_is_refused(cursor: str) -> None:
    with pytest.raises(HTTPException) as refused:
        decode_cursor(cursor, by_time=True)
    assert refused.value.status_code == 400


def test_a_first_page_cut_short_says_where_the_next_starts_and_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rows = [("a", "1"), ("b", "2"), ("c", "3")]
    with caplog.at_level(logging.WARNING, logger=paging.__name__):
        page, cursor = next_cursor(rows, 2, lambda row: row, what="rooms", cursor=None)
        whole, none = next_cursor(rows, 3, lambda row: row, what="rooms", cursor=None)
    assert page == rows[:2] and cursor == encode_cursor("b", "2")
    assert whole == rows and none is None
    assert len(caplog.records) == 1


# ── Rooms ────────────────────────────────────────────────────────────────────


async def _rooms(
    session_factory: SessionFactory,
    admin: User,
    *,
    limit: int,
    search: str | None = None,
) -> list[str]:
    """Every room `admin` may read, page by page, and how many pages."""
    names: list[str] = []
    cursor: str | None = None
    while True:
        response = Response()
        async with session_factory() as session:
            page = await list_rooms(
                session,
                RoomStore(),
                RoomGroupStore(),
                CollaborationBridgeStore(),
                ExternalUserStore(),
                UserStore(),
                admin,
                True,
                response,
                search=search,
                include_archived=False,
                limit=limit,
                cursor=cursor,
            )
        names.extend(room.name for room in page)
        cursor = response.headers.get(NEXT_CURSOR_HEADER)
        if cursor is None:
            return names


async def test_rooms_come_a_page_at_a_time_oldest_first(
    session_factory: SessionFactory,
) -> None:
    async with session_factory() as session:
        admin = await add_user(session, name="admin", role="admin")
        for n in range(5):
            session.add(
                Room(
                    transport_room_id=f"!room-{n}:test",
                    name=f"room {n}",
                    description="",
                    owner_id=admin.id,
                    read_visibility="public",
                    write_visibility="public",
                    created_at=datetime(2026, 11, 1 + n, tzinfo=UTC),
                )
            )
        await session.commit()

    assert await _rooms(session_factory, admin, limit=2) == [
        f"room {n}" for n in range(5)
    ]


async def test_the_room_search_runs_in_the_query_and_takes_its_term_literally(
    session_factory: SessionFactory,
) -> None:
    async with session_factory() as session:
        admin = await add_user(session, name="admin", role="admin")
        for name, description in [
            ("Release Train", ""),
            ("standup", "the RELEASE notes"),
            ("100% done", ""),
            ("1000 done", ""),
        ]:
            session.add(
                Room(
                    transport_room_id=f"!{name}:test",
                    name=name,
                    description=description,
                    owner_id=admin.id,
                    read_visibility="public",
                    write_visibility="public",
                )
            )
        await session.commit()

    assert sorted(await _rooms(session_factory, admin, limit=1, search="release")) == [
        "Release Train",
        "standup",
    ]
    assert await _rooms(session_factory, admin, limit=10, search="0%") == ["100% done"]


# ── Agents ───────────────────────────────────────────────────────────────────


async def test_agents_come_a_page_at_a_time_by_name(
    session_factory: SessionFactory,
) -> None:
    async with session_factory() as session:
        owner = await add_user(session, name="owner")
        for name in ["delta", "alpha", "echo", "charlie", "bravo"]:
            await add_agent(session, name=name, owner_id=owner.id)
        await session.commit()

    store = AgentStore()
    seen: list[str] = []
    cursor: str | None = None
    pages = 0
    while True:
        async with session_factory() as session:
            rows = await store.page(
                session,
                after=decode_cursor(cursor, by_time=False) if cursor else None,
                limit=2,
            )
        page, cursor = next_cursor(
            rows, 2, lambda agent: (agent.name, agent.id), what="agents", cursor=cursor
        )
        seen.extend(agent.name for agent in page)
        pages += 1
        if cursor is None:
            break

    assert seen == ["alpha", "bravo", "charlie", "delta", "echo"]
    assert pages == 3


# ── API keys ─────────────────────────────────────────────────────────────────


async def test_api_keys_come_a_page_at_a_time_and_past_the_maximum_is_refused(
    session_factory: SessionFactory,
) -> None:
    owner = await add_member(session_factory, "keyholder")
    made: list[ApiKey] = [
        await _key(session_factory, owner, token=f"token-{n}") for n in range(3)
    ]
    async with api_keys_client(session_factory, owner) as client:
        first = await client.get("/api-keys", params={"limit": 2})
        second = await client.get(
            "/api-keys",
            params={"limit": 2, "cursor": first.headers[NEXT_CURSOR_HEADER]},
        )
        too_many = await client.get("/api-keys", params={"limit": LIST_PAGE_MAX + 1})
        unknown = await client.get("/api-keys", params={"cursor": "not a cursor"})

    assert first.status_code == 200 and second.status_code == 200
    assert NEXT_CURSOR_HEADER not in second.headers
    assert [key["id"] for key in first.json() + second.json()] == [
        key.id for key in made
    ]
    assert too_many.status_code == 422
    assert unknown.status_code == 400


# ── Chats ────────────────────────────────────────────────────────────────────


async def _chat(chats: _Harness, request_id: str) -> str:
    created = await chats.client.post(
        "/chats",
        json={"agentIds": [], "memberUserIds": [chats.bob.id], "requestId": request_id},
        headers=chats.as_user(chats.alice),
    )
    assert created.status_code == 200, created.text
    return str(created.json()["chat"]["roomId"])


async def _hide(chats: _Harness, room_id: str) -> None:
    hidden = await chats.client.put(
        f"/chats/{room_id}/hidden", headers=chats.as_user(chats.alice)
    )
    assert hidden.status_code == 204, hidden.text


async def test_chats_come_a_page_at_a_time_less_the_hidden_ones(
    chats: _Harness,
) -> None:
    rooms = [await _chat(chats, f"page-{n}") for n in range(4)]
    await _hide(chats, rooms[1])

    seen: list[str] = []
    cursor: str | None = None
    while True:
        response = await chats.client.get(
            "/chats",
            params={"limit": 2, **({"cursor": cursor} if cursor else {})},
            headers=chats.as_user(chats.alice),
        )
        assert response.status_code == 200, response.text
        body = response.json()
        seen.extend(chat["roomId"] for chat in body["chats"])
        cursor = body.get("nextCursor")
        assert cursor == response.headers.get(NEXT_CURSOR_HEADER)
        if cursor is None:
            break

    assert seen == [rooms[0], rooms[2], rooms[3]]


async def test_hidden_chats_cost_no_query_each(
    chats: _Harness, statement_counts: StatementCounts
) -> None:
    measured: dict[int, int] = {}
    rooms: list[str] = []
    for count in range(1, 11):
        room_id = await _chat(chats, f"hidden-{count}")
        rooms.append(room_id)
        await _hide(chats, room_id)
        if count not in (1, 10):
            continue
        with statement_counts.scope(f"list-{count}") as listing:
            response = await chats.client.get(
                "/chats", headers=chats.as_user(chats.alice)
            )
        assert response.status_code == 200
        assert response.json()["chats"] == []
        measured[count] = listing.count

    assert measured[10] == measured[1], measured
