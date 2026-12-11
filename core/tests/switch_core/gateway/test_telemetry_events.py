"""The web dashboard's events: checked against the web catalogue, sent on as
the signed-in person's, and refused when they are not declared or there are
too many."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import User
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway import telemetry_events
from switch_core.gateway.auth import create_jwt
from switch_core.gateway.telemetry_events import router
from switch_core.keys import Keyring
from switch_core.telemetry.pseudonyms import Pseudonyms
from switch_core.telemetry.service import TelemetryService
from tests.telemetry_records import RecordingSink

_SECRET = "unit-test-jwt-key-unit-test-jwt-key-unit-test"  # gitleaks:allow
_KEYRING = Keyring.parse("test:" + _SECRET, legacy_secret=None)
_USER_STORE = UserStore()
_KEY = bytes(range(32))

_PAGE = {"name": "page_viewed", "properties": {"page": "/overview"}}


def _service(sink: RecordingSink, *, enabled: bool = True) -> TelemetryService:
    return TelemetryService(
        sink=sink,
        enabled=enabled,
        client_id="deployment-uuid",
        version="1.0.0",
        telemetry_environment="prod",
        telemetry_internal=False,
        deployment_kind="switch_cloud",
        pseudonyms=Pseudonyms(_KEY),
    )


@pytest.fixture(autouse=True)
def _fresh_allowance(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telemetry_events, "_allowance", telemetry_events._Allowance())


def _app(session_factory: async_sessionmaker[AsyncSession]) -> FastAPI:
    async def _session():
        async with session_factory() as session:
            yield session

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[gw_deps.get_system_session] = _session
    app.dependency_overrides[gw_deps.get_user_store] = lambda: _USER_STORE
    app.dependency_overrides[gw_deps.get_config] = lambda: SimpleNamespace(
        keyring=_KEYRING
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


def _client(
    app: FastAPI, user_id: str | None, address: str = "127.0.0.1"
) -> httpx.AsyncClient:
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
        transport=httpx.ASGITransport(app=app, client=(address, 50000)),
        base_url="http://test",
        cookies=cookies,
    )


async def test_a_signed_in_persons_events_are_sent_as_theirs(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    sink = RecordingSink()
    monkeypatch.setattr(telemetry_events, "current_telemetry", lambda: _service(sink))
    user_id = await _seed_user(session_factory)

    async with _client(_app(session_factory), user_id) as client:
        response = await client.post(
            "/telemetry/events",
            json={
                "events": [
                    _PAGE,
                    {
                        "name": "onboarding_page",
                        "properties": {"page": "meet_buddy", "path": "cloud"},
                    },
                ]
            },
        )

    assert response.status_code == 204, response.text
    assert [record.name for record in sink.sent] == [
        "switch_web.page_viewed",
        "switch_web.onboarding_page",
    ]
    ids = Pseudonyms(_KEY).of(user_id)
    for record in sink.sent:
        assert record.properties["source"] == "web"
        assert record.identity["user_id"] == ids.user_id


async def test_a_visits_events_carry_when_it_began(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    sink = RecordingSink()
    monkeypatch.setattr(telemetry_events, "current_telemetry", lambda: _service(sink))

    async with _client(_app(session_factory), None) as client:
        sent = await client.post(
            "/telemetry/events",
            json={"events": [_PAGE, _PAGE], "session_id": 1_795_000_000_000},
        )
        too_big = await client.post(
            "/telemetry/events", json={"events": [_PAGE], "session_id": 10**14}
        )

    assert sent.status_code == 204
    assert {record.properties["flint.session_id"] for record in sink.sent} == {
        1_795_000_000_000
    }
    assert too_big.status_code == 422


async def test_events_from_the_sign_in_page_carry_no_one(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    sink = RecordingSink()
    monkeypatch.setattr(telemetry_events, "current_telemetry", lambda: _service(sink))

    async with _client(_app(session_factory), None) as client:
        response = await client.post(
            "/telemetry/events",
            json={
                "events": [
                    {
                        "name": "onboarding_page",
                        "properties": {"page": "sign_in", "path": "none"},
                    }
                ]
            },
        )

    assert response.status_code == 204, response.text
    (record,) = sink.sent
    assert record.identity == {}


async def test_a_browser_is_one_visitor_and_joins_the_account_at_sign_in(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Signed out, the browser's id alone (hashed, never as sent); signed in,
    beside the account, so Amplitude joins the two."""
    sink = RecordingSink()
    monkeypatch.setattr(telemetry_events, "current_telemetry", lambda: _service(sink))
    user_id = await _seed_user(session_factory)
    browser = "6f1c1f9e-1b7a-4c34-9e0f-5b2a9d4c8e11"
    sign_in = {
        "name": "onboarding_page",
        "properties": {"page": "sign_in", "path": "none"},
    }

    async with _client(_app(session_factory), None) as client:
        signed_out = await client.post(
            "/telemetry/events", json={"events": [sign_in], "browser_id": browser}
        )
        not_a_uuid = await client.post(
            "/telemetry/events", json={"events": [sign_in], "browser_id": "a name"}
        )
    async with _client(_app(session_factory), user_id) as client:
        signed_in = await client.post(
            "/telemetry/events", json={"events": [_PAGE], "browser_id": browser}
        )

    assert signed_out.status_code == signed_in.status_code == 204
    assert not_a_uuid.status_code == 422
    pseudonyms = Pseudonyms(_KEY)
    device = pseudonyms.browser_device_id(browser)
    assert device != browser
    before, after = sink.sent
    assert before.identity == {"switch_trust.client_id": device}
    assert after.identity == {
        "user_id": pseudonyms.of(user_id).user_id,
        "switch_trust.client_id": device,
    }


