"""Who may take an account out of every room or freeze a room: a workspace
admin or the server's operator (`require_tenant_admin`), and never anyone
else, room admins and room owners included. The answer names only the rooms
the caller may see. What the routes then do is `test_room_moderation.py`'s."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import TENANT_ZERO_ID, Room, User
from switch_core.gateway.auth import get_current_user, get_tenant_is_admin
from switch_core.gateway.dependencies import get_session
from switch_core.gateway.moderation import get_account_removal
from switch_core.gateway.moderation import router as moderation_router
from switch_core.gateway.rooms import get_room_freeze
from switch_core.gateway.rooms import router as rooms_router
from switch_core.room_moderation import (
    ModerationTargetNotFound,
    RemovedFromRooms,
    RoomRef,
)
from switch_core.tenant_context import tenant_scope


class _Removal:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def remove_agent(
        self, tenant_id: str, agent_id: str, **kw: Any
    ) -> RemovedFromRooms:
        if agent_id == "missing":
            raise ModerationTargetNotFound("No agent missing in this workspace.")
        self.calls.append(("agent", tenant_id, {"agent_id": agent_id, **kw}))
        return RemovedFromRooms(
            target_type="agent",
            target_id=agent_id,
            rooms=[RoomRef("r1", "one"), RoomRef("r2", "theirs")],
        )

    async def remove_person(
        self, tenant_id: str, user_id: str, **kw: Any
    ) -> RemovedFromRooms:
        self.calls.append(("user", tenant_id, {"user_id": user_id, **kw}))
        return RemovedFromRooms(target_type="user", target_id=user_id)


class _Freeze:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def freeze(self, *args: Any, **kw: Any) -> None:
        self.calls.append("freeze")

    async def unfreeze(self, *args: Any, **kw: Any) -> None:
        self.calls.append("unfreeze")


def _app(
    *, is_admin: bool, session_factory: async_sessionmaker[AsyncSession]
) -> tuple[FastAPI, _Removal, _Freeze]:
    app = FastAPI()
    app.include_router(rooms_router, prefix="/rooms")
    app.include_router(moderation_router)
    user = User(id="u-1", name="secops", email="secops@test.local", role="user")

    async def current_user() -> AsyncIterator[User]:
        with tenant_scope(TENANT_ZERO_ID):
            yield user

    removal = _Removal()
    freeze = _Freeze()
    app.dependency_overrides[get_current_user] = current_user
    app.dependency_overrides[get_tenant_is_admin] = lambda: is_admin
    app.dependency_overrides[get_account_removal] = lambda: removal
    app.dependency_overrides[get_room_freeze] = lambda: freeze

    async def session() -> AsyncIterator[AsyncSession]:
        with tenant_scope(TENANT_ZERO_ID):
            async with session_factory() as opened:
                yield opened

    app.dependency_overrides[get_session] = session
    return app, removal, freeze


async def _rooms(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """r1, open to the workspace, and r2, someone's private room."""
    async with session_factory() as session:
        for room_id, name, visibility in (
            ("r1", "one", "public"),
            ("r2", "theirs", "private"),
        ):
            session.add(
                Room(
                    id=room_id,
                    transport_room_id=f"!{room_id}:test",
                    name=name,
                    description="",
                    owner_id=None,
                    read_visibility=visibility,
                    write_visibility="private",
                )
            )
        await session.commit()


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/moderation/agents/a-1/remove-from-all-rooms", {}),
        ("/moderation/people/p-1/remove-from-all-rooms", {"include_agents": True}),
        ("/rooms/r-1/freeze", {"reason": "INC-1"}),
        ("/rooms/r-1/unfreeze", None),
    ],
)
async def test_only_a_workspace_admin_may(
    path: str, body: Any, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    app, removal, freeze = _app(is_admin=False, session_factory=session_factory)
    async with _client(app) as client:
        response = await client.post(path, json=body)

    assert response.status_code == 403
    assert removal.calls == [] and freeze.calls == []


async def test_an_admin_removes_an_agent_from_every_room(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _rooms(session_factory)
    app, removal, _ = _app(is_admin=True, session_factory=session_factory)
    async with _client(app) as client:
        response = await client.post(
            "/moderation/agents/a-1/remove-from-all-rooms", json={"request": "INC-2"}
        )

    assert response.status_code == 200
    assert response.json() == {
        "target_type": "agent",
        "target_id": "a-1",
        # The private room is not named to an admin who may not see it.
        "rooms": [{"id": "r1", "name": "one"}, {"id": "r2", "name": None}],
        "agents": {},
    }
    [(kind, tenant_id, call)] = removal.calls
    assert (kind, tenant_id) == ("agent", TENANT_ZERO_ID)
    assert call["actor_user_id"] == "u-1"
    assert call["request"] == "INC-2"


async def test_a_person_removal_says_whether_their_agents_go_too(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    app, removal, _ = _app(is_admin=True, session_factory=session_factory)
    async with _client(app) as client:
        refused = await client.post(
            "/moderation/people/p-1/remove-from-all-rooms", json={}
        )
        done = await client.post(
            "/moderation/people/p-1/remove-from-all-rooms",
            json={"include_agents": False},
        )

    assert refused.status_code == 422
    assert done.status_code == 200
    [(_, _, call)] = removal.calls
    assert call["include_agents"] is False


async def test_an_account_not_in_the_workspace_is_404(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    app, _, _ = _app(is_admin=True, session_factory=session_factory)
    async with _client(app) as client:
        response = await client.post(
            "/moderation/agents/missing/remove-from-all-rooms", json={}
        )

    assert response.status_code == 404
