"""Installing a messaging app is workspace administration.

An install lands a bridge in one tenant and nowhere else, so the person who
may do it is that workspace's admin — not only the deployment
operator. On a server where people sign themselves up, the operator bit is
held by nobody who runs a workspace, so gating these routes on it would leave
the Slack button unreachable to exactly the people it is for.

A claim-based platform (Telegram) is the one refinement: its connection is an
admin's, but each chat on it is a room, which members connect and disconnect.
So the routes read the tenant-admin bit and decide per platform, and a member
listing installs sees those chats and no OAuth workspace.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Tenant, TenantMember, User
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway.auth import create_jwt, get_tenant_is_admin, require_admin
from switch_core.gateway.messaging_installs import router
from switch_core.keys import Keyring

_SECRET = "unit-test-jwt-key-unit-test-jwt-key-unit-test"  # gitleaks:allow
_KEYRING = Keyring.parse("test:" + _SECRET, legacy_secret=None)
_TENANT = "messaging-installs-authz"


def _dependency_calls(dependant: object) -> list[object]:
    """All dependency callables reachable from a route, recursively."""
    calls = [dependant.call]  # type: ignore[attr-defined]
    for sub in dependant.dependencies:  # type: ignore[attr-defined]
        calls.extend(_dependency_calls(sub))
    return calls


def test_every_route_asks_the_tenant_and_not_the_operator() -> None:
    routes = [route for route in router.routes if hasattr(route, "dependant")]
    assert routes
    for route in routes:
        calls = _dependency_calls(route.dependant)  # type: ignore[attr-defined]
        assert get_tenant_is_admin in calls, route.path  # type: ignore[attr-defined]
        assert require_admin not in calls, route.path  # type: ignore[attr-defined]


def _app(session_factory: async_sessionmaker[AsyncSession]) -> FastAPI:
    async def _session_dep():
        async with session_factory() as session:
            yield session

    app = FastAPI()
    app.include_router(router, prefix="/messaging-apps")
    app.dependency_overrides[gw_deps.get_session] = _session_dep
    app.dependency_overrides[gw_deps.get_session_factory] = lambda: session_factory
    app.dependency_overrides[gw_deps.get_user_store] = lambda: UserStore()
    app.dependency_overrides[gw_deps.get_install_service] = lambda: None
    app.dependency_overrides[gw_deps.get_room_store] = lambda: RoomStore()
    app.dependency_overrides[gw_deps.get_config] = lambda: SimpleNamespace(
        keyring=_KEYRING, gateway_tenant_choice_enabled=False
    )
    return app


async def _member(
    session_factory: async_sessionmaker[AsyncSession], *, name: str, role: str
) -> str:
    async with session_factory() as session:
        if await session.get(Tenant, _TENANT) is None:
            session.add(Tenant(id=_TENANT, slug=_TENANT, name=_TENANT))
            await session.flush()
        user = User(name=name, email=f"{name}@example.invalid", role="user")
        session.add(user)
        await session.flush()
        session.add(TenantMember(tenant_id=_TENANT, user_id=user.id, role=role))
        await session.commit()
        return user.id


async def _list_installs(
    session_factory: async_sessionmaker[AsyncSession], user_id: str, name: str
) -> httpx.Response:
    token = create_jwt(
        user_id,
        f"{name}@example.invalid",
        "user",
        _KEYRING,
        _TENANT,
        session_version=0,
        auth_time=datetime.now(UTC),
        session_id=secrets.token_urlsafe(16),
        identity_session=None,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app(session_factory)),
        base_url="http://test",
        cookies={"switch_auth": token},
    ) as client:
        return await client.get("/messaging-apps/installs")


class TestWhoMayManageInstalls:
    async def test_a_workspace_admin_who_is_not_an_operator_may(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _member(session_factory, name="ws-admin", role="admin")
        response = await _list_installs(session_factory, user_id, "ws-admin")
        assert response.status_code == 200, response.text
        assert response.json() == {"installs": []}

    async def test_a_workspace_admin_may(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _member(session_factory, name="wsadmin", role="admin")
        response = await _list_installs(session_factory, user_id, "wsadmin")
        assert response.status_code == 200, response.text

    async def test_a_plain_member_sees_the_list_without_any_workspace(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A member may list, for the chats they may disconnect; which installs
        they see is pinned in `test_messaging_install_routes.py`."""
        user_id = await _member(session_factory, name="plain", role="member")
        response = await _list_installs(session_factory, user_id, "plain")
        assert response.status_code == 200, response.text
        assert response.json() == {"installs": []}
