"""A room's `agent_activity` setting: stamped with the room from a template,
changed through `RoomService.update_room` and the gateway's room PATCH by its
owner or a room admin, and refused for anything but "all" or "status".

Real Postgres; the running bridge is faked.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import RoomAdmin, User
from switch_core.db.session_scope import tenant_session
from switch_core.gateway import dependencies as gw_deps
from switch_core.room_service import RoomCreateConfig, RoomService
from switch_core.rooms_yaml import RoomSpec
from switch_core.tenant_context import tenant_scope
from tests.conftest import RLSHarness
from tests.switch_core.gateway.test_room_admin_routes import _app, _join, _room
from tests.switch_core.gateway.test_room_auto_route import _as, _user
from tests.switch_core.test_room_service_foreign_bridge import _make_tenant, _service


async def test_a_room_is_made_with_its_setting_and_changed_keeping_the_rest(
    rls_harness: RLSHarness,
) -> None:
    tenant = await _make_tenant(rls_harness.owner)
    svc: RoomService = _service(rls_harness.restricted, {})
    svc.room_changed = lambda *a: None  # type: ignore[method-assign]
    with tenant_scope(tenant):
        created = await svc.create_room(
            RoomCreateConfig(
                name="buyer",
                description="d",
                internal_only=True,
                agent_activity="status",
            )
        )
        async with tenant_session(rls_harness.restricted, tenant) as session:
            room = await svc._room_store.get(session, created.room.id)
        assert room is not None
        assert room.metadata_["agent_activity"] == "status"
        kind = room.metadata_["created_by_kind"]

        await svc.update_room(created.room.id, agent_activity="all")
        async with tenant_session(rls_harness.restricted, tenant) as session:
            room = await svc._room_store.get(session, created.room.id)
        assert room is not None
        assert room.metadata_["agent_activity"] == "all"
        assert room.metadata_["created_by_kind"] == kind

        with pytest.raises(ValueError, match="agent_activity must be"):
            await svc.update_room(created.room.id, agent_activity="nothing")


async def test_a_room_made_without_it_shows_everything(
    rls_harness: RLSHarness,
) -> None:
    tenant = await _make_tenant(rls_harness.owner)
    svc: RoomService = _service(rls_harness.restricted, {})
    with tenant_scope(tenant):
        created = await svc.create_room(
            RoomCreateConfig(name="plain", description="d", internal_only=True)
        )
        async with tenant_session(rls_harness.restricted, tenant) as session:
            room = await svc._room_store.get(session, created.room.id)
    assert room is not None
    assert "agent_activity" not in (room.metadata_ or {})


def test_a_template_room_takes_all_or_status_and_nothing_else() -> None:
    base = {"name": "buyer", "description": "Where the buyer asks"}
    assert RoomSpec.model_validate(base).agent_activity is None
    assert (
        RoomSpec.model_validate({**base, "agent_activity": "status"}).agent_activity
        == "status"
    )
    with pytest.raises(ValueError):
        RoomSpec.model_validate({**base, "agent_activity": "hidden"})


async def _patch(
    session_factory: async_sessionmaker[AsyncSession],
    user: User,
    room_id: str,
    body: dict,
) -> tuple[int, dict]:
    app = _app(session_factory)
    svc = _service(session_factory, {})
    svc.room_changed = lambda *a: None  # type: ignore[method-assign]
    app.dependency_overrides[gw_deps.get_room_service] = lambda: svc
    async with _as(app, user) as client:
        response = await client.patch(f"/rooms/{room_id}", json=body)
    return response.status_code, response.json()


async def test_the_owner_and_a_room_admin_set_it_and_nobody_else(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    olivia = await _user(session_factory, f"olivia-{uuid.uuid4().hex[:4]}", "member")
    max_ = await _user(session_factory, f"max-{uuid.uuid4().hex[:4]}", "member")
    room_id = await _room(session_factory, olivia)
    await _join(session_factory, room_id, max_)

    status, body = await _patch(
        session_factory, olivia, room_id, {"agent_activity": "status"}
    )
    assert status == 200, body
    assert body["agent_activity"] == "status"

    status, body = await _patch(
        session_factory, max_, room_id, {"agent_activity": "all"}
    )
    assert status == 403, body

    async with session_factory() as session:
        session.add(RoomAdmin(room_id=room_id, user_id=max_.id))
        await session.commit()
    status, body = await _patch(
        session_factory, max_, room_id, {"agent_activity": "all"}
    )
    assert status == 200, body
    assert body["agent_activity"] == "all"

    status, body = await _patch(
        session_factory, olivia, room_id, {"agent_activity": "secret"}
    )
    assert status == 422, body
