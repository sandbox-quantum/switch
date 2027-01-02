"""The lapse sweep: a change an agent asked for that nobody answered in time is
announced as expired, once, in its notice's thread (under the notice, for one
at the room's root), from requests kept in Postgres."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent import agent_change_requests
from switch_core.bridges.agent.agent_change_requests import (
    announce_lapses,
    expired_text,
    lapse_loop,
)
from switch_core.clients.actor import SystemActor
from switch_core.clients.admin_messages import AGENT_CHANGE_SETTLED_KEY
from switch_core.clients.agent_admin import AgentRequests, ChangeRequest
from switch_core.db.models import TENANT_ZERO_ID, PendingAgentRequest, Room
from switch_core.db.stores.room_store import RoomStore


def _request(nonce: str = "n-1", thread_root_id: str | None = None) -> ChangeRequest:
    return ChangeRequest(
        requested_by_id="agent-planner",
        requested_by="planner",
        requested_by_label="planner",
        owner_id="user-raul",
        owner_name="Raul",
        agent_name="builder",
        agent_id="agent-builder",
        asks_to="change **builder**",
        fields=("auto_approve",),
        summary=("bypass mode on",),
        before={},
        nonce=nonce,
        thread_root_id=thread_root_id,
    )


class _Admin:
    """The tenant's admin actor: what it posts, or a failure to post."""

    def __init__(self, *, refuse: bool = False) -> None:
        self.posts: list[dict[str, Any]] = []
        self.refuse = refuse

    async def send_admin(self, room_id: str, body: str, **kw: Any) -> str | None:
        if self.refuse:
            raise RuntimeError("the transport is down")
        self.posts.append({"room": room_id, "body": body, **kw})
        return f"$expired-{len(self.posts)}"


def _protocol(
    session_factory: async_sessionmaker[AsyncSession], admin: _Admin | None
) -> SimpleNamespace:
    actor: Any = None
    if admin is not None:
        actor = object.__new__(SystemActor)
        actor.send_admin = admin.send_admin
    return SimpleNamespace(
        session_factory=session_factory,
        room_store=RoomStore(),
        agent_requests=AgentRequests(session_factory=session_factory),
        client_lifecycle=SimpleNamespace(
            get_by_type=lambda client_type, tenant_id: (
                [actor]
                if actor is not None
                and client_type == "admin"
                and tenant_id == TENANT_ZERO_ID
                else []
            )
        ),
    )


async def _room(session_factory: async_sessionmaker[AsyncSession]) -> str:
    async with session_factory() as session:
        room = Room(transport_room_id="!desk:test", name="desk", description="desk")
        session.add(room)
        await session.commit()
        return room.id


async def _held_and_lapsed(
    session_factory: async_sessionmaker[AsyncSession],
    room_id: str,
    thread_root_id: str | None = None,
) -> ChangeRequest:
    """A change held, with its notice posted (in the thread `thread_root_id`,
    or at the root), by a process other than the sweep's, and past its
    expiry."""
    elsewhere = AgentRequests(session_factory=session_factory)
    request = _request(thread_root_id=thread_root_id)
    await elsewhere.hold_change_async(room_id, request)
    await elsewhere.note_notice_async(room_id, "builder", "n-1", "$notice")
    async with session_factory() as session:
        await session.execute(
            update(PendingAgentRequest).values(
                expires_at=func.now() - timedelta(seconds=1)
            )
        )
        await session.commit()
    return replace(request, notice_event_id="$notice")


async def _lapsed_at(session_factory: async_sessionmaker[AsyncSession]) -> Any:
    async with session_factory() as session:
        return await session.scalar(select(PendingAgentRequest.lapsed_at))


