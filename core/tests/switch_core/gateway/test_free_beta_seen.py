"""Whether the person has seen the Free Beta dialog, kept on the person, end
to end.

Real HTTP against real Postgres, read back through a session that shares
nothing with the request's: a write that was never committed cannot pass.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import User
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway.auth import create_jwt, describe_session_state
from switch_core.gateway.free_beta import router as free_beta_router
from switch_core.keys import Keyring
from tests.switch_core.gateway.test_organization_routes import _deployment_config

_SECRET = "unit-test-jwt-key-unit-test-jwt-key-unit-test"  # gitleaks:allow
_KEYRING = Keyring.parse("test:" + _SECRET, legacy_secret=None)
_USER_STORE = UserStore()


def _app(session_factory: async_sessionmaker[AsyncSession]) -> FastAPI:
    async def _session_dep():
        async with session_factory() as session:
            yield session

    app = FastAPI()
    app.include_router(free_beta_router)
    app.dependency_overrides[gw_deps.get_system_session] = _session_dep
    app.dependency_overrides[gw_deps.get_session_factory] = lambda: session_factory
    app.dependency_overrides[gw_deps.get_user_store] = lambda: _USER_STORE
    app.dependency_overrides[gw_deps.get_config] = lambda: SimpleNamespace(
        keyring=_KEYRING, gateway_tenant_choice_enabled=False
    )
    return app


async def _seed_user(session_factory: async_sessionmaker[AsyncSession]) -> str:
    async with session_factory() as session:
        user = User(
            name="Ada", email=f"{secrets.token_hex(4)}@example.invalid", role="user"
        )
        await _USER_STORE.create(session, user)
        await session.commit()
        return user.id


async def _stored(
    session_factory: async_sessionmaker[AsyncSession], user_id: str
) -> User:
    async with session_factory() as session:
        user = await _USER_STORE.get(session, user_id)
        assert user is not None
        return user


def _client(app: FastAPI, user_id: str | None) -> httpx.AsyncClient:
    cookies = {}
    if user_id is not None:
        cookies["switch_auth"] = create_jwt(
            user_id,
            "ada@example.invalid",
            "user",
            _KEYRING,
            None,
            session_version=0,
            auth_time=datetime.now(UTC),
            session_id=secrets.token_urlsafe(16),
            identity_session=None,
        )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", cookies=cookies
    )


class TestRecordingIt:
    async def test_records_when_the_person_saw_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _seed_user(session_factory)
        before = datetime.now(UTC)
        async with _client(_app(session_factory), user_id) as client:
            response = await client.put("/auth/me/free-beta-seen")

        assert response.status_code == 200, response.text
        assert response.json() == {"free_beta_seen": True}
        seen_at = (await _stored(session_factory, user_id)).free_beta_seen_at
        assert seen_at is not None and seen_at >= before

    async def test_keeps_the_first_time_when_asked_again(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _seed_user(session_factory)
        app = _app(session_factory)
        async with _client(app, user_id) as client:
            await client.put("/auth/me/free-beta-seen")
        first = (await _stored(session_factory, user_id)).free_beta_seen_at

        async with _client(app, user_id) as client:
            again = await client.put("/auth/me/free-beta-seen")

        assert again.status_code == 200, again.text
        assert again.json() == {"free_beta_seen": True}
        assert first is not None
        assert (await _stored(session_factory, user_id)).free_beta_seen_at == first

    async def test_refuses_someone_not_signed_in(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with _client(_app(session_factory), None) as client:
            response = await client.put("/auth/me/free-beta-seen")

        assert response.status_code == 401, response.text


class TestTheSessionSaysSo:
    def _state(self, user: User) -> bool:
        return describe_session_state(
            _deployment_config("switch_cloud", None),
            user,
            None,
            [],
            True,
            False,
            False,
            linked_organization=False,
            directory_organizations="not_asked",
        ).free_beta_seen

    def test_not_before_it_is_recorded(self) -> None:
        user = User(
            id="ada",
            name="Ada",
            email="ada@example.invalid",
            role="user",
            workspaces_created=0,
            organizations_created=0,
        )

        assert self._state(user) is False

    def test_once_it_is_recorded(self) -> None:
        user = User(
            id="ada",
            name="Ada",
            email="ada@example.invalid",
            role="user",
            workspaces_created=0,
            organizations_created=0,
            free_beta_seen_at=datetime.now(UTC),
        )

        assert self._state(user) is True
