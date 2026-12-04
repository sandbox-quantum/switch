"""Tenant-scoped authorization for controlling a template run (`may_control`)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from switch_core.agent_runs import RunService
from switch_core.db.models import TENANT_ZERO_ID, User
from switch_core.gateway.auth import get_current_user, get_tenant_is_admin
from switch_core.gateway.dependencies import (
    get_agent_store,
    get_protocol,
    get_room_store,
    get_session,
)
from switch_core.gateway.template_runs import router as template_runs_router
from switch_core.tenant_context import tenant_scope

TENANT_B = "tenant-b"


class _FakeSession:
    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def commit(self) -> None:
        return None


class _FakeRoomStore:
    def __init__(self, rooms: list[Any]) -> None:
        self._by_id = {room.id: room for room in rooms}

    async def get(self, session: Any, room_id: str) -> Any:
        return self._by_id.get(room_id)

    async def run_rooms(self, session: Any, root_id: str) -> list[Any]:
        return [
            room
            for room in self._by_id.values()
            if room.id == root_id or room.run_id == root_id
        ]


def _room(
    room_id: str,
    *,
    tenant_id: str,
    created_by: str | None = "u-1",
    template_name: str | None = "starter",
    created_by_agent_id: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=room_id,
        tenant_id=tenant_id,
        name=room_id,
        parent_room_id=None,
        run_id=None,
        created_by=created_by,
        created_by_agent_id=created_by_agent_id,
        template_name=template_name,
        created_at=datetime.now(UTC),
        archived_at=None,
        run_control=None,
        transport_room_id=f"!{room_id}:test",
    )


async def test_may_control_refuses_cross_tenant_admin_and_creator() -> None:
    own_room = _room("run-a", tenant_id=TENANT_ZERO_ID, created_by="u-other")
    other_tenant_room = _room("run-b", tenant_id=TENANT_B, created_by="u-admin")
    store = _FakeRoomStore([own_room, other_tenant_room])
    service = RunService(
        room_store=store,  # type: ignore[arg-type]
        agent_store=SimpleNamespace(),  # type: ignore[arg-type]
        session_factory=_FakeSession,  # type: ignore[arg-type]
    )
    session = _FakeSession()

    with tenant_scope(TENANT_ZERO_ID):
        assert await service.may_control(
            session,  # type: ignore[arg-type]
            "run-a",
            user_id="u-admin",
            is_admin=True,
        )
        assert not await service.may_control(
            session,  # type: ignore[arg-type]
            "run-b",
            user_id="u-admin",
            is_admin=True,
        )
        assert not await service.may_control(
            session,  # type: ignore[arg-type]
            "run-b",
            user_id="u-admin",
            is_admin=False,
        )


@pytest.mark.parametrize("action", ["stop", "continue"])
async def test_template_run_control_routes_refuse_cross_tenant_admin(
    action: str,
) -> None:
    other_tenant_room = _room("run-b", tenant_id=TENANT_B, created_by="u-other")
    store = _FakeRoomStore([other_tenant_room])
    state_changes: list[tuple[str, str]] = []
    service = RunService(
        room_store=store,  # type: ignore[arg-type]
        agent_store=SimpleNamespace(),  # type: ignore[arg-type]
        session_factory=_FakeSession,  # type: ignore[arg-type]
    )

    async def record_set_state(root_id: str, state: str, **_: Any) -> None:
        state_changes.append((root_id, state))

    service.set_state = record_set_state  # type: ignore[method-assign]
    protocol = SimpleNamespace(
        run_service=lambda: service,
        connections=SimpleNamespace(live_agent_ids=set),
    )
    user = User(id="u-admin", name="Admin", email="admin@test.local", role="user")

    async def current_user() -> AsyncIterator[User]:
        with tenant_scope(TENANT_ZERO_ID):
            yield user

    app = FastAPI()
    app.include_router(template_runs_router)
    app.dependency_overrides[get_session] = _FakeSession
    app.dependency_overrides[get_protocol] = lambda: protocol
    app.dependency_overrides[get_room_store] = lambda: store
    app.dependency_overrides[get_agent_store] = lambda: SimpleNamespace()
    app.dependency_overrides[get_current_user] = current_user
    app.dependency_overrides[get_tenant_is_admin] = lambda: True

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(f"/template-runs/run-b/{action}")

    assert response.status_code == 403
    assert state_changes == []
