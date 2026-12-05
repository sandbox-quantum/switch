"""The dashboard's Contact support dialog (`gateway/support.py`), end to end.

Real HTTP against real Postgres, with the relay faked: what is e-mailed, to
whom and replying to whom, and the per-person and per-workspace limits,
counted in `support_requests`. Time passing is the stored timestamps moving
back, so nothing here sleeps.
"""

from __future__ import annotations

import asyncio
import secrets
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import SupportRequest, Tenant, User
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway.auth import create_jwt
from switch_core.gateway.invite_mail import (
    InviteEmailFailed,
    SupportRequestEmail,
    build_support_request_message,
)
from switch_core.gateway.support import router as support_router
from switch_core.keys import Keyring

_SECRET = "unit-test-jwt-key-unit-test-jwt-key-unit-test"  # gitleaks:allow
_KEYRING = Keyring.parse("test:" + _SECRET, legacy_secret=None)
_USER_STORE = UserStore()
SUPPORT = "support@switchagents.test"
REQUEST = {
    "subject": "Agent stops replying",
    "message": "It went quiet after lunch.",
    "page": "/rooms/abc",
}


class FakeMailer:
    def __init__(self) -> None:
        self.sent: list[SupportRequestEmail] = []
        self.fail: Exception | None = None

    async def send_support_request(self, email: SupportRequestEmail) -> None:
        if self.fail is not None:
            raise self.fail
        self.sent.append(email)


def _config(per_hour: int = 5, per_day: int = 50) -> SimpleNamespace:
    return SimpleNamespace(
        keyring=_KEYRING,
        gateway_tenant_choice_enabled=False,
        hosted_agents_enabled=False,
        gateway_support_email=SUPPORT,
        gateway_support_requests_per_hour=per_hour,
        gateway_support_requests_per_day=per_day,
        dashboard_base_url="https://dashboard.example.test",
    )


def _app(
    session_factory: async_sessionmaker[AsyncSession],
    mailer: FakeMailer | None,
    config: SimpleNamespace,
) -> FastAPI:
    async def _session_dep():
        async with session_factory() as session:
            yield session

    app = FastAPI()
    app.include_router(support_router)
    app.dependency_overrides[gw_deps.get_session] = _session_dep
    app.dependency_overrides[gw_deps.get_system_session] = _session_dep
    app.dependency_overrides[gw_deps.get_session_factory] = lambda: session_factory
    app.dependency_overrides[gw_deps.get_user_store] = lambda: _USER_STORE
    app.dependency_overrides[gw_deps.get_config] = lambda: config
    app.dependency_overrides[gw_deps.get_support_mailer] = lambda: mailer
    app.state.hosted_controller_settings = None
    return app


async def _seed_user(
    session_factory: async_sessionmaker[AsyncSession],
    name: str = "Ada",
    *,
    tenant_id: str | None = None,
) -> str:
    if tenant_id is not None:
        async with tenant_session(session_factory, tenant_id) as session:
            if await session.get(Tenant, tenant_id) is None:
                session.add(Tenant(id=tenant_id, slug=tenant_id, name=tenant_id))
                await session.flush()
            user = User(
                name=name, email=f"{secrets.token_hex(4)}@example.invalid", role="user"
            )
            await _USER_STORE.create(session, user)
            await session.commit()
            return user.id
    async with session_factory() as session:
        user = User(
            name=name, email=f"{secrets.token_hex(4)}@example.invalid", role="user"
        )
        await _USER_STORE.create(session, user)
        await session.commit()
        return user.id


def _client(app: FastAPI, user_id: str) -> httpx.AsyncClient:
    token = create_jwt(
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
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        cookies={"switch_auth": token},
    )


async def _rows(session_factory: async_sessionmaker[AsyncSession]) -> int:
    async with session_factory() as session:
        return (
            await session.scalar(select(func.count()).select_from(SupportRequest)) or 0
        )


async def _age_rows(
    session_factory: async_sessionmaker[AsyncSession], by: timedelta
) -> None:
    async with session_factory() as session:
        await session.execute(
            update(SupportRequest).values(created_at=SupportRequest.created_at - by)
        )
        await session.commit()