async def test_an_undeclared_event_refuses_the_whole_post(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    sink = RecordingSink()
    monkeypatch.setattr(telemetry_events, "current_telemetry", lambda: _service(sink))

    async with _client(_app(session_factory), None) as client:
        response = await client.post(
            "/telemetry/events",
            json={
                "events": [
                    _PAGE,
                    {"name": "page_viewed", "properties": {"page": "/rooms/abc"}},
                ]
            },
        )

    assert response.status_code == 400
    assert "page_viewed" in response.text
    assert sink.sent == []


async def test_a_post_of_too_many_events_is_refused(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    sink = RecordingSink()
    monkeypatch.setattr(telemetry_events, "current_telemetry", lambda: _service(sink))

    async with _client(_app(session_factory), None) as client:
        response = await client.post("/telemetry/events", json={"events": [_PAGE] * 26})

    assert response.status_code == 422
    assert sink.sent == []


async def test_an_address_sending_too_much_is_held_back(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    sink = RecordingSink()
    monkeypatch.setattr(telemetry_events, "current_telemetry", lambda: _service(sink))
    monkeypatch.setattr(telemetry_events, "_EVENTS_PER_MINUTE", 30)
    app = _app(session_factory)

    async with _client(app, None, "203.0.113.5") as client:
        first = await client.post("/telemetry/events", json={"events": [_PAGE] * 25})
        second = await client.post("/telemetry/events", json={"events": [_PAGE] * 10})
    async with _client(app, None, "198.51.100.7") as client:
        another = await client.post("/telemetry/events", json={"events": [_PAGE] * 10})

    assert first.status_code == 204
    assert second.status_code == 429
    assert another.status_code == 204
    assert len(sink.sent) == 35


async def test_clients_behind_a_proxy_share_one_larger_allowance(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counting the proxy's address as one client would let a few people's
    pages use up everyone's allowance."""
    sink = RecordingSink()
    monkeypatch.setattr(telemetry_events, "current_telemetry", lambda: _service(sink))
    monkeypatch.setattr(telemetry_events, "_EVENTS_PER_MINUTE", 30)
    monkeypatch.setattr(telemetry_events, "_SHARED_EVENTS_PER_MINUTE", 60)
    app = _app(session_factory)

    async with _client(app, None, "10.0.3.7") as client:
        answers = [
            (await client.post("/telemetry/events", json={"events": [_PAGE] * 25}))
            for _ in range(3)
        ]

    assert [answer.status_code for answer in answers] == [204, 204, 429]


async def test_nothing_is_sent_while_telemetry_is_off(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    sink = RecordingSink()
    monkeypatch.setattr(
        telemetry_events, "current_telemetry", lambda: _service(sink, enabled=False)
    )

    async with _client(_app(session_factory), None) as client:
        response = await client.post("/telemetry/events", json={"events": [_PAGE]})

    assert response.status_code == 204
    assert sink.sent == []


def test_the_allowance_starts_again_each_minute() -> None:
    allowance = telemetry_events._Allowance()
    limit = telemetry_events._EVENTS_PER_MINUTE

    assert allowance.take("192.0.2.1", limit, now=0.0)
    assert not allowance.take("192.0.2.1", 1, now=30.0)
    assert allowance.take("198.51.100.7", 1, now=30.0)
    assert allowance.take("192.0.2.1", 1, now=61.0)
