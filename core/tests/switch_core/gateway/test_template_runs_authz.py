"""Tenant-scoped authorization for controlling a template run (`may_control`)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from switch_core.agent_runs import (
    AgentOrigin,
    CrossTenantRoomError,
    RunService,
    kickoff_fingerprint,
)
from switch_core.db.models import TENANT_ZERO_ID, User
from switch_core.gateway.auth import get_current_user, get_tenant_is_admin
from switch_core.gateway.dependencies import (
    get_agent_store,
    get_protocol,
    get_room_store,
    get_session,
)
from switch_core.gateway.template_runs import router as template_runs_router
from switch_core.tenant_context import current_tenant_id, tenant_scope

TENANT_B = "tenant-b"


class _FakeSession:
    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def execute(self, *_: object) -> Any:
        return SimpleNamespace(
            scalar=lambda: True,
            scalar_one=lambda: datetime.now(UTC),
        )

    async def commit(self) -> None:
        return None

    async def get(self, *_: object) -> Any:
        return None


class _FakeRoomStore:
    def __init__(self, rooms: list[Any]) -> None:
        self._by_id = {room.id: room for room in rooms}

    async def get(self, session: Any, room_id: str) -> Any:
        return self._by_id.get(room_id)

    async def visible_room_ids(
        self, session: Any, room_ids: list[str], visible: Any
    ) -> set[str]:
        # As the tenant policy narrows the query: only the bound tenant's rooms.
        return {
            room_id
            for room_id in room_ids
            if room_id in self._by_id
            and self._by_id[room_id].tenant_id == current_tenant_id()
        }

    async def path_to_root(self, session: Any, room_id: str) -> list[Any]:
        path: list[Any] = []
        current: str | None = room_id
        while current is not None and len(path) < 1000:
            room = self._by_id.get(current)
            if room is None:
                break
            path.append(room)
            current = room.parent_room_id
        return path

    async def set_run_control(
        self, session: Any, root_id: str, control: dict[str, object] | None
    ) -> None:
        room = self._by_id.get(root_id)
        if room is not None:
            room.run_control = control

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
    description: str = "",
    kickoff_hash: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=room_id,
        tenant_id=tenant_id,
        name=room_id,
        description=description,
        parent_room_id=None,
        run_id=None,
        created_by=created_by,
        created_by_agent_id=created_by_agent_id,
        template_name=template_name,
        kickoff_hash=kickoff_hash,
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
            is_operator=True,
        )
        assert not await service.may_control(
            session,  # type: ignore[arg-type]
            "run-b",
            user_id="u-admin",
            is_operator=True,
        )
        assert not await service.may_control(
            session,  # type: ignore[arg-type]
            "run-b",
            user_id="u-admin",
            is_operator=False,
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

    # Another tenant's run is not there for them, as an unknown id is not.
    assert response.status_code == 404
    assert state_changes == []


async def test_a_room_of_another_tenant_raises_rather_than_escaping_its_run() -> None:
    """A room an agent names in another tenant, or an agent of another
    tenant, raises: read as "no such room", the new room would be created
    outside its run, past the stopped and repeated-kickoff checks."""
    kickoff = "Start the confidential task."
    own_room = _room(
        "room-a",
        tenant_id=TENANT_ZERO_ID,
        description="Tenant A room",
    )
    victim_room = _room(
        "room-b",
        tenant_id=TENANT_B,
        created_by_agent_id="agent-a",
        description="Confidential Tenant B room",
        kickoff_hash=kickoff_fingerprint(kickoff),
    )
    store = _FakeRoomStore([own_room, victim_room])

    async def no_agent(*_: object) -> None:
        return None

    service = RunService(
        room_store=store,  # type: ignore[arg-type]
        agent_store=SimpleNamespace(get=no_agent),  # type: ignore[arg-type]
        session_factory=_FakeSession,  # type: ignore[arg-type]
    )
    agent = SimpleNamespace(
        id="agent-a",
        name="helper",
        owner_id="u-1",
        tenant_id=TENANT_ZERO_ID,
    )

    with tenant_scope(TENANT_ZERO_ID):
        same_tenant_origin = await service._origin(
            agent,  # type: ignore[arg-type]
            "Alice",
            own_room.id,
            TENANT_ZERO_ID,
        )
        assert same_tenant_origin.parent_room_id == own_room.id
        assert same_tenant_origin.run_id == own_room.id

        with pytest.raises(CrossTenantRoomError):
            await service._origin(
                agent,  # type: ignore[arg-type]
                "Alice",
                victim_room.id,
                TENANT_ZERO_ID,
            )

        with pytest.raises(CrossTenantRoomError):
            async with service.agent_creating(
                agent,  # type: ignore[arg-type]
                owner_name="Alice",
                from_room_id=victim_room.id,
                kickoffs=[(kickoff, [], {})],
            ):
                pytest.fail("A room was about to be created")
        assert victim_room.run_control is None

        with pytest.raises(CrossTenantRoomError):
            await service._trace(
                AgentOrigin(
                    agent_id=agent.id,
                    agent_name=agent.name,
                    owner_id=agent.owner_id,
                    owner_name="Alice",
                    parent_room_id=victim_room.id,
                    run_id=victim_room.id,
                ),
                tenant_id=TENANT_ZERO_ID,
            )

        foreign_agent = SimpleNamespace(**{**vars(agent), "tenant_id": TENANT_B})
        with pytest.raises(CrossTenantRoomError):
            async with service.agent_creating(
                foreign_agent,  # type: ignore[arg-type]
                owner_name="Alice",
                from_room_id=own_room.id,
            ):
                pytest.fail("A room was about to be created")


class _ChildrenOnlyRoomStore(_FakeRoomStore):
    """Store where `run_rooms` returns only descendant rooms (`run_id == root_id`)."""

    async def run_rooms(self, session: Any, root_id: str) -> list[Any]:
        return [room for room in self._by_id.values() if room.run_id == root_id]

    async def recent_run_roots(
        self, session: Any, *, user_id: str | None, limit: int
    ) -> list[str]:
        return [
            room.id
            for room in self._by_id.values()
            if room.run_id is None and (user_id is None or room.created_by == user_id)
        ][:limit]


async def test_may_control_allows_root_room_creator_when_root_fetched_via_get() -> None:
    root = _room(
        "room-123",
        tenant_id=TENANT_ZERO_ID,
        created_by="user-a",
        template_name="test-run",
    )
    child = _room(
        "room-child",
        tenant_id=TENANT_ZERO_ID,
        created_by="user-b",
        template_name=None,
        created_by_agent_id="agent-b",
    )
    child.parent_room_id = root.id
    child.run_id = root.id

    session = _FakeSession()
    for rooms in ([root], [root, child]):
        store = _ChildrenOnlyRoomStore(rooms)
        service = RunService(
            room_store=store,  # type: ignore[arg-type]
            agent_store=SimpleNamespace(),  # type: ignore[arg-type]
            session_factory=_FakeSession,  # type: ignore[arg-type]
        )
        with tenant_scope(TENANT_ZERO_ID):
            assert await service.may_control(
                session,  # type: ignore[arg-type]
                root.id,
                user_id="user-a",
                is_operator=False,
            )
            assert not await service.may_control(
                session,  # type: ignore[arg-type]
                root.id,
                user_id="user-c",
                is_operator=False,
            )


@pytest.mark.parametrize("action", ["stop", "continue"])
async def test_template_run_routes_allow_root_creator_when_run_rooms_omits_root(
    action: str,
) -> None:
    root = _room(
        "room-123",
        tenant_id=TENANT_ZERO_ID,
        created_by="user-a",
        template_name="test-run",
    )
    child = _room(
        "room-child",
        tenant_id=TENANT_ZERO_ID,
        created_by="user-b",
        template_name=None,
        created_by_agent_id="agent-b",
    )
    child.parent_room_id = root.id
    child.run_id = root.id
    store = _ChildrenOnlyRoomStore([root, child])

    async def no_agent(*_: object) -> None:
        return None

    agent_store = SimpleNamespace(get=no_agent)
    service = RunService(
        room_store=store,  # type: ignore[arg-type]
        agent_store=agent_store,  # type: ignore[arg-type]
        session_factory=_FakeSession,  # type: ignore[arg-type]
    )
    protocol = SimpleNamespace(
        run_service=lambda: service,
        connections=SimpleNamespace(live_agent_ids=set),
    )
    active_user = User(
        id="user-a", name="User A", email="user-a@test.local", role="user"
    )

    async def current_user() -> AsyncIterator[User]:
        with tenant_scope(TENANT_ZERO_ID):
            yield active_user

    app = FastAPI()
    app.include_router(template_runs_router)
    app.dependency_overrides[get_session] = _FakeSession
    app.dependency_overrides[get_protocol] = lambda: protocol
    app.dependency_overrides[get_room_store] = lambda: store
    app.dependency_overrides[get_agent_store] = lambda: agent_store
    app.dependency_overrides[get_current_user] = current_user
    app.dependency_overrides[get_tenant_is_admin] = lambda: False

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        list_resp = await client.get("/template-runs")
        assert list_resp.status_code == 200
        assert list_resp.json()[0]["can_control"] is True

        ok_resp = await client.post(f"/template-runs/{root.id}/{action}")
        assert ok_resp.status_code == 200
        assert ok_resp.json()["root_room_id"] == root.id

        active_user = User(
            id="user-c", name="User C", email="user-c@test.local", role="user"
        )
        denied_resp = await client.post(f"/template-runs/{root.id}/{action}")
        assert denied_resp.status_code == 403