async def test_an_expired_request_is_announced_once_under_its_notice(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _room(session_factory)
    request = await _held_and_lapsed(session_factory, room_id)
    admin = _Admin()
    protocol = _protocol(session_factory, admin)

    await announce_lapses(protocol)  # type: ignore[arg-type]
    await announce_lapses(protocol)  # type: ignore[arg-type]

    assert admin.posts == [
        {
            "room": "!desk:test",
            "body": "⌛ The change planner asked for to `builder` expired. Nothing "
            "changed. Raul can reopen it for 10 minutes with "
            "`!agent-change builder again`.",
            "message_type": "agent_lifecycle",
            "thread_root_id": "$notice",
            "extra_content": {
                AGENT_CHANGE_SETTLED_KEY: {
                    "notice_event_id": "$notice",
                    "agent": "builder",
                    "nonce": "n-1",
                    "state": "expired",
                    "text": expired_text(request),
                    "brief": "⌛ Expired. Nothing changed.",
                }
            },
        }
    ]
    lapsed = await protocol.agent_requests.lapsed_change_async(room_id, "builder")
    assert lapsed is not None and lapsed.nonce == "n-1"


async def test_an_expired_request_in_a_thread_is_announced_in_that_thread(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Under the thread's root, beside the notice, not under the notice,
    which is itself a reply there."""
    room_id = await _room(session_factory)
    await _held_and_lapsed(session_factory, room_id, thread_root_id="$asked")
    admin = _Admin()

    await announce_lapses(_protocol(session_factory, admin))  # type: ignore[arg-type]

    [post] = admin.posts
    assert post["thread_root_id"] == "$asked"
    assert post["extra_content"][AGENT_CHANGE_SETTLED_KEY]["notice_event_id"] == (
        "$notice"
    )


async def test_a_fresh_loop_announces_what_was_held_before_it_started(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As after a restart: the requests are in Postgres, not in the process."""
    room_id = await _room(session_factory)
    await _held_and_lapsed(session_factory, room_id)
    admin = _Admin()
    monkeypatch.setattr(agent_change_requests, "LAPSE_EVERY_SECONDS", 0.01)

    loop = asyncio.create_task(lapse_loop(_protocol(session_factory, admin)))  # type: ignore[arg-type]
    try:
        async with asyncio.timeout(10):
            while not admin.posts:
                await asyncio.sleep(0.01)
    finally:
        loop.cancel()

    [post] = admin.posts
    assert post["thread_root_id"] == "$notice"


async def test_a_failed_announcement_is_handed_back_for_the_next_pass(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _room(session_factory)
    await _held_and_lapsed(session_factory, room_id)

    await announce_lapses(_protocol(session_factory, _Admin(refuse=True)))  # type: ignore[arg-type]

    assert await _lapsed_at(session_factory) is None
    admin = _Admin()
    await announce_lapses(_protocol(session_factory, admin))  # type: ignore[arg-type]
    assert len(admin.posts) == 1
    assert await _lapsed_at(session_factory) is not None


async def test_an_archived_room_is_not_announced_in_nor_retried(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _room(session_factory)
    await _held_and_lapsed(session_factory, room_id)
    async with session_factory() as session:
        await session.execute(
            update(Room).where(Room.id == room_id).values(archived_at=datetime.now(UTC))
        )
        await session.commit()
    admin = _Admin()
    protocol = _protocol(session_factory, admin)

    await announce_lapses(protocol)  # type: ignore[arg-type]
    await announce_lapses(protocol)  # type: ignore[arg-type]

    assert admin.posts == []
    assert await _lapsed_at(session_factory) is not None


async def test_a_process_without_the_tenants_admin_leaves_it_unclaimed(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _room(session_factory)
    await _held_and_lapsed(session_factory, room_id)

    await announce_lapses(_protocol(session_factory, None))  # type: ignore[arg-type]

    assert await _lapsed_at(session_factory) is None


async def test_an_old_shape_request_is_claimed_without_a_post_or_a_crash(
    session_factory: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One held by the release before this, expiring after it deployed."""
    room_id = await _room(session_factory)
    payload = _request().to_payload()
    for field in ("requested_by_label", "owner_name", "asks_to", "before"):
        del payload[field]
    async with session_factory() as session:
        session.add(
            PendingAgentRequest(
                tenant_id=TENANT_ZERO_ID,
                room_id=room_id,
                kind="change",
                target_key="builder",
                payload=payload,
                expires_at=datetime.now(UTC) - timedelta(seconds=1),
            )
        )
        await session.commit()
    admin = _Admin()
    protocol = _protocol(session_factory, admin)

    with caplog.at_level(logging.WARNING):
        await announce_lapses(protocol)  # type: ignore[arg-type]
        await announce_lapses(protocol)  # type: ignore[arg-type]

    assert admin.posts == []
    assert await _lapsed_at(session_factory) is not None
    assert caplog.text.count("from before this release expired") == 1