class TestSending:
    async def test_emails_support_replying_to_the_person(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _seed_user(session_factory)
        mailer = FakeMailer()
        async with _client(_app(session_factory, mailer, _config()), user_id) as client:
            response = await client.post("/support/requests", json=REQUEST)
        assert response.status_code == 200, response.text
        assert response.json() == {"sent_to": SUPPORT}
        [email] = mailer.sent
        assert email.to == SUPPORT
        assert email.subject == REQUEST["subject"]
        assert email.message == REQUEST["message"]
        assert email.page == REQUEST["page"]
        assert email.sender_name == "Ada"
        assert email.sender_email.endswith("@example.invalid")
        assert email.server == "https://dashboard.example.test"
        assert email.workspace_id
        assert await _rows(session_factory) == 1

    async def test_refuses_an_empty_subject_or_message(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _seed_user(session_factory)
        mailer = FakeMailer()
        async with _client(_app(session_factory, mailer, _config()), user_id) as client:
            blank_subject = await client.post(
                "/support/requests", json={**REQUEST, "subject": "   "}
            )
            no_message = await client.post(
                "/support/requests", json={**REQUEST, "message": ""}
            )
        assert blank_subject.status_code == 422
        assert no_message.status_code == 422
        assert mailer.sent == []
        assert await _rows(session_factory) == 0

    async def test_names_the_address_when_the_server_cannot_send(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _seed_user(session_factory)
        async with _client(_app(session_factory, None, _config()), user_id) as client:
            response = await client.post("/support/requests", json=REQUEST)
        assert response.status_code == 503
        assert SUPPORT in response.json()["detail"]
        assert await _rows(session_factory) == 0

    async def test_a_message_the_relay_refused_does_not_count(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _seed_user(session_factory)
        mailer = FakeMailer()
        mailer.fail = InviteEmailFailed("relay said no")
        async with _client(_app(session_factory, mailer, _config()), user_id) as client:
            response = await client.post("/support/requests", json=REQUEST)
        assert response.status_code == 502
        assert SUPPORT in response.json()["detail"]
        assert await _rows(session_factory) == 0

    async def test_a_message_that_could_not_be_built_does_not_count(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _seed_user(session_factory)
        mailer = FakeMailer()
        # What `email.headerregistry.Address` raises for an address it won't take.
        mailer.fail = ValueError("invalid address")
        async with _client(_app(session_factory, mailer, _config()), user_id) as client:
            response = await client.post("/support/requests", json=REQUEST)
        assert response.status_code == 502
        assert await _rows(session_factory) == 0

    @pytest.mark.parametrize(
        ("page", "passed_on"),
        [
            ("/rooms/abc", "/rooms/abc"),
            ("/", "/"),
            ("https://evil.example/x", None),
            ("/rooms?token=secret", None),
            ("/rooms#token=secret", None),
            ("/rooms\nBcc: someone@example.test", None),
            ("rooms", None),
        ],
    )
    async def test_passes_on_a_path_and_nothing_else(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        page: str,
        passed_on: str | None,
    ) -> None:
        user_id = await _seed_user(session_factory)
        mailer = FakeMailer()
        async with _client(_app(session_factory, mailer, _config()), user_id) as client:
            response = await client.post(
                "/support/requests", json={**REQUEST, "page": page}
            )
        assert response.status_code == 200, response.text
        assert mailer.sent[0].page == passed_on


class TestLimits:
    async def test_one_person_may_send_so_many_an_hour(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _seed_user(session_factory)
        mailer = FakeMailer()
        app = _app(session_factory, mailer, _config(per_hour=2))
        async with _client(app, user_id) as client:
            for _ in range(2):
                ok = await client.post("/support/requests", json=REQUEST)
                assert ok.status_code == 200, ok.text
            refused = await client.post("/support/requests", json=REQUEST)
        assert refused.status_code == 429
        assert "in the last hour" in refused.json()["detail"]
        assert "Try again in 1 hour" in refused.json()["detail"]
        assert 3500 < int(refused.headers["Retry-After"]) <= 3600
        assert len(mailer.sent) == 2

        # An hour on, the oldest has left the window.
        await _age_rows(session_factory, timedelta(minutes=61))
        async with _client(app, user_id) as client:
            again = await client.post("/support/requests", json=REQUEST)
        assert again.status_code == 200, again.text

    async def test_another_person_is_not_held_to_someone_elses_limit(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada = await _seed_user(session_factory, "Ada")
        grace = await _seed_user(session_factory, "Grace")
        mailer = FakeMailer()
        app = _app(session_factory, mailer, _config(per_hour=1))
        async with _client(app, ada) as client:
            assert (
                await client.post("/support/requests", json=REQUEST)
            ).status_code == 200
            assert (
                await client.post("/support/requests", json=REQUEST)
            ).status_code == 429
        async with _client(app, grace) as client:
            assert (
                await client.post("/support/requests", json=REQUEST)
            ).status_code == 200

    async def test_the_workspace_may_send_so_many_a_day(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada = await _seed_user(session_factory, "Ada")
        grace = await _seed_user(session_factory, "Grace")
        mailer = FakeMailer()
        app = _app(session_factory, mailer, _config(per_hour=5, per_day=2))
        async with _client(app, ada) as client:
            assert (
                await client.post("/support/requests", json=REQUEST)
            ).status_code == 200
        # Past the hour, so only the day's limit is in play.
        await _age_rows(session_factory, timedelta(hours=2))
        async with _client(app, grace) as client:
            assert (
                await client.post("/support/requests", json=REQUEST)
            ).status_code == 200
            refused = await client.post("/support/requests", json=REQUEST)
        assert refused.status_code == 429
        assert "daily limit of 2" in refused.json()["detail"]
        assert "Try again in 22 hours" in refused.json()["detail"]

    async def test_another_workspace_is_not_held_to_someone_elses_daily_limit(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        ada = await _seed_user(session_factory, "Ada")
        other = f"tenant-{secrets.token_hex(4)}"
        grace = await _seed_user(session_factory, "Grace", tenant_id=other)
        mailer = FakeMailer()
        app = _app(session_factory, mailer, _config(per_hour=5, per_day=1))
        async with _client(app, ada) as client:
            assert (
                await client.post("/support/requests", json=REQUEST)
            ).status_code == 200
            assert (
                await client.post("/support/requests", json=REQUEST)
            ).status_code == 429
        async with _client(app, grace) as client:
            assert (
                await client.post("/support/requests", json=REQUEST)
            ).status_code == 200

    async def test_requests_sent_at_once_are_counted_exactly(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await _seed_user(session_factory)
        mailer = FakeMailer()
        app = _app(session_factory, mailer, _config(per_hour=3))
        async with _client(app, user_id) as client:
            responses = await asyncio.gather(
                *(client.post("/support/requests", json=REQUEST) for _ in range(8))
            )
        codes = sorted(r.status_code for r in responses)
        assert codes == [200] * 3 + [429] * 5
        assert len(mailer.sent) == 3
        assert await _rows(session_factory) == 3


class TestMessage:
    def _email(self, **overrides: object) -> SupportRequestEmail:
        fields: dict[str, object] = {
            "to": SUPPORT,
            "subject": "Agent stops\nreplying",
            "message": "It went quiet.\n\nTwice.",
            "sender_name": "Ada Lovelace",
            "sender_email": "ada@example.test",
            "workspace_name": "Engineering",
            "workspace_id": "ws-1",
            "page": "/rooms/abc",
            "server": "https://dashboard.example.test",
        }
        fields.update(overrides)
        return SupportRequestEmail(**fields)  # type: ignore[arg-type]

    def test_replies_go_to_the_person_and_context_follows_the_message(self) -> None:
        message = build_support_request_message(self._email(), "noreply@example.test")
        assert message["To"] == SUPPORT
        assert message["From"] == "noreply@example.test"
        assert message["Reply-To"] == "Ada Lovelace <ada@example.test>"
        # A line break in the subject cannot start a new header.
        assert message["Subject"] == "[Switch support] Agent stops replying"
        body = message.get_content()
        assert body.startswith("It went quiet.\n\nTwice.\n")
        assert "Workspace: Engineering (ws-1)" in body
        assert "Page: /rooms/abc" in body
        assert "Server: https://dashboard.example.test" in body

    def test_leaves_out_what_it_does_not_know(self) -> None:
        body = build_support_request_message(
            self._email(page=None, server=None), "noreply@example.test"
        ).get_content()
        assert "Page:" not in body
        assert "Server:" not in body


@pytest.fixture(autouse=True)
async def _clean_support_requests(
    session_factory: async_sessionmaker[AsyncSession],
):
    yield
    async with session_factory() as session:
        from sqlalchemy import delete

        await session.execute(delete(SupportRequest))
        await session.commit()
